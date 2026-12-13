# SPDX-License-Identifier: GPL-3.0-or-later
"""The bridge: ties the AirPlay side (one shairport-sync per room) to the Raumfeld side.

It keeps a sink for every room the Raumfeld host lists, moves each sink's audio from its FIFO
through an encoder to the HTTP stream the speakers fetch, and keeps the zones that play in
line with what the decision rules in `model` ask for. Everything runs on one asyncio loop;
calls to the Raumfeld system block and therefore run in threads.
"""

from __future__ import annotations

import array
import asyncio
import logging
import os
import socket
import statistics
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass

from . import archive, shairport, streaming, timing
from .model import Sink, plan_zones
from .raumfeld import HOST_PORT, RaumfeldHost, Room, discover_host
from .shairport import PIPE_AHEAD
from .store import Identity, Store
from .streaming import Listener
from .upnp import PAUSED_STATE, PLAYING_STATES, STOPPED_STATES, Renderer

log = logging.getLogger("raumfeld-airplay")

LOCAL_ADDRESSES = ("127.0.0.1", "::1")
SPEAKERS_SETTLE = 10.0   # how long speakers told to play may report being stopped before they start
NO_CONTENT = b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
NOT_FOUND = b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
QUIET_VOLUME = 2   # how far /quiet turns a room down: hardly heard, but not off
HOLD_MARGIN = 0.3  # with --hold-quiet: seconds after a correction is due to be heard before the rooms come back


@dataclass(frozen=True)
class Settings:
    run_dir: str = "/run/raumfeld-airplay"       # the sinks' FIFOs and configuration files
    state_dir: str = "/var/lib/raumfeld-airplay"  # the host's address and the rooms' identities
    hook_dir: str = "/opt/raumfeld-airplay"       # where event-hook and volume-hook are
    shairport: str = "shairport-sync"             # the shairport-sync to run, one instance per room
    nqptp: str = ""                 # the nqptp to run for them; none if empty, for a machine that runs its own
    port: int = 8090                # HTTP: streams for the speakers, hooks and status locally
    airplay_port: int = 7000        # port of the first room's AirPlay speaker
    first_offset: int = 0           # first AirPlay device ID offset to hand out
    host: str = ""                  # the Raumfeld host's address; found over SSDP if empty
    no_search: bool = False         # never search the network for the host (for tests)
    max_volume: int = 50            # Raumfeld volume (0-100) at full AirPlay volume
    pause_after: float = 0.4        # seconds without audio, once it was flowing, before the speakers are stopped
    idle_timeout: float = 8.0       # seconds a new session may stay silent before the speakers are stopped again
    grace: float = 60.0             # seconds a room may be missing before its AirPlay speaker is removed
    discover_interval: float = 10.0  # seconds between looks at the rooms
    title: str = "AirPlay"          # what the speakers show as playing
    format: str = "mp3"             # what the speakers are sent: one of streaming.FORMATS
    lead: float = PIPE_AHEAD        # seconds before it is due that shairport-sync hands audio over
    in_step: bool = False           # start the speakers at the audio due when they play, see timing
    startup: float = 0.6            # how long the speakers take from being handed a stream to playing it
    sound_delay: float = 0.0        # how long after their position counter starts the speakers sound
    hold_quiet: bool = False        # with in_step: keep the rooms down after a start until it is made up
    archive: str = ""               # where complete tracks are archived as files; none if empty


class LiveSink(Sink):
    """A sink with what it takes to run it: its shairport-sync, FIFOs, encoder and listeners."""

    def __init__(self, identity: Identity, room: Room, run_dir: str, fmt: streaming.Format,
                 history: float = streaming.HEAD_START) -> None:
        super().__init__(identity.id, room.udn, room.name)
        self.port = identity.port
        self.offset = identity.offset
        self.fifo = os.path.join(run_dir, identity.id)                  # PCM from shairport-sync
        self.metadata_fifo = os.path.join(run_dir, identity.id + ".meta")
        self.conf = os.path.join(run_dir, identity.id + ".conf")
        self.path = streaming.stream_path(identity.id, fmt)
        self.stream_header = b""    # what the encoder's output began with, for formats that have a header
        self.metadata = shairport.MetadataFeed()
        self.process: asyncio.subprocess.Process | None = None   # its shairport-sync
        self.encoder: asyncio.subprocess.Process | None = None   # its ffmpeg
        self.tasks: list[asyncio.Task[None]] = []
        self.fds: list[int] = []
        self.listeners: set[Listener] = set()   # the speakers fetching the stream
        self.taps: set[Listener] = set()        # others listening in, as when measuring: they change nothing
        self.quieted: int | None = None         # the room's volume before /quiet turned it down
        self.holding = False                    # turned down by --hold-quiet until its start is made up
        self.recent = streaming.RecentStream(history)   # the stream's last seconds, a head start for new listeners
        # For starting the speakers in step:
        self.pace = timing.Pace()
        self.fed = 0                # PCM bytes fed to the encoder since it started: where the stream has got to
        self.block_size = 0         # samples per frame of the encoder's FLAC stream, once its header is known
        self.last_frame: int | None = None   # number of the last frame the encoder handed over
        self.start: timing.Start | None = None   # the last start of the speakers in step
        self.leave_out = 0          # PCM bytes of what comes next still to be left out of the stream
        self.too_far_at = 0.0       # when a start was last found too far off and started afresh
        self.listener_ended: tuple[float, str, int, str] | None = None   # when, who, bytes sent, how
        self.renamed = False        # its shairport-sync was stopped to take the room's new name
        self.flushed = True         # the encoder holds no leftover audio from before a pause
        self.stats = {"bytes": 0, "peak": 0}
        self.recorder: archive.Recorder | None = None   # if the bridge archives what plays
        self.track_due = 0.0        # when to read the sender's now-playing record next (monotonic); 0: no need


