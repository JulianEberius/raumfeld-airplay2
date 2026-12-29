# SPDX-License-Identifier: GPL-3.0-or-later
"""What the bridge says about its streams to the speakers when the sound drops, free of I/O
except for one call: asking the kernel how a connection is doing.

A dropout on the speakers has one of a few causes, and they leave different traces:

    the host fetched the stream anew, though all was well:  it closes a connection that was keeping up
    data was lost on the way:        segments unacknowledged and sent again, the last answer long ago
    the host stopped taking data:    its receive window full, the stream piling up in the bridge
    the bridge had nothing to send:  its encoder silent

So the bridge notes, for each connection that fetches a stream, how it began, how it was doing
and how it ended, and words that in one line when it ends or begins at a time the bridge didn't
ask for it. Besides that it sums up, per zone, how a start went and how the stream is keeping.
"""

from __future__ import annotations

import errno
import struct
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

# ---------------------------------------------------------------- the kernel's view of a connection

TCP_INFO = 11            # Linux's socket option
IPPROTO_TCP = 6
SAMPLE_SECONDS = 1.0     # how often a connection's statistics are read
SAMPLES_KEPT = 11        # so that the oldest kept is ten seconds before the latest

# Where the fields are in Linux's struct tcp_info, which has grown at its end over the years:
# offset and struct code. Times are in microseconds unless noted.
_FIELDS = {
    "retransmitting": (2, "B"),     # tcpi_retransmits: how often the segment being sent again has been
    "unacked": (24, "I"),           # segments sent and not acknowledged
    "lost": (32, "I"),
    "last_data_sent": (44, "I"),    # milliseconds ago
    "last_ack_recv": (56, "I"),     # milliseconds ago
    "rtt": (68, "I"),
    "total_retrans": (100, "I"),    # segments sent again, since the connection began
    "notsent_bytes": (144, "I"),    # in the socket's buffer, not sent yet
    "busy_time": (168, "Q"),        # how long there was something to send, since the connection began ...
    "rwnd_limited": (176, "Q"),     # ... of which the peer's receive window was full
    "sndbuf_limited": (184, "Q"),   # ... of which the socket's buffer was full
    "snd_wnd": (228, "I"),          # the peer's receive window, bytes
}


@dataclass(frozen=True)
class TcpInfo:
    """A connection as the kernel saw it. What the running kernel's struct doesn't have is None."""

    unacked: int
    lost: int
    retransmitting: int
    total_retrans: int
    rtt: float                  # seconds
    last_data_sent: float       # seconds ago
    last_ack_recv: float        # seconds ago
    notsent_bytes: int | None = None
    busy_time: float | None = None        # seconds, as the next two
    rwnd_limited: float | None = None
    sndbuf_limited: float | None = None
    snd_wnd: int | None = None


def parse_tcp_info(data: bytes) -> TcpInfo | None:
    """Linux's struct tcp_info as getsockopt returns it. None if it is too short to be one."""
    def get(name: str) -> int | None:
        offset, code = _FIELDS[name]
        if offset + struct.calcsize(code) > len(data):
            return None
        return int(struct.unpack_from("=" + code, data, offset)[0])

    def seconds(value: int | None, unit: float) -> float | None:
        return None if value is None else value / unit

    total_retrans = get("total_retrans")
    if total_retrans is None:
        return None
    return TcpInfo(
        unacked=get("unacked") or 0, lost=get("lost") or 0, retransmitting=get("retransmitting") or 0,
        total_retrans=total_retrans, rtt=(get("rtt") or 0) / 1e6,
        last_data_sent=(get("last_data_sent") or 0) / 1e3, last_ack_recv=(get("last_ack_recv") or 0) / 1e3,
        notsent_bytes=get("notsent_bytes"), busy_time=seconds(get("busy_time"), 1e6),
        rwnd_limited=seconds(get("rwnd_limited"), 1e6), sndbuf_limited=seconds(get("sndbuf_limited"), 1e6),
        snd_wnd=get("snd_wnd"))


class HasSocketOptions(Protocol):
    def getsockopt(self, level: int, optname: int, buflen: int, /) -> bytes: ...


def read_tcp_info(sock: HasSocketOptions | None) -> TcpInfo | None:
    """Asks the kernel how the connection is doing. None where that can't be asked: on a system
    other than Linux, or of a socket that is closed."""
    if sock is None or not sys.platform.startswith("linux"):
        return None
    try:
        return parse_tcp_info(sock.getsockopt(IPPROTO_TCP, TCP_INFO, 512))
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- how a connection ended

HOST_CLOSED = "closed by the host"         # it said so (FIN), and then refused what was still sent
HOST_RESET = "reset by the host"           # it refused data without having closed
TIMED_OUT = "given up by the kernel"       # nothing came back for what was sent, for minutes
WRITE_ERROR = "ended by a write error"
BRIDGE_DROPPED = "dropped by the bridge"   # it had fallen too far behind
BRIDGE_ENDED = "ended by the bridge"       # the zone stopped, or the room left

_UNREACHABLE = (errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN)


def how_ended(error: BaseException | None, peer_closed: bool, dropped: bool = False) -> tuple[str, str]:
    """Who ended a connection, and the error's name if there was one. `error` is what writing to
    it raised, `peer_closed` whether the other side had closed its end before that."""
    if dropped:
        return BRIDGE_DROPPED, ""
    if error is None:
        return BRIDGE_ENDED, ""
    number = error.errno if isinstance(error, OSError) else None
    name = errno.errorcode.get(number, "") if number else ""
    detail = name or error.__class__.__name__
    if number in _UNREACHABLE:
        return TIMED_OUT if number == errno.ETIMEDOUT else WRITE_ERROR, detail
    if peer_closed:
        return HOST_CLOSED, detail
    if isinstance(error, ConnectionError):
        return HOST_RESET, detail
    return WRITE_ERROR, detail


@dataclass(frozen=True)
class ConnectionEnd:
    """A connection fetching a stream, at its end."""

    peer: str
    how: str                      # one of the constants above
    error: str = ""               # the error's name, e.g. ECONNRESET
    lasted: float = 0.0           # seconds
    sent: int = 0                 # bytes it took
    behind: float = 0.0           # seconds of the stream waiting for it in the bridge
    queued: int = 0               # the same in bytes
    buffered: int = 0             # bytes handed on but still in the bridge's process, when last looked
    since_sent: float = 0.0       # seconds since it last took data
    since_encoder: float = 0.0    # seconds since the encoder last produced data
    since_audio: float = 0.0      # seconds since audio last arrived from the sender
    tcp: TcpInfo | None = None    # the kernel's last word on it ...
    tcp_age: float = 0.0          # ... from this long before the end ...
    earlier: TcpInfo | None = None   # ... and what it said some seconds before that ...
    window: float = 0.0           # ... this long before the last


# What counts as a sign of trouble.
DRY_SECONDS = 1.0          # the encoder silent for this long: the bridge had nothing to send
BEHIND_SECONDS = 1.0       # this much of the stream waiting: the connection wasn't keeping up
STALLED_ACK_SECONDS = 1.0  # unacknowledged data and no answer for this long: the path is in trouble
RETRANSMITS = 3            # segments sent again within the window

RAN_DRY = "the bridge had nothing to send: its encoder had stopped"
HOST_NOT_READING = "the host had stopped taking data: its receive window was full"
NETWORK = "data was getting lost on the way to the host"
HOST_CHOSE = "the host ended a connection that was keeping up"
NOT_KEEPING_UP = "the connection wasn't keeping up; the kernel's statistics don't say why"
UNCLEAR = "nothing stands out"