class Zone:
    """A Raumfeld zone this bridge is playing a stream in."""

    def __init__(self, key: frozenset[str], leader: str, renderer: Renderer, url: str) -> None:
        self.key = key                # ids of the sinks whose rooms form the zone
        self.leader = leader          # id of the sink whose stream the zone plays
        self.renderer = renderer
        self.url = url
        self.restart = False          # the speakers stopped fetching or playing the stream
        self.speaker_state: str | None = None   # the transport state the speakers last reported
        self.started = time.monotonic()
        self.speakers_played = False  # whether the speakers have reported playing the stream yet
        self.last_listener = time.monotonic()
        self.located_at = time.monotonic()      # when the rooms' whereabouts were last checked
        self.strays: set[str] = set()           # sinks whose rooms weren't with the zone at that check


class Bridge:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = Store(settings.state_dir, settings.airplay_port, settings.first_offset)
        self.format = streaming.FORMATS[settings.format]
        self.sinks: dict[str, LiveSink] = {}            # one per room the Raumfeld host lists
        self.zones: dict[frozenset[str], Zone] = {}
        self.seen_rooms: dict[str, Room] = {}           # rooms as last listed, for the log
        self.host_reachable: bool | None = None
        self.own_ip = ""
        self.lock = asyncio.Lock()                      # held while zones are rearranged
        self.retry_after = 0.0                          # no new attempt before this time, after a failed one
        self.stats_since = time.monotonic()
        self.archiving: set[str] = set()                # tracks being archived, by any speaker
        self.startups: dict[frozenset[str], deque[float]] = {}   # what the speakers of each zone took to start

    # ------------------------------------------------------------ audio and metadata in

    @staticmethod
    def open_fifo(path: str) -> int:
        if not os.path.exists(path):
            os.mkfifo(path, 0o666)
        os.chmod(path, 0o666)
        # Read-write so the FIFO never reports end-of-file when shairport-sync closes its end.
        return os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def on_audio(self, fd: int, sink: LiveSink) -> None:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        if not data:
            return
        now = time.monotonic()
        sink.audio_arrived(now)
        sink.pace.arrived(len(data), now)
        sink.flushed = False
        sink.stats["bytes"] += len(data)
        if log.isEnabledFor(logging.DEBUG):   # the level is only reported in the verbose statistics
            samples = array.array("h", data[:len(data) & ~1][:8192])
            if samples:
                sink.stats["peak"] = max(sink.stats["peak"], max(samples), -min(samples))
        self.feed(sink, data)
        if sink.recorder:
            sink.recorder.audio(data, time.time())

    def on_metadata(self, fd: int, sink: LiveSink) -> None:
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return
        for code, value in sink.metadata.feed(data):
            log.debug("%s: sender reports %s %s", sink.id, shairport.REPORTS[code], value[:60])
            sink.sender_report(code, value, time.monotonic())
            if sink.recorder:
                if code == "pend":
                    sink.recorder.stop()
                elif code in ("minm", "pbeg", "pres"):
                    # The sender has a new now-playing record, with the timing the archive cuts by.
                    sink.track_due = time.monotonic() + 0.3

    def feed(self, sink: LiveSink, pcm: bytes) -> None:
        """PCM on its way to the sink's listeners, through its encoder."""
        if sink.encoder and sink.encoder.returncode is None and sink.encoder.stdin:
            if sink.leave_out:
                cut = min(sink.leave_out, len(pcm)) & -streaming.FRAME_BYTES
                sink.leave_out -= cut
                if sink.start:
                    sink.start.adjusted += cut
                pcm = pcm[cut:]
            sink.encoder.stdin.write(pcm)
            sink.fed += len(pcm)

    def broadcast(self, sink: LiveSink, data: bytes) -> None:
        now = time.monotonic()
        if sink.block_size and self.settings.in_step:
            # Remembered frame by frame, so that a speaker can be started at any frame.
            for piece, frame in streaming.split_frames(data, sink.last_frame):
                if frame is not None:
                    sink.last_frame = frame
                sink.recent.add(piece, now, None if frame is None else frame * sink.block_size)
        else:
            sink.recent.add(data, now)
        for listener in list(sink.listeners):
            if not listener.offer(data, sink.stream_header):
                log.warning("%s: listener %s stopped reading; dropping it", sink.id, listener.peer)
                sink.listeners.discard(listener)
                listener.abandon()
                for zone in self.zones.values():
                    if zone.leader == sink.id:
                        zone.restart = True
        for tap in list(sink.taps):
            if not tap.offer(data, sink.stream_header):
                sink.taps.discard(tap)
                tap.abandon()

    async def run_encoder(self, sink: LiveSink) -> None:
        """Keeps the sink's ffmpeg running and passes what it produces on to the listeners."""
        while True:
            sink.encoder = await asyncio.create_subprocess_exec(
                *streaming.encoder_command(self.format), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            assert sink.encoder.stdout
            sink.stream_header, beginning = b"", b""
            sink.recent.clear()   # begins with another header
            sink.fed, sink.block_size, sink.last_frame, sink.start, sink.leave_out = 0, 0, None, None, 0
            # Large reads, so that what is passed on begins where the encoder began a frame.
            while data := await sink.encoder.stdout.read(65536):
                if self.format.has_header and not sink.stream_header:
                    # Listeners can join at any time, and each needs the header the stream began with.
                    beginning += data
                    length = streaming.flac_header_length(beginning)
                    if length is None:
                        continue
                    sink.stream_header, data = beginning[:length], beginning[length:]
                    sink.block_size = streaming.flac_block_size(sink.stream_header)
                    if not data:
                        continue
                self.broadcast(sink, data)
            log.error("%s: the encoder stopped (%s); restarting it", sink.id, await sink.encoder.wait())
            await asyncio.sleep(1)

    # ------------------------------------------------------------ HTTP

    async def handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peername = writer.get_extra_info("peername")
        peer = str(peername[0]) if peername else "?"
        local = peer in LOCAL_ADDRESSES
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            method, target, *_ = request.split(b"\r\n", 1)[0].decode(errors="replace").split(" ") + ["", ""]
            path, _, query_string = target.partition("?")
            query = {key: values[0] for key, values in urllib.parse.parse_qs(query_string).items()}
            stream_of = next((sink for sink in self.sinks.values() if sink.path == path), None)
            sink = self.sinks.get(query.get("sink", ""))
            if stream_of:
                await self.serve_stream(stream_of, method, writer, peer, streaming.wants_titles(request), "tap" in query)
            elif path == "/nudge" and local and sink:       # for measuring: ?ms=N plays the sink's stream N ms later
                try:
                    later = float(query.get("ms", "")) / 1000
                except ValueError:
                    writer.write(NOT_FOUND)
                else:
                    log.info("%s: playing the stream %.0f ms %s, as asked", sink.id, abs(later) * 1000, "later" if later > 0 else "earlier")
                    self.move(sink, later)
                    writer.write(NO_CONTENT)
            elif path == "/again" and local and sink:       # for measuring: starts the sink's speakers afresh
                for zone in self.zones.values():
                    if zone.leader == sink.id:
                        log.info("%s: starting the speakers afresh, as asked", sink.id)
                        zone.restart, sink.start = True, None
                writer.write(NO_CONTENT)
            elif path == "/quiet" and local and sink:       # for measuring: ?on=1 turns the room down, ?on=0 back
                asyncio.ensure_future(self.quiet(sink, query.get("on") == "1"))
                writer.write(NO_CONTENT)
            elif path == "/volume" and local and sink:      # from volume-hook
                asyncio.ensure_future(self.sender_set_volume(sink, query.get("airplay", "")))
                writer.write(NO_CONTENT)
            elif path == "/event" and local and sink:       # from event-hook
                name = query.get("name", "?")
                log.debug("%s: event %s", sink.id, name)
                sink.session_event(name, time.monotonic())
                writer.write(NO_CONTENT)
            elif path == "/status":
                body = self.status().encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nConnection: close\r\n"
                             + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            else:
                writer.write(NOT_FOUND)
            await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def serve_stream(self, sink: LiveSink, method: str, writer: asyncio.StreamWriter, peer: str,
                           titles: bool, tap: bool = False) -> None:
        """Sends the sink's stream to speakers that fetch it, or to someone listening in (`tap`):
        that one gets what comes next and changes nothing, so that the speakers carry on as before."""
        writer.write(streaming.stream_response(self.format, titles, self.settings.title))
        if method == "HEAD":
            return
        listener = Listener(peer, self.format, titles)
        log.debug("%s: listener connected: %s%s", sink.id, peer, ", wants track titles" if titles else "")
        playing = any(zone.leader == sink.id for zone in self.zones.values())
        if not tap and not playing and not self.lock.locked() and sink.play_key_pressed(time.monotonic()):
            log.info("%s: play pressed on the speakers; asking the sender to play", sink.id)
            asyncio.ensure_future(self.remote(sink, "Play"))
        if tap:
            chunks: list[bytes] = []
        elif self.settings.in_step:
            chunks = await self.start_in_step(sink, peer)
        else:
            chunks = sink.recent.since(time.monotonic())
        for chunk in chunks:
            listener.offer(chunk, sink.stream_header)
        (sink.taps if tap else sink.listeners).add(listener)
        how = "ended by the bridge"
        try:
            while (data := await listener.queue.get()) is not None:
                listener.queued -= len(data)
                if listener.titles:
                    data = listener.titles.weave(data, sink.now_playing.text(time.monotonic()))
                writer.write(data)
                await writer.drain()
                listener.sent += len(data)
                listener.last_sent = time.monotonic()
        except ConnectionError as error:
            how = f"closed by the speakers ({error.__class__.__name__})"
        finally:
            sink.taps.discard(listener)
            if not tap:
                sink.listener_ended = (time.monotonic(), peer, listener.sent, how)
                sink.listeners.discard(listener)
                for zone in self.zones.values():
                    if zone.leader == sink.id:
                        zone.last_listener = time.monotonic()
            log.debug("%s: listener gone: %s after %d bytes", sink.id, peer, listener.sent)

    # ------------------------------------------------------------ in step with other AirPlay 2 speakers

    async def start_in_step(self, sink: LiveSink, peer: str) -> list[bytes]:
        """What to send speakers that fetch the sink's stream: the audio from what will be due when
        they will have started up, `startup` seconds from now. Waits first, for a moment at most,
        until the audio flows evenly: while the sender delivers its lead the newest audio isn't
        the audio due `lead` seconds from now."""
        began = time.monotonic()
        while time.monotonic() - began < timing.SETTLE_LIMIT and not sink.pace.steady(time.monotonic()):
            await asyncio.sleep(0.02)
        now = time.monotonic()
        newest = sink.fed // streaming.FRAME_BYTES
        startup = timing.startup(self.startups.get(self.zone_key(sink), ()), self.settings.startup, self.settings.lead)
        chunks, begins = sink.recent.starting_at(timing.start_sample(newest, self.settings.lead, startup))
        handed = 0.0 if begins is None else (newest - begins) / streaming.RATE
        sink.start, sink.leave_out = timing.Start(now, sink.fed, handed), 0
        log.debug("%s: starting %s in step after waiting %.2f s for the audio to flow evenly, with the last %.2f s "
                  "for a start-up of %.2f s", sink.id, peer, now - began, handed, startup)
        if self.settings.hold_quiet:
            asyncio.ensure_future(self.hold(sink))
        asyncio.ensure_future(self.measure_start(sink, sink.start))
        return chunks

    async def measure_start(self, sink: LiveSink, start: timing.Start) -> None:
        """Finds out when the speakers really began to play after `start`, from their position
        counter, and leaves out or puts in that much audio, so that they are in step whatever
        time they took. Then keeps the stream where it was, see keep_in_step."""
        estimate = timing.StartEstimate(start.at)
        looks: list[tuple[float, float]] = []   # (when, how far the stream was off)
        while not estimate.enough(time.monotonic()):
            now = time.monotonic()
            looks.append((now, start.off(sink.fed, now)))
            if not await self.read_counter(sink, start, estimate, now):
                return   # started afresh meanwhile: that start is measured instead
        if not estimate.known():
            log.info("%s: couldn't tell when the speakers began to play (%d readings); leaving the stream as it is",
                     sink.id, estimate.readings)
            if self.settings.hold_quiet:
                asyncio.ensure_future(self.release(sink, start, 0.0))
            return
        off = statistics.median(off for at, off in looks if at >= looks[-1][0] - 2.5)   # it wobbles from moment to moment
        late = timing.lateness(estimate.began, start, self.settings.lead, self.settings.sound_delay, off)
        # What they took, counted to their sound, is what the next start of this zone goes by.
        self.startups.setdefault(self.zone_key(sink), deque(maxlen=timing.STARTUPS)).append(
            estimate.began - start.at + self.settings.sound_delay)
        if abs(late) > timing.TOO_FAR:
            zone = next((zone for zone in self.zones.values() if zone.leader == sink.id), None)
            again = time.monotonic() - sink.too_far_at < timing.TOO_FAR_AGAIN
            log.warning("%s: the speakers began %.2f s after they were handed the stream, %.2f s %s; %s", sink.id,
                        estimate.began - start.at, abs(late), "late" if late > 0 else "early",
                        "too far to make up, and so was the last start: leaving them" if again or zone is None
                        else "too far to make up: starting them afresh")
            if zone is not None and not again:
                sink.too_far_at = time.monotonic()
                zone.restart, sink.start = True, None   # held on: the new start is measured and released
            elif self.settings.hold_quiet:
                asyncio.ensure_future(self.release(sink, start, 0.0))
            return
        start.settled, start.zero = off, estimate.began
        log.info("%s: the speakers began %.2f s after they were handed the stream (give or take %.0f ms): %.0f ms %s",
                 sink.id, estimate.began - start.at, estimate.within * 1000, abs(late) * 1000,
                 "late, leaving that much out" if late > 0 else "early, holding the stream back")
        self.move(sink, -late)
        if self.settings.hold_quiet:
            # what is fed now is heard about `lead` seconds later
            asyncio.ensure_future(self.release(sink, start, self.settings.lead + HOLD_MARGIN))
        await self.recount(sink, start)

    async def read_counter(self, sink: LiveSink, start: timing.Start, estimate: timing.StartEstimate,
                           until: float) -> bool:
        """Reads the speakers' position counter into `estimate` until `until`, at least once.
        False if the speakers were started afresh meanwhile."""
        while True:
            await asyncio.sleep(0.06)
            if sink.start is not start:
                return False
            zone = next((zone for zone in self.zones.values() if zone.leader == sink.id), None)
            if zone is not None:
                before = time.monotonic()
                try:
                    seconds = await asyncio.to_thread(zone.renderer.position)
                except Exception as error:
                    log.debug("%s: couldn't read the speakers' position: %s", sink.id, error)
                else:
                    estimate.reading(seconds, before, time.monotonic())
            if time.monotonic() >= until:
                return sink.start is start

    async def recount(self, sink: LiveSink, start: timing.Start) -> None:
        """Reads the speakers' counter again every two minutes while they play this start, and
        makes up what they drifted by: their clock and the sender's don't run quite alike."""
        while sink.start is start:
            await asyncio.sleep(timing.RECOUNT_EVERY)
            estimate = timing.StartEstimate(start.at)
            if not await self.read_counter(sink, start, estimate, time.monotonic() + timing.RECOUNT_SECONDS):
                return
            if not estimate.known(few=True):
                continue
            if drifted := start.recount(estimate.began):
                log.info("%s: the speakers have drifted %.0f ms %s; making that up", sink.id, abs(drifted) * 1000,
                         "behind" if drifted > 0 else "ahead")
                self.move(sink, -drifted)

    async def quiet(self, sink: LiveSink, on: bool, why: str = "as asked") -> None:
        """Turns the sink's room down to almost nothing, or back to where it was: so that the other
        speakers can be heard alone, when measuring. The sender's volume slider stays where it is."""
        zone = next((zone for zone in self.zones.values() if sink.id in zone.key), None)
        if zone is None:
            return
        if on:
            if sink.quieted is None:
                sink.quieted = sink.speaker_volume if sink.speaker_volume is not None else sink.volume
            if sink.quieted is None:
                log.warning("%s: not turning the room down: its volume isn't known yet", sink.id)
                return
            volume = QUIET_VOLUME
        else:
            if sink.quieted is None:
                return
            volume, sink.quieted = sink.quieted, None
        log.info("%s: turning the room %s, %s", sink.id, "down" if on else f"back to {volume}", why)
        sink.volume, sink.volume_set_at = volume, time.monotonic()   # as if the sender had: it isn't told
        try:
            await asyncio.to_thread(zone.renderer.set_room_volume, sink.room_udn, volume)
        except Exception as error:
            log.error("couldn't set the volume: %s", error)

    async def hold(self, sink: LiveSink) -> None:
        """--hold-quiet: turns the rooms of the zone that plays the sink's stream down while their
        start is measured and made up, so that it is never heard out of step."""
        # A new zone is only listed once its speakers were told to play, and they may ask for the
        # stream before that (start_zone turned those rooms down already); a restart has it listed.
        zone = None
        for _ in range(40):
            zone = next((zone for zone in self.zones.values() if zone.leader == sink.id), None)
            if zone is not None:
                break
            await asyncio.sleep(0.05)
        for ident in sorted(zone.key if zone else (sink.id,)):
            room = self.sinks.get(ident)
            if room is not None and not room.holding:
                room.holding = True
                await self.quiet(room, True, "until it plays in step")

    async def release(self, sink: LiveSink, start: timing.Start | None, after: float) -> None:
        """--hold-quiet: turns the held rooms of the sink's zone back up `after` seconds from now,
        unless the speakers have been started afresh meanwhile (that start releases them then)."""
        await asyncio.sleep(after)
        if start is not None and sink.start is not None and sink.start is not start:
            return
        zone = next((zone for zone in self.zones.values() if zone.leader == sink.id), None)
        for ident in sorted(zone.key if zone else (sink.id,)):
            room = self.sinks.get(ident)
            if room is not None and room.holding:
                room.holding = False
                await self.quiet(room, False, "now that it plays in step")

    def zone_key(self, sink: LiveSink) -> frozenset[str]:
        """The rooms of the zone that plays the sink's stream: speakers start faster alone than
        when several rooms play together."""
        zone = next((zone for zone in self.zones.values() if zone.leader == sink.id), None)
        return zone.key if zone else frozenset((sink.id,))

    def move(self, sink: LiveSink, later: float) -> None:
        """Makes the sink's speakers play `later` seconds later, or earlier if negative: puts
        silence into the stream, or leaves that much of what comes next out."""
        amount = int(abs(later) * streaming.RATE) * streaming.FRAME_BYTES
        if later > 0:
            self.feed(sink, bytes(amount))
            if sink.start:
                sink.start.adjusted -= amount
        else:
            sink.leave_out += amount

    def keep_in_step(self, zone: Zone, leader: LiveSink, now: float) -> None:
        """Keeps the zone's speakers where their start was made up, and starts them afresh when
        their stream has run off the sender's timing: the sender skipped or sought, and the audio
        of the new place poured in on top of what the speakers still had to play, or a gap in the
        audio was bridged with silence."""
        start = leader.start
        if start is None or zone.restart or not leader.listeners or not leader.pace.steady(now):
            return
        off = start.off(leader.fed, now)
        if not leader.leave_out and (moved := start.keep(off, now)):
            log.info("%s: the stream has moved %.0f ms %s the sender's timing; making that up", leader.id, abs(moved) * 1000,
                     "behind" if moved > 0 else "ahead of")
            self.move(leader, -moved)
        if start.out_of_step(off, now):
            log.info("%s: the stream is %.2f s %s the sender's timing; starting the speakers afresh", leader.id, abs(off),
                     "behind" if off > 0 else "ahead of")
            zone.restart, leader.start = True, None

    def describe_listeners(self, sink: LiveSink, now: float) -> str:
        """How the speakers' connections for the sink's stream are doing, for the log."""
        per_second = self.format.bytes_per_second
        if sink.listeners:
            return "; ".join(f"{listener.peer} connected for {now - listener.connected:.0f} s, "
                             f"{listener.queued / per_second:.1f} s behind, last took data {now - listener.last_sent:.1f} s ago"
                             for listener in sink.listeners)
        if sink.listener_ended:
            at, peer, sent, how = sink.listener_ended
            return f"no connection; {peer}'s ended {now - at:.1f} s ago after {sent} bytes, {how}"
        return "no connection"

    def status(self) -> str:
        now = time.monotonic()
        lines = [f"{s.id}: room={s.room_name!r} port={s.port} audio_age={now - s.last_audio:.1f}s "
                 f"session_open={s.session_open} sender={s.client} volume={s.volume} listeners={len(s.listeners)}"
                 f"{' with titles' if any(l.titles for l in s.listeners) else ''} track={s.now_playing.text(now)!r}"
                 f"{' yielded' if s.yielded else ''}" for s in self.sinks.values()]
        lines += [f"zone {'+'.join(sorted(zone.key))}: stream of {zone.leader}" for zone in self.zones.values()]
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------ rooms come and go

    def add_sink(self, room: Room) -> None:
        # In step, a speaker may be started with up to `lead` seconds of what came before.
        sink = LiveSink(self.store.identity(room.udn, room.name), room, self.settings.run_dir, self.format,
                        max(streaming.HEAD_START, self.settings.lead + 1.0))
        loop = asyncio.get_running_loop()
        for path, handler in ((sink.fifo, self.on_audio), (sink.metadata_fifo, self.on_metadata)):
            fd = self.open_fifo(path)
            sink.fds.append(fd)
            loop.add_reader(fd, handler, fd, sink)
        sink.tasks = [asyncio.ensure_future(self.run_encoder(sink)), asyncio.ensure_future(self.run_shairport(sink))]
        if self.settings.archive:
            sink.recorder = archive.Recorder(self.settings.archive, archive.FileWriter, self.archiving,
                                             lead=self.settings.lead - (PIPE_AHEAD - archive.AUDIO_LEAD))
        self.sinks[sink.id] = sink
        log.info("%s: AirPlay speaker %r added (port %d)", sink.id, room.name, sink.port)

    def remove_sink(self, sink: LiveSink) -> None:
        if sink.recorder:
            sink.recorder.stop()
        for task in sink.tasks:
            task.cancel()
        for process in (sink.process, sink.encoder):
            if process and process.returncode is None:
                process.terminate()
        loop = asyncio.get_running_loop()
        for fd in sink.fds:
            loop.remove_reader(fd)
            os.close(fd)
        for listener in list(sink.listeners):
            listener.abandon()
        del self.sinks[sink.id]
        log.info("%s: AirPlay speaker %r removed", sink.id, sink.room_name)

    async def run_shairport(self, sink: LiveSink) -> None:
        """Keeps the sink's shairport-sync running and passes what it prints on to the log."""
        while True:
            with open(sink.conf, "w") as file:
                file.write(shairport.configuration(sink.room_name, sink.port, sink.offset, sink.id, sink.fifo,
                                                   sink.metadata_fifo, self.settings.hook_dir, self.settings.lead))
            started = time.monotonic()
            sink.process = await asyncio.create_subprocess_exec(
                self.settings.shairport, "-c", sink.conf, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            assert sink.process.stdout
            async for line in sink.process.stdout:
                if line.strip():
                    log.info("%s: shairport-sync: %s", sink.id, line.decode(errors="replace").rstrip())
            code = await sink.process.wait()
            if sink.renamed:
                sink.renamed = False
                continue   # stopped by the bridge to take the room's new name
            log.error("%s: shairport-sync stopped (%s); starting it again", sink.id, code)
            await asyncio.sleep(1 if time.monotonic() - started > 30 else 5)

    async def run_nqptp(self) -> None:
        """Keeps nqptp running: the clock that AirPlay 2 senders and shairport-sync share. There is
        one per machine, so if another is already running, that one serves and this only watches."""
        yielding = False
        while True:
            started = time.monotonic()
            try:
                process = await asyncio.create_subprocess_exec(
                    self.settings.nqptp, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            except OSError as error:
                log.error("can't run nqptp (%s): %s; AirPlay 2 won't work without it", self.settings.nqptp, error)
                return
            assert process.stdout
            output = (await process.stdout.read()).decode(errors="replace").strip()
            code = await process.wait()
            if shairport.nqptp_ports_taken(output) and time.monotonic() - started < 5:
                if not yielding:
                    log.info("another nqptp is running on this machine; using that one")
                yielding = True
                await asyncio.sleep(30)
                continue
            yielding = False
            log.error("nqptp stopped (%s) %s; starting it again", code, output[-300:])
            await asyncio.sleep(1 if time.monotonic() - started > 30 else 5)

    def update_rooms(self, rooms: dict[str, Room] | None, now: float) -> None:
        """Adds sinks for the rooms the host lists and marks those it has stopped listing.
        `rooms` is None while the host can't be reached."""
        if (rooms is not None) != self.host_reachable:
            self.host_reachable = rooms is not None
            log.info("the Raumfeld host %s", "answers" if self.host_reachable else "doesn't answer")
        by_room = {sink.room_udn: sink for sink in self.sinks.values()}
        for room in sorted((rooms or {}).values(), key=lambda room: room.name):
            if self.seen_rooms.get(room.udn) != room:
                log.debug("room %r: power state %s, %d device(s)", room.name, room.power_state, room.devices)
                self.seen_rooms[room.udn] = room
            sink = by_room.get(room.udn)
            if not room.devices:
                continue   # a room without a device can't play
            if sink is None:
                self.add_sink(room)
            elif sink.room_name != room.name and sink.process and sink.process.returncode is None:
                log.info("%s: the room is now called %r", sink.id, room.name)
                sink.room_name, sink.renamed = room.name, True
                sink.process.terminate()   # comes back under the new name
        if rooms is not None:
            for udn in [udn for udn in self.seen_rooms if udn not in rooms]:
                log.info("room %r is no longer listed", self.seen_rooms.pop(udn).name)
        for sink in self.sinks.values():
            room_now = (rooms or {}).get(sink.room_udn)
            if room_now and room_now.devices:
                sink.room_listed()
            elif sink.room_missing(now, self.settings.grace):
                log.info("%s: room %r has been away for %d s", sink.id, sink.room_name, self.settings.grace)

    async def discover(self) -> None:
        while True:
            rooms: dict[str, Room] | None
            try:
                rooms = await asyncio.to_thread(lambda: self.connect().zone_config().rooms())
            except Exception as error:
                log.debug("couldn't list the rooms: %s", error)
                rooms = None
            self.update_rooms(rooms, time.monotonic())
            await asyncio.sleep(self.settings.discover_interval)

    # ------------------------------------------------------------ Raumfeld control (blocking)

    def connect(self) -> RaumfeldHost:
        """Finds the Raumfeld host: where it was last time first, since it doesn't always answer
        the search, e.g. while waking up."""
        candidates = [self.settings.host, self.store.host(), "search"]
        for address in dict.fromkeys(candidate for candidate in candidates if candidate):
            if address == "search":
                found = None if self.settings.no_search else discover_host()
                if not found:
                    continue
                address = found
            host = RaumfeldHost(address)
            try:
                host.zone_config()
            except OSError as error:
                log.debug("no Raumfeld host at %s: %s", address, error)
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((address, HOST_PORT))
                self.own_ip = str(sock.getsockname()[0])
            self.store.remember_host(address)
            return host
        raise RuntimeError("no Raumfeld host found on the network")

    def start_zone(self, key: frozenset[str], leader: str, force: bool) -> Zone:
        """Groups the rooms of `key` into one zone and has it play the leader's stream."""
        host = self.connect()
        sinks = [self.sinks[ident] for ident in sorted(key)]
        renderer = host.renderer(host.ensure_zone(sink.room_udn for sink in sinks))
        rooms = host.zone_config().rooms()
        for sink in sinks:
            room = rooms.get(sink.room_udn)
            if room and room.power_state and room.power_state != "ACTIVE":
                log.info("waking %s (%s)", sink.room_name, room.power_state.lower().replace("_", " "))
                try:
                    renderer.leave_standby(sink.room_udn)
                except Exception as error:
                    log.warning("couldn't wake %s: %s", sink.room_name, error)
        url = f"http://{self.own_ip}:{self.settings.port}{self.sinks[leader].path}"
        for sink in sinks:
            known = sink.volume
            if known is None and self.settings.hold_quiet and self.settings.in_step:
                try:   # not set by its sender yet: hold it down from what the room has
                    known = renderer.room_volume(sink.room_udn)
                except Exception as error:
                    log.debug("%s: couldn't read the room's volume: %s", sink.id, error)
                if known is not None:
                    sink.volume = known
            if sink.volume is not None:
                volume = sink.volume
                if self.settings.hold_quiet and self.settings.in_step:
                    # held down from the first note until the start is made up, see release
                    if not sink.holding:   # held already: sink.quieted keeps its real volume
                        sink.holding, sink.quieted = True, sink.volume
                        log.info("%s: turning the room down, until it plays in step", sink.id)
                    sink.volume, sink.volume_set_at, volume = QUIET_VOLUME, time.monotonic(), QUIET_VOLUME
                renderer.set_room_volume(sink.room_udn, volume)
        # A zone that just gained or lost a room may still be playing the stream: leave it be then.
        if force or renderer.current_uri() != url or renderer.state() not in PLAYING_STATES:
            renderer.play_stream(url, self.settings.title, self.format.protocol_info)
        log.info("playing %s's stream on %s", leader, " + ".join(sink.room_name for sink in sinks))
        return Zone(key, leader, renderer, url)

    def stop_zone(self, zone: Zone) -> None:
        # Leave the speakers alone if somebody switched them to another source meanwhile.
        if zone.renderer.current_uri() == zone.url:
            zone.renderer.stop()
        log.info("stopped %s", " + ".join(self.sinks[ident].room_name for ident in sorted(zone.key)))
        # Rooms still held down by --hold-quiet get their volume back, now that they are silent.
        for ident in sorted(zone.key):
            room = self.sinks.get(ident)
            if room is not None and room.holding and room.quieted is not None:
                volume, room.quieted, room.holding = room.quieted, None, False
                room.volume, room.volume_set_at = volume, time.monotonic()
                try:
                    zone.renderer.set_room_volume(room.room_udn, volume)
                    log.info("%s: turning the room back to %d, as it stopped while held down", room.id, volume)
                except Exception as error:
                    log.error("couldn't set the volume: %s", error)

    def read_speakers(self, zone: Zone) -> tuple[str, dict[str, int | None], str]:
        """The zone's transport state, its rooms' volumes and what it plays, as the speakers report them."""
        volumes = {ident: zone.renderer.room_volume(self.sinks[ident].room_udn) for ident in zone.key}
        return zone.renderer.state(), volumes, zone.renderer.current_uri()

    def locate(self, zone: Zone) -> tuple[Renderer | None, list[str]]:
        """Where the zone's rooms are now: the renderer of the Raumfeld zone that holds the leader's
        room (None if it is in no zone), and the ids of the sinks whose rooms aren't with it."""
        host = self.connect()
        config = host.zone_config()
        home = config.zone_of(self.sinks[zone.leader].room_udn)
        strays = [ident for ident in zone.key if home is None or config.zone_of(self.sinks[ident].room_udn) != home]
        return (host.renderer(home) if home else None), strays

    # ------------------------------------------------------------ keeping zones in line with the plan

    async def reconcile(self, now: float) -> None:
        """Brings the zones that play in line with the sinks that should."""
        playing = {key: zone.leader for key, zone in self.zones.items()}
        plan = plan_zones(self.sinks.values(), playing, now, self.settings.pause_after, self.settings.idle_timeout)
        if plan == playing and not any(zone.restart for zone in self.zones.values()):
            return
        if now < self.retry_after:
            return
        async with self.lock:
            forced: set[frozenset[str]] = set()
            for key, zone in list(self.zones.items()):
                if plan.get(key) == zone.leader and not zone.restart:
                    continue
                del self.zones[key]
                if zone.restart and plan.get(key) == zone.leader:
                    log.warning("restarting playback on %s", "+".join(sorted(key)))
                    forced.add(key)
                # A planned zone that keeps this one's stream and some of its rooms takes over: no stop.
                # In step, it is started afresh all the same: the rooms it gained play what the zone
                # plays as Raumfeld has it, a start nobody measured, and the measurement going on is
                # for a zone that is gone. A fresh start is measured and made up (and held down).
                elif any(leader == zone.leader and key & other for other, leader in plan.items()):
                    if self.settings.in_step:
                        for other, leader in plan.items():
                            if leader == zone.leader and key & other and other != key:
                                log.info("%s: %s join the zone; starting it afresh, in step", zone.leader,
                                         " + ".join(self.sinks[i].room_name for i in sorted(other - key)))
                                forced.add(other)
                                self.sinks[zone.leader].start = None
                else:
                    try:
                        await asyncio.to_thread(self.stop_zone, zone)
                    except OSError as error:
                        # Raumfeld has dissolved the zone already, as when its rooms were regrouped.
                        log.debug("the zone to stop is gone: %s", error)
                    except Exception as error:
                        log.error("couldn't stop playback: %s", error)
                    # The host can leave its connection open after a stop. Close it, so that it isn't
                    # mistaken for a stalled listener the next time this stream plays.
                    for listener in list(self.sinks[zone.leader].listeners):
                        listener.abandon()
            for key, leader in plan.items():
                if key in self.zones:
                    continue
                try:
                    self.zones[key] = await asyncio.to_thread(self.start_zone, key, leader, key in forced)
                except Exception as error:
                    log.error("couldn't start playback: %s", error)
                    self.retry_after = time.monotonic() + 5
                    break

    def let_go(self, zone: Zone, idents: set[str] | frozenset[str], reason: str) -> None:
        """Stops claiming these rooms of the zone: somebody chose something else for them."""
        for ident in idents:
            self.sinks[ident].let_go()
        log.info("%s: %s; leaving %s alone until the sender plays again", "+".join(sorted(zone.key)), reason,
                 " + ".join(self.sinks[ident].room_name for ident in sorted(idents)))
        if set(idents) == set(zone.key):
            # Nothing of this session is heard any more: have the sender show that.
            asyncio.ensure_future(self.remote(self.sinks[zone.leader], "Pause"))

    # ------------------------------------------------------------ volume and the speakers' keys

    async def sender_set_volume(self, sink: LiveSink, value: str) -> None:
        """The sender moved its volume: -30 (quiet) to 0 (full) dB, -144 for mute."""
        try:
            airplay = float(value)
        except ValueError:
            return
        volume = sink.sender_set_volume(airplay, time.monotonic(), self.settings.max_volume)
        if volume is None:
            log.debug("%s: not applying the sender's volume (AirPlay %.1f)", sink.id, airplay)
            return
        log.debug("%s: volume %s (AirPlay %.1f)", sink.id, volume, airplay)
        if sink.holding and sink.quieted is not None:
            sink.quieted = volume   # applied when the room is turned back up
            sink.volume = QUIET_VOLUME
            return
        zone = next((zone for zone in self.zones.values() if sink.id in zone.key), None)
        if zone:
            try:
                await asyncio.to_thread(zone.renderer.set_room_volume, sink.room_udn, volume)
            except Exception as error:
                log.error("couldn't set the volume: %s", error)

    async def read_track(self, sink: LiveSink) -> None:
        """Passes the sender's now-playing record on to the sink's archive recorder."""
        try:
            process = await asyncio.create_subprocess_exec(
                *archive.now_playing_command(sink.id), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            output, _ = await asyncio.wait_for(process.communicate(), timeout=5)
        except (OSError, asyncio.TimeoutError) as error:
            log.debug("%s: can't read the now-playing record: %s", sink.id, error)
            return
        track = archive.parse_now_playing(output)
        if track and sink.recorder:
            sink.recorder.record(track)

    async def clean_archive(self) -> None:
        removed = await asyncio.to_thread(archive.remove_leftovers, self.settings.archive)
        if removed:
            log.info("archive: removed %d cut-off recordings", removed)

    def archive_tick(self, now: float) -> None:
        for sink in self.sinks.values():
            if not sink.recorder:
                continue
            playing = now - sink.last_audio < 1.0
            if sink.track_due and now >= sink.track_due or playing and not sink.track_due:
                # As reported, and every 5 seconds while audio flows, in case a report was missed.
                sink.track_due = now + 5.0 if playing else 0.0
                asyncio.ensure_future(self.read_track(sink))
            if not playing and now - sink.last_audio < 3.0:
                sink.recorder.idle()

    async def remote(self, sink: LiveSink, method: str, *arguments: str) -> None:
        """Sends a remote-control command back to the sink's sender."""
        try:
            process = await asyncio.create_subprocess_exec(
                *shairport.remote_command(sink.id, method, *arguments),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, errors = await asyncio.wait_for(process.communicate(), timeout=5)
            if process.returncode:
                log.error("%s: remote command %s failed: %s", sink.id, method, errors.decode(errors="replace").strip())
        except (OSError, asyncio.TimeoutError) as error:
            log.error("%s: remote command %s failed: %s", sink.id, method, error)

    async def observe(self) -> None:
        """Watches the speakers of the playing zones for what the bridge didn't do itself: a press
        of their keys, which is passed back to the sender, and another source or grouping chosen
        for them, which the bridge yields to."""
        while True:
            await asyncio.sleep(0.5)
            for zone in list(self.zones.values()):
                await self.observe_zone(zone, time.monotonic())

    async def observe_zone(self, zone: Zone, now: float) -> None:
        def current() -> bool:
            return self.zones.get(zone.key) is zone and not self.lock.locked()   # not stopped or being rearranged

        reading: tuple[str, dict[str, int | None], str] | None
        try:
            reading = await asyncio.to_thread(self.read_speakers, zone)
        except Exception as error:
            log.debug("couldn't read the speakers: %s", error)
            reading = None
        if not current():
            return
        if reading is None or now - zone.located_at > 3:
            # Are the rooms still together? Somebody may have regrouped them, e.g. in the Raumfeld app.
            zone.located_at = now
            try:
                renderer, strays = await asyncio.to_thread(self.locate, zone)
            except Exception as error:
                log.debug("couldn't locate the rooms: %s", error)
                return
            if not current():
                return
            # Acted on only when seen twice in a row: the host's list can be in flux for a moment.
            confirmed, zone.strays = zone.strays & set(strays), set(strays)
            if confirmed:
                self.let_go(zone, confirmed, "rooms were regrouped")
                return
            if strays or renderer is None:
                return
            zone.renderer = renderer   # the zone's renderer changes when rooms are added to it
        if reading is None:
            return
        state, volumes, uri = reading
        leader = self.sinks[zone.leader]
        if uri and uri != zone.url:
            self.let_go(zone, zone.key, "the speakers were given another source")
            return
        if state != zone.speaker_state:
            log.debug("speakers of %s report state %s (was %s)", "+".join(sorted(zone.key)), state, zone.speaker_state)
            if state == PAUSED_STATE and zone.speaker_state in PLAYING_STATES and not leader.paused_at:
                log.info("%s: pause pressed on the speakers; asking the sender to pause", leader.id)
                asyncio.ensure_future(self.remote(leader, "Pause"))
            zone.speaker_state = state
        zone.speakers_played = zone.speakers_played or state in PLAYING_STATES
        # Speakers that have just been told to play, as when waking from standby, report being
        # stopped until they start: restarting them then would only start them over and over.
        settling = not zone.speakers_played and now - zone.started < SPEAKERS_SETTLE
        if state in STOPPED_STATES and now - leader.last_audio < 0.15 and not settling:
            # The speakers dropped the stream (the bridge restarted, a network hiccup) while the
            # audio keeps coming: play it again.
            log.warning("the speakers stopped playing %s's stream (%s)", leader.id, self.describe_listeners(leader, now))
            zone.restart, zone.speaker_state = True, None
        for ident, volume in volumes.items():
            airplay = self.sinks[ident].speakers_report_volume(volume, now, self.settings.max_volume)
            if airplay is not None:
                log.debug("%s: the speakers are at volume %s; telling the sender", ident, volume)
                asyncio.ensure_future(self.remote(self.sinks[ident], "SetAirplayVolume", "d", f"{airplay:.2f}"))

    # ------------------------------------------------------------ the main loop

    def log_statistics(self, now: float) -> None:
        for sink in self.sinks.values():
            if sink.stats["bytes"]:
                log.debug("%s: audio in %d bytes/s (expected %d), peak %d of 32767, listeners %d, backlog %d bytes",
                          sink.id, sink.stats["bytes"] / (now - self.stats_since), streaming.PCM_BYTES_PER_SECOND,
                          sink.stats["peak"], len(sink.listeners), max((l.queued for l in sink.listeners), default=0))
            if sink.start and sink.listeners:
                log.debug("%s: in step: the stream is %+.3f s off the sender's timing", sink.id, sink.start.off(sink.fed, now))
            sink.stats = {"bytes": 0, "peak": 0}
        self.stats_since = now

    async def supervise(self) -> None:
        gap_filler = streaming.silence(0.05)
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            if now - self.stats_since >= 5:
                self.log_statistics(now)
            await self.reconcile(now)
            self.archive_tick(now)
            for sink in [sink for sink in self.sinks.values() if sink.gone]:
                if not any(sink.id in zone.key for zone in self.zones.values()):
                    self.remove_sink(sink)
            for sink in self.sinks.values():
                if not sink.flushed and now - sink.last_audio > 0.6 and not sink.listeners:
                    # Push what the encoder still holds from before the pause out while nobody listens.
                    self.feed(sink, streaming.silence(0.5))
                    sink.flushed = True
            for zone in self.zones.values():
                leader = self.sinks[zone.leader]
                idle = now - leader.last_audio
                if self.settings.in_step:
                    self.keep_in_step(zone, leader, now)
                if idle > 0.15 and leader.listeners:
                    self.feed(leader, gap_filler)   # keeps the speakers' stream alive until the audio arrives
                elif idle < 0.15 and not leader.listeners and now - zone.last_listener > 15:
                    # Audio is coming in but the speakers aren't fetching it (any more): start over.
                    log.warning("the speakers aren't fetching %s's stream (%s)", leader.id, self.describe_listeners(leader, now))
                    zone.restart, zone.last_listener = True, now

    async def run(self) -> None:
        os.makedirs(self.settings.run_dir, exist_ok=True)
        server = await asyncio.start_server(self.handle_http, "0.0.0.0", self.settings.port)
        log.info("serving on port %d; looking for Raumfeld rooms", self.settings.port)
        async with server:
            if self.settings.nqptp:
                asyncio.ensure_future(self.run_nqptp())
            if self.settings.archive:
                asyncio.ensure_future(self.clean_archive())
            asyncio.ensure_future(self.discover())
            asyncio.ensure_future(self.observe())
            await self.supervise()