def _grown(end: ConnectionEnd, name: str) -> float | None:
    """How much one of the kernel's counters grew within the window before the end."""
    last = getattr(end.tcp, name, None)
    before = getattr(end.earlier, name, None)
    return None if last is None or before is None else last - before


def likely_cause(end: ConnectionEnd) -> str:
    """What the traces at a connection's end point to."""
    if end.since_encoder > DRY_SECONDS:
        return RAN_DRY
    tcp = end.tcp
    if tcp:
        window_full = _grown(end, "rwnd_limited")
        if tcp.snd_wnd == 0 or (window_full is not None and end.window > 0 and window_full >= end.window / 2):
            return HOST_NOT_READING
        resent = _grown(end, "total_retrans") or 0
        if (resent >= RETRANSMITS or tcp.retransmitting >= 2
                or (tcp.unacked > 0 and tcp.last_ack_recv > STALLED_ACK_SECONDS)):
            return NETWORK
    if end.how in (TIMED_OUT, WRITE_ERROR):
        return NETWORK
    behind = end.behind > BEHIND_SECONDS or end.since_sent > BEHIND_SECONDS or end.how == BRIDGE_DROPPED
    if behind:
        return NOT_KEEPING_UP
    if end.how in (HOST_CLOSED, HOST_RESET):
        return HOST_CHOSE
    return UNCLEAR


def describe_tcp(end: ConnectionEnd) -> str:
    tcp = end.tcp
    if tcp is None:
        return "no kernel statistics"
    resent = _grown(end, "total_retrans")
    parts = [f"{tcp.unacked} segments unacknowledged",
             f"{tcp.total_retrans} sent again in all" + (f" ({resent:.0f} in the last {end.window:.0f} s)"
                                                         if resent is not None and end.window > 0 else ""),
             f"round trip {tcp.rtt * 1000:.1f} ms", f"last answer {tcp.last_ack_recv:.1f} s before"]
    if tcp.retransmitting:
        parts.append(f"sending a segment again for the {tcp.retransmitting}. time")
    if tcp.notsent_bytes is not None:
        parts.append(f"{tcp.notsent_bytes} bytes unsent in the socket")
    if tcp.snd_wnd is not None:
        parts.append(f"the host's window {tcp.snd_wnd} bytes")
    limits = [(label, _grown(end, name)) for label, name in (("busy", "busy_time"), ("the host's window full", "rwnd_limited"),
                                                             ("the socket's buffer full", "sndbuf_limited"))]
    if end.window > 0 and all(grown is not None for _, grown in limits):
        parts.append(f"of the last {end.window:.0f} s " + ", ".join(f"{label} {grown:.1f} s" for label, grown in limits))
    return f"kernel {end.tcp_age:.1f} s before: " + ", ".join(parts)


def describe_end(end: ConnectionEnd) -> str:
    """Everything about a connection's end, in one line."""
    return (f"{end.how}{f' ({end.error})' if end.error else ''} after {end.lasted:.0f} s and {end.sent} bytes; "
            f"{end.behind:.1f} s of the stream ({end.queued} bytes) were waiting for it, {end.buffered} bytes on their "
            f"way to the socket, it last took data {end.since_sent:.2f} s before; {describe_tcp(end)}; "
            f"the encoder last produced {end.since_encoder:.2f} s before, audio last arrived {end.since_audio:.2f} s "
            f"before. Looks like: {likely_cause(end)}")


# ---------------------------------------------------------------- the requests for a stream

@dataclass
class Fetch:
    """One request for a room's stream, as it is remembered after its end too."""

    peer: str
    began: float
    head: bool = False             # it only asked for the headers
    ended: float | None = None
    sent: int = 0
    how: str = ""


def states_between(changes: Iterable[tuple[float, str]], since: float, until: float) -> list[str]:
    """The states a renderer was polled in from `since` to `until`, given when each began."""
    current: str | None = None
    states: list[str] = []
    for at, state in changes:
        if at > until:
            break
        if at <= since:
            current = state
        elif not states or states[-1] != state:
            if not states and current is not None and current != state:
                states.append(current)
            states.append(state)
    return states or ([current] if current is not None else [])


def describe_refetch(fetches: Sequence[Fetch], changes: Iterable[tuple[float, str]], now: float) -> str:
    """A new connection during play, the last of `fetches`: how it relates to the one before it,
    and what the renderer was polled as between the two."""
    previous = next((fetch for fetch in reversed(fetches[:-1]) if not fetch.head), None)
    if previous is None:
        return "its first connection in a while"
    if previous.ended is None:
        return f"while its connection of {now - previous.began:.0f} s ago is still open"
    states = states_between(changes, previous.ended, now)
    if not states:
        polled = "the renderer wasn't polled in between"
    elif len(states) == 1:
        polled = f"the renderer was polled as {states[0]} throughout"
    else:
        polled = f"in between the renderer was polled as {', then '.join(states)}"
    return f"{now - previous.ended:.1f} s after its previous connection was {previous.how}; {polled}"


# ---------------------------------------------------------------- how a start went

STAYED_SECONDS = 3.0       # a connection this old has stayed
START_PATIENCE = 60.0      # a start is summed up after this long, whatever has happened by then


@dataclass
class Start:
    """A zone's start, timed. All times are monotonic."""

    began: float                     # the bridge set out to start the zone
    grouped: float                   # the host was found and the rooms were in one zone
    prepared: float                  # rooms woken, volumes set
    asked: float | None = None       # the speakers were told to play the stream; None: they played it already
    answered: float | None = None    # they had answered that
    wanted: float = 0.0              # the sender began, or resumed
    playing: float | None = None     # the renderer was first polled as PLAYING
    reported: bool = False

    def due(self, fetches: Sequence[Fetch], now: float) -> bool:
        """Whether there is nothing more to wait for: a connection has stayed and the renderer
        plays, or it has taken too long."""
        if self.reported:
            return False
        # A zone that took over a stream as it played keeps the connection there was.
        stayed = any(not fetch.head and fetch.ended is None and now - fetch.began >= STAYED_SECONDS
                     and (fetch.began >= self.began or self.asked is None) for fetch in fetches)
        return (stayed and self.playing is not None) or now - self.prepared >= START_PATIENCE

    def describe(self, fetches: Sequence[Fetch], now: float) -> str:
        parts = []
        if self.wanted and self.began - self.wanted < START_PATIENCE:
            parts.append(f"set out {self.began - self.wanted:.1f} s after the sender began")
        parts.append(f"grouping the rooms took {self.grouped - self.began:.1f} s")
        parts.append(f"waking them and setting volumes {self.prepared - self.grouped:.1f} s")
        reference = self.began
        if self.asked is None or self.answered is None:
            parts.append("the speakers were playing the stream already")
        else:
            reference = self.asked
            parts.append(f"the speakers answered the request to play after {self.answered - self.asked:.1f} s")
        mine = [fetch for fetch in fetches if fetch.began >= reference]
        heads = sum(fetch.head for fetch in mine)
        connections = [fetch for fetch in mine if not fetch.head]
        if not connections and self.asked is None and any(not fetch.head and fetch.ended is None for fetch in fetches):
            parts.append("the host kept the connection it had")
        elif not connections:
            parts.append(f"the host hasn't fetched the stream {now - reference:.0f} s later"
                         + (f" ({heads} requests for its headers only)" if heads else ""))
        else:
            gone = [fetch for fetch in connections if fetch.ended is not None]
            text = f"the host fetched the stream {connections[0].began - reference:.1f} s after "
            text += "the request" if self.asked is not None else "that"
            if heads:
                text += f", asked for its headers only {heads} times"
            if len(connections) > 1 or gone:
                text += f", made {len(connections)} connections"
                if gone:
                    text += " (" + "; ".join(f"one {fetch.how} after {(fetch.ended or now) - fetch.began:.1f} s and "
                                             f"{fetch.sent} bytes" for fetch in gone) + ")"
                stayed = next((fetch for fetch in connections if fetch.ended is None), None)
                text += (f", of which the one begun after {stayed.began - reference:.1f} s stayed" if stayed
                         else ", of which none is left")
            parts.append(text)
        parts.append(f"the renderer reported PLAYING after {self.playing - reference:.1f} s" if self.playing is not None
                     else f"the renderer hasn't reported PLAYING {now - reference:.0f} s later")
        return "; ".join(parts)


# ---------------------------------------------------------------- how a stream is keeping

CHECK_SECONDS = 60.0       # a zone's health is told this often if something is off ...
QUIET_SECONDS = 600.0      # ... and this often if nothing is
SLOW_SECONDS = 0.5         # a backlog, or a gap between two pieces of the stream, this long is off
SLOW_POLL_SECONDS = 1.0    # so is the host taking this long to say what it plays


@dataclass
class Health:
    """What was seen of a zone's stream since the last time it was told."""

    since: float
    fewest_listeners: int | None = None
    most_listeners: int = 0
    backlog: float = 0.0            # the most the stream was waiting for a listener, seconds
    encoder_gap: float = 0.0        # the longest the encoder produced nothing while somebody listened
    send_gap: float = 0.0           # the longest a listener took nothing
    listening_since: float | None = None
    retransmits: int = 0            # segments the kernel sent again
    connections: int = 0            # begun
    endings: int = 0
    slowest_poll: float = 0.0       # the longest the host took to say what it plays
    failed_polls: int = 0

    def listeners(self, count: int, now: float) -> None:
        self.fewest_listeners = count if self.fewest_listeners is None else min(self.fewest_listeners, count)
        self.most_listeners = max(self.most_listeners, count)
        if not count:
            self.listening_since = None
        elif self.listening_since is None:
            self.listening_since = now

    def encoder(self, last_output: float, now: float) -> None:
        """Notes how long the encoder has produced nothing, of the time somebody has been listening."""
        if self.listening_since is not None:
            self.encoder_gap = max(self.encoder_gap, now - max(last_output, self.listening_since))

    def off(self) -> list[str]:
        """What is not as it should be."""
        checks = (("listeners", self.fewest_listeners != 1 or self.most_listeners != 1),
                  ("connections", bool(self.connections or self.endings)),
                  ("backlog", self.backlog > SLOW_SECONDS), ("encoder", self.encoder_gap > SLOW_SECONDS),
                  ("sending", self.send_gap > SLOW_SECONDS), ("retransmits", self.retransmits > 0),
                  ("polls", self.slowest_poll > SLOW_POLL_SECONDS or self.failed_polls > 0))
        return [name for name, is_off in checks if is_off]

    def due(self, now: float) -> bool:
        age = now - self.since
        return age >= QUIET_SECONDS or (age >= CHECK_SECONDS and bool(self.off()))

    def describe(self, now: float) -> str:
        fewest = self.fewest_listeners or 0
        listeners = f"{fewest}" if fewest == self.most_listeners else f"{fewest} to {self.most_listeners}"
        text = (f"last {now - self.since:.0f} s: {listeners} listener{'' if listeners == '1' else 's'}, "
                f"backlog up to {self.backlog:.2f} s, encoder gaps up to {self.encoder_gap:.2f} s, "
                f"gaps between sends up to {self.send_gap:.2f} s, {self.retransmits} segments sent again, "
                f"the host's answers took up to {self.slowest_poll:.2f} s")
        if self.connections or self.endings:
            text += f", {self.connections} new connections and {self.endings} ended"
        if self.failed_polls:
            text += f", {self.failed_polls} polls failed"
        off = self.off()
        return text + (f". Off: {', '.join(off)}" if off else ". All as it should be")
