# SPDX-License-Identifier: GPL-3.0-or-later
"""What the bridge says when the sound drops: the kernel's statistics as the Pi's kernel gives
them, telling the causes apart, a start and a stream's health in words, and the lines the
bridge logs when a connection for a stream ends or begins that it didn't ask for."""

import asyncio
import contextlib
import errno
import io
import tempfile
import unittest
from dataclasses import replace

from raumfeld_airplay import diagnostics, streaming
from raumfeld_airplay.__main__ import parse
from raumfeld_airplay.bridge import Zone
from raumfeld_airplay.diagnostics import ConnectionEnd, Fetch, Health, Start, TcpInfo
from raumfeld_airplay.upnp import Renderer

from .test_api import House
from .test_protocols import DESCRIPTION

# struct tcp_info of the Pi's kernel (6.18, 280 bytes) on 2026-12-29, of a connection to the bridge
# on 127.0.0.1 that had sent a request of 24 bytes and received the 425 bytes of /status.
TCP_INFO = bytes.fromhex(
    "0100000000079901e01c0300409c00000080000018020000000000000000000000000000000000000000000000000000000000000000"
    "000000000000ffff0000d7ff00004200000024000000ffffff7f0a000000cbff00000300000000000000d7ff0000000000003a22834c"
    "02000000ffffffffffffffff1900000000000000a9010000000000000400000003000000000000001b0000000100000001000000bd84"
    "5648000000000000000000000000000000000000000000000000000000000200000000000000180000000000000000000000000000000"
    "0000000000000000000000000000100000001000000000000000000000000000000000000000000000000000000000000000000000000"
    "000000000000000000")

HEALTHY = TcpInfo(unacked=0, lost=0, retransmitting=0, total_retrans=12, rtt=0.002, last_data_sent=0.09,
                  last_ack_recv=0.09, notsent_bytes=0, busy_time=30.0, rwnd_limited=0.0, sndbuf_limited=0.0,
                  snd_wnd=1_048_576)
# A connection that was keeping up, closed by the host after half an hour.
CLOSED = ConnectionEnd(peer="192.168.0.65", how=diagnostics.HOST_CLOSED, error="EPIPE", lasted=1843.0, sent=201_534_112,
                       behind=0.0, queued=0, buffered=0, since_sent=0.09, since_encoder=0.09, since_audio=0.02,
                       tcp=HEALTHY, tcp_age=0.4, earlier=replace(HEALTHY, busy_time=29.0), window=10.0)


class TheKernelsView(unittest.TestCase):
    def test_the_pi_s_struct_is_read(self) -> None:
        self.assertEqual(len(TCP_INFO), 280)
        info = diagnostics.parse_tcp_info(TCP_INFO)
        assert info
        self.assertEqual((info.unacked, info.lost, info.retransmitting, info.total_retrans), (0, 0, 0, 0))
        self.assertEqual(info.rtt, 66e-6)
        self.assertEqual((info.last_data_sent, info.last_ack_recv), (0.0, 0.0))
        self.assertEqual((info.notsent_bytes, info.snd_wnd), (0, 65536))
        self.assertEqual((info.busy_time, info.rwnd_limited, info.sndbuf_limited), (0.0, 0.0, 0.0))

    def test_fields_are_where_the_kernel_puts_them(self) -> None:
        data = bytearray(TCP_INFO)
        for offset, size, value in ((2, 1, 3), (24, 4, 17), (56, 4, 4200), (68, 4, 2500), (100, 4, 9), (144, 4, 70_000),
                                    (168, 8, 9_000_000), (176, 8, 8_200_000), (184, 8, 500_000), (228, 4, 0)):
            data[offset:offset + size] = value.to_bytes(size, "little")
        self.assertEqual(diagnostics.parse_tcp_info(bytes(data)), TcpInfo(
            unacked=17, lost=0, retransmitting=3, total_retrans=9, rtt=0.0025, last_data_sent=0.0, last_ack_recv=4.2,
            notsent_bytes=70_000, busy_time=9.0, rwnd_limited=8.2, sndbuf_limited=0.5, snd_wnd=0))

    def test_an_older_kernel_s_shorter_struct_gives_what_it_has(self) -> None:
        old = diagnostics.parse_tcp_info(TCP_INFO[:104])     # Linux 2.6: up to the count of retransmits
        assert old
        self.assertEqual((old.total_retrans, old.rtt), (0, 66e-6))
        self.assertEqual((old.notsent_bytes, old.busy_time, old.rwnd_limited, old.sndbuf_limited, old.snd_wnd),
                         (None, None, None, None, None))
        middle = diagnostics.parse_tcp_info(TCP_INFO[:192])  # Linux 4.10: the limits, not yet the peer's window
        assert middle
        self.assertEqual((middle.notsent_bytes, middle.rwnd_limited, middle.snd_wnd), (0, 0.0, None))
        self.assertIsNone(diagnostics.parse_tcp_info(TCP_INFO[:103]), "too short to say anything")
        self.assertIsNone(diagnostics.parse_tcp_info(b""))

    def test_a_socket_that_cannot_be_asked_gives_nothing(self) -> None:
        class Closed:
            def getsockopt(self, level: int, optname: int, buflen: int, /) -> bytes:
                raise OSError(errno.EBADF, "Bad file descriptor")

        self.assertIsNone(diagnostics.read_tcp_info(Closed()))
        self.assertIsNone(diagnostics.read_tcp_info(None))


class WhoEndedIt(unittest.TestCase):
    def test_by_the_error_and_whether_the_host_had_closed(self) -> None:
        reset = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
        pipe = BrokenPipeError(errno.EPIPE, "Broken pipe")
        for error, peer_closed, expected in (
                (pipe, True, (diagnostics.HOST_CLOSED, "EPIPE")),              # it closed, then refused what followed
                (reset, True, (diagnostics.HOST_CLOSED, "ECONNRESET")),
                (reset, False, (diagnostics.HOST_RESET, "ECONNRESET")),        # it never said goodbye
                (ConnectionResetError("Connection lost"), False, (diagnostics.HOST_RESET, "ConnectionResetError")),
                (TimeoutError(errno.ETIMEDOUT, "Connection timed out"), False, (diagnostics.TIMED_OUT, "ETIMEDOUT")),
                (TimeoutError(errno.ETIMEDOUT, "Connection timed out"), True, (diagnostics.TIMED_OUT, "ETIMEDOUT")),
                (OSError(errno.EHOSTUNREACH, "No route to host"), False, (diagnostics.WRITE_ERROR, "EHOSTUNREACH")),
                (OSError(errno.ENOBUFS, "No buffer space"), False, (diagnostics.WRITE_ERROR, "ENOBUFS")),
                (None, False, (diagnostics.BRIDGE_ENDED, "")),
                (None, True, (diagnostics.BRIDGE_ENDED, ""))):
            self.assertEqual(diagnostics.how_ended(error, peer_closed), expected, f"{error!r}, {peer_closed}")
        self.assertEqual(diagnostics.how_ended(None, False, dropped=True), (diagnostics.BRIDGE_DROPPED, ""))
        self.assertEqual(diagnostics.how_ended(pipe, True, dropped=True), (diagnostics.BRIDGE_DROPPED, ""))


class WhatItLooksLike(unittest.TestCase):
    def test_a_connection_that_kept_up_and_was_closed_is_the_host_s_choice(self) -> None:
        self.assertEqual(diagnostics.likely_cause(CLOSED), diagnostics.HOST_CHOSE)
        self.assertEqual(diagnostics.likely_cause(replace(CLOSED, how=diagnostics.HOST_RESET)), diagnostics.HOST_CHOSE)
        # Without the kernel's statistics, as on a system that isn't Linux, the rest still says so.
        self.assertEqual(diagnostics.likely_cause(replace(CLOSED, tcp=None, earlier=None)), diagnostics.HOST_CHOSE)

    def test_a_full_receive_window_is_the_host_not_reading(self) -> None:
        stalled = replace(CLOSED, how=diagnostics.BRIDGE_DROPPED, behind=6.2, queued=744_000, since_sent=5.9)
        shut = replace(stalled, tcp=replace(HEALTHY, snd_wnd=0, notsent_bytes=180_000))
        self.assertEqual(diagnostics.likely_cause(shut), diagnostics.HOST_NOT_READING)
        # The window is open again at the last look, but was full for most of the ten seconds before.
        mostly = replace(stalled, tcp=replace(HEALTHY, rwnd_limited=8.2), earlier=replace(HEALTHY, rwnd_limited=1.0))
        self.assertEqual(diagnostics.likely_cause(mostly), diagnostics.HOST_NOT_READING)
        briefly = replace(stalled, tcp=replace(HEALTHY, rwnd_limited=2.0), earlier=replace(HEALTHY, rwnd_limited=1.0))
        self.assertEqual(diagnostics.likely_cause(briefly), diagnostics.NOT_KEEPING_UP)

    def test_segments_sent_again_and_no_answer_are_the_network(self) -> None:
        resent = replace(CLOSED, tcp=replace(HEALTHY, total_retrans=40), earlier=HEALTHY)
        self.assertEqual(diagnostics.likely_cause(resent), diagnostics.NETWORK)
        silent = replace(CLOSED, how=diagnostics.BRIDGE_DROPPED, behind=6.1,
                         tcp=replace(HEALTHY, unacked=23, last_ack_recv=6.0, retransmitting=4))
        self.assertEqual(diagnostics.likely_cause(silent), diagnostics.NETWORK)
        # Segments in flight that were answered a moment ago are how a stream normally looks.
        flowing = replace(CLOSED, tcp=replace(HEALTHY, unacked=4, last_ack_recv=0.01))
        self.assertEqual(diagnostics.likely_cause(flowing), diagnostics.HOST_CHOSE)
        # A few retransmits over half an hour, none of them lately, are nothing.
        self.assertEqual(diagnostics.likely_cause(replace(CLOSED, earlier=HEALTHY)), diagnostics.HOST_CHOSE)
        gave_up = replace(CLOSED, how=diagnostics.TIMED_OUT, error="ETIMEDOUT", tcp=None, earlier=None)
        self.assertEqual(diagnostics.likely_cause(gave_up), diagnostics.NETWORK)

    def test_a_silent_encoder_is_the_bridge_whatever_else_shows(self) -> None:
        dry = replace(CLOSED, since_encoder=4.0, since_sent=4.0)
        self.assertEqual(diagnostics.likely_cause(dry), diagnostics.RAN_DRY)

    def test_falling_behind_without_statistics_is_said_as_that(self) -> None:
        behind = replace(CLOSED, how=diagnostics.BRIDGE_DROPPED, behind=6.3, tcp=None, earlier=None)
        self.assertEqual(diagnostics.likely_cause(behind), diagnostics.NOT_KEEPING_UP)
        self.assertEqual(diagnostics.likely_cause(replace(CLOSED, how=diagnostics.BRIDGE_ENDED)), diagnostics.UNCLEAR)

    def test_the_end_is_told_in_one_line(self) -> None:
        self.assertEqual(
            diagnostics.describe_end(CLOSED),
            "closed by the host (EPIPE) after 1843 s and 201534112 bytes; 0.0 s of the stream (0 bytes) were waiting "
            "for it, 0 bytes on their way to the socket, it last took data 0.09 s before; kernel 0.4 s before: "
            "0 segments unacknowledged, 12 sent again in all (0 in the last 10 s), round trip 2.0 ms, last answer "
            "0.1 s before, 0 bytes unsent in the socket, the host's window 1048576 bytes, of the last 10 s busy 1.0 s, "
            "the host's window full 0.0 s, the socket's buffer full 0.0 s; the encoder last produced 0.09 s before, "
            "audio last arrived 0.02 s before. Looks like: the host ended a connection that was keeping up")
        bare = diagnostics.describe_end(replace(CLOSED, tcp=None, earlier=None))
        self.assertIn("; no kernel statistics; ", bare)
        old = diagnostics.describe_end(replace(CLOSED, tcp=diagnostics.parse_tcp_info(TCP_INFO[:104]), earlier=None))
        self.assertIn("0 sent again in all, round trip 0.1 ms, last answer 0.0 s before; the encoder", old)


class FetchedAnew(unittest.TestCase):
    PLAYED = [(100.0, "TRANSITIONING"), (102.0, "PLAYING")]

    def test_states_polled_between_two_moments(self) -> None:
        changes = self.PLAYED + [(500.0, "TRANSITIONING"), (530.0, "PLAYING")]
        self.assertEqual(diagnostics.states_between(changes, 300.0, 400.0), ["PLAYING"])
        self.assertEqual(diagnostics.states_between(changes, 499.0, 501.0), ["PLAYING", "TRANSITIONING"])
        self.assertEqual(diagnostics.states_between(changes, 499.0, 531.0), ["PLAYING", "TRANSITIONING", "PLAYING"])
        self.assertEqual(diagnostics.states_between(changes, 510.0, 520.0), ["TRANSITIONING"])
        self.assertEqual(diagnostics.states_between(changes, 50.0, 60.0), [], "not polled yet")
        self.assertEqual(diagnostics.states_between([], 0.0, 9.0), [])

    def test_a_new_connection_is_told_by_the_one_before(self) -> None:
        before = Fetch("192.168.0.65", 100.0, ended=1943.0, sent=201_534_112, how=diagnostics.HOST_CLOSED)
        again = Fetch("192.168.0.65", 1943.3)
        self.assertEqual(diagnostics.describe_refetch([before, again], self.PLAYED, 1943.3),
                         "0.3 s after its previous connection was closed by the host; "
                         "the renderer was polled as PLAYING throughout")
        changed = self.PLAYED + [(1943.1, "TRANSITIONING")]
        self.assertTrue(diagnostics.describe_refetch([before, again], changed, 1943.3).endswith(
            "in between the renderer was polled as PLAYING, then TRANSITIONING"))
        # A request for the headers only is no connection to compare with.
        head = Fetch("192.168.0.65", 1943.2, head=True, ended=1943.2, how="answered")
        self.assertTrue(diagnostics.describe_refetch([before, head, again], self.PLAYED, 1943.3).startswith("0.3 s after"))

    def test_a_second_connection_beside_the_first(self) -> None:
        open_one = Fetch("192.168.0.65", 100.0)
        self.assertEqual(diagnostics.describe_refetch([open_one, Fetch("192.168.0.65", 1943.0)], self.PLAYED, 1943.0),
                         "while its connection of 1843 s ago is still open")
        self.assertEqual(diagnostics.describe_refetch([Fetch("192.168.0.65", 5.0)], [], 5.0),
                         "its first connection in a while")


class HowAStartWent(unittest.TestCase):
    def start(self) -> Start:
        # The sender began at 1000; the speakers took 20 s to answer the request to play.
        return Start(began=1000.2, grouped=1001.0, prepared=1001.5, asked=1001.5, answered=1021.5, wanted=1000.0)

    def test_it_is_told_once_a_connection_stayed_and_the_renderer_plays(self) -> None:
        start = self.start()
        probe = Fetch("192.168.0.65", 1002.0, ended=1002.2, sent=8192, how=diagnostics.HOST_CLOSED)
        stays = Fetch("192.168.0.65", 1003.0)
        self.assertFalse(start.due([probe, stays], 1004.0), "the connection is a second old")
        self.assertFalse(start.due([probe, stays], 1010.0), "the renderer hasn't said that it plays")
        start.playing = 1023.0
        self.assertFalse(start.due([probe], 1024.0), "no connection is left")
        self.assertTrue(start.due([probe, stays], 1024.0))
        self.assertEqual(
            start.describe([Fetch("192.168.0.65", 400.0, ended=900.0), probe, stays], 1024.0),
            "set out 0.2 s after the sender began; grouping the rooms took 0.8 s; waking them and setting volumes "
            "0.5 s; the speakers answered the request to play after 20.0 s; the host fetched the stream 0.5 s after "
            "the request, made 2 connections (one closed by the host after 0.2 s and 8192 bytes), of which the one "
            "begun after 1.5 s stayed; the renderer reported PLAYING after 21.5 s")
        start.reported = True
        self.assertFalse(start.due([probe, stays], 1030.0), "told once")

    def test_it_is_told_anyway_after_a_minute(self) -> None:
        start = self.start()
        head = Fetch("192.168.0.65", 1002.0, head=True, ended=1002.0, how="answered")
        self.assertFalse(start.due([head], 1061.0))
        self.assertTrue(start.due([head], 1061.5))
        self.assertEqual(
            start.describe([head], 1061.5).split("; ")[-2:],
            ["the host hasn't fetched the stream 60 s later (1 requests for its headers only)",
             "the renderer hasn't reported PLAYING 60 s later"])

    def test_one_connection_that_stays_is_the_plain_case(self) -> None:
        start = self.start()
        start.playing = 1004.0
        text = start.describe([Fetch("192.168.0.65", 1001.9)], 1005.0)
        self.assertIn("; the host fetched the stream 0.4 s after the request; the renderer reported PLAYING after 2.5 s", text)

    def test_a_zone_that_took_over_a_playing_stream_keeps_its_connection(self) -> None:
        start = Start(began=1000.0, grouped=1001.0, prepared=1001.2, wanted=400.0, playing=1001.7)
        kept = Fetch("192.168.0.65", 400.0)
        self.assertTrue(start.due([kept], 1002.0))
        self.assertEqual(start.describe([kept], 1002.0),
                         "grouping the rooms took 1.0 s; waking them and setting volumes 0.2 s; the speakers were playing "
                         "the stream already; the host kept the connection it had; the renderer reported PLAYING "
                         "after 1.7 s")


class HowAStreamKeeps(unittest.TestCase):
    def nominal(self, since: float) -> Health:
        health = Health(since)
        health.listeners(1, since)
        health.backlog, health.encoder_gap, health.send_gap, health.slowest_poll = 0.03, 0.11, 0.12, 0.04
        return health

    def test_nothing_off_is_told_every_ten_minutes(self) -> None:
        health = self.nominal(0.0)
        self.assertEqual(health.off(), [])
        self.assertFalse(health.due(60.0))
        self.assertFalse(health.due(599.0))
        self.assertTrue(health.due(600.0))
        self.assertEqual(health.describe(600.0),
                         "last 600 s: 1 listener, backlog up to 0.03 s, encoder gaps up to 0.11 s, gaps between sends "
                         "up to 0.12 s, 0 segments sent again, the host's answers took up to 0.04 s. All as it should be")

    def test_something_off_is_told_within_the_minute_but_not_more_often(self) -> None:
        health = self.nominal(0.0)
        health.retransmits = 14
        health.backlog = 1.8
        self.assertFalse(health.due(59.0))
        self.assertTrue(health.due(60.0))
        self.assertTrue(health.describe(60.0).endswith("14 segments sent again, the host's answers took up to 0.04 s. "
                                                       "Off: backlog, retransmits"))

    def test_what_counts_as_off(self) -> None:
        def off(**changes: float) -> list[str]:
            health = self.nominal(0.0)
            for name, value in changes.items():
                setattr(health, name, value)
            return health.off()

        self.assertEqual(off(encoder_gap=0.6), ["encoder"])
        self.assertEqual(off(send_gap=3.0, backlog=2.9), ["backlog", "sending"])
        self.assertEqual(off(slowest_poll=4.0), ["polls"])
        self.assertEqual(off(failed_polls=1), ["polls"])
        self.assertEqual(off(connections=1, endings=1), ["connections"])
        health = self.nominal(0.0)
        health.listeners(0, 30.0)
        self.assertEqual(health.off(), ["listeners"])
        self.assertIn("0 to 1 listeners", health.describe(60.0))
        self.assertIn(", 1 new connections and 1 ended.", replace(self.nominal(0.0), connections=1, endings=1).describe(60.0))

    def test_the_encoder_s_silence_counts_only_while_somebody_listens(self) -> None:
        health = Health(100.0)
        health.listeners(0, 100.0)
        health.encoder(last_output=40.0, now=130.0)     # idle before the host connected: nobody missed anything
        self.assertEqual(health.encoder_gap, 0.0)
        health.listeners(1, 130.0)
        health.encoder(last_output=40.0, now=130.2)
        self.assertAlmostEqual(health.encoder_gap, 0.2)
        health.encoder(last_output=130.3, now=132.0)
        self.assertAlmostEqual(health.encoder_gap, 1.7)
        health.encoder(last_output=132.0, now=132.1)
        self.assertAlmostEqual(health.encoder_gap, 1.7, msg="the longest is kept")


class TheHeadStart(unittest.TestCase):
    def test_any_head_start_that_can_be_asked_for_fits(self) -> None:
        """A head start waits for its listener all at once: none of it may be refused, or the
        speakers would get a stream with a hole. FLAC of audio it can't compress is a little
        larger than the PCM; MP3 is what it says."""
        worst = {"flac": int(streaming.PCM_BYTES_PER_SECOND * 1.01), "mp3": streaming.MP3.bytes_per_second}
        for fmt in streaming.FORMATS.values():
            for seconds in (0.0, 0.5, streaming.HEAD_START, 5.0, streaming.MAX_HEAD_START):
                listener = streaming.Listener("192.168.0.65", fmt, head_start=seconds)
                piece = streaming.FLAC_FRAME_SYNC + bytes(worst[fmt.name] // 10 - 2)   # a tenth of a second
                taken = [listener.offer(piece, b"fLaC") for _ in range(round(seconds * 10))]
                self.assertNotIn(False, taken, f"{seconds} s of {fmt.name}")

    def test_the_usual_head_start_leaves_the_backlog_limit_where_it_was(self) -> None:
        self.assertEqual(streaming.backlog_seconds(streaming.HEAD_START), streaming.BACKLOG_SECONDS)
        self.assertEqual(streaming.backlog_seconds(0.0), streaming.BACKLOG_SECONDS)
        self.assertEqual(streaming.backlog_seconds(8.0), 12.0, "a longer one moves it by as much")

    def test_a_listener_with_a_long_head_start_is_still_given_up_when_it_stalls(self) -> None:
        listener = streaming.Listener("192.168.0.65", streaming.MP3, head_start=8.0)
        second = bytes(streaming.MP3.bytes_per_second)
        self.assertEqual([listener.offer(second) for _ in range(14)], [True] * 13 + [False])

    def test_the_option_takes_only_what_fits(self) -> None:
        self.assertEqual(parse([])[0].head_start, 2.0)
        self.assertEqual(parse(["--head-start", "4.5"])[0].head_start, 4.5)
        self.assertEqual(parse(["--head-start", "0"])[0].head_start, 0.0)
        for value in ("8.5", "-1", "nan", "long"):
            # argparse says why on standard error.
            with self.assertRaises(SystemExit, msg=value), contextlib.redirect_stderr(io.StringIO()):
                parse(["--head-start", value])

    def test_how_far_behind_a_listener_is(self) -> None:
        listener = streaming.Listener("192.168.0.65", streaming.MP3)
        self.assertEqual(listener.behind(100.0), 0.0)
        for produced in (98.0, 99.0, 99.9):     # a head start: produced before the listener came
            listener.offer(b"piece", produced=produced)
        self.assertEqual(listener.behind(100.0), 2.0)
        asyncio.run(listener.next())
        self.assertEqual(listener.behind(100.0), 1.0)
        listener.last_sent = 100.0
        listener.took(5, 100.25)
        listener.took(5, 100.3)
        self.assertAlmostEqual(listener.send_gap, 0.25, msg="the longest wait between two sends")
        self.assertEqual(listener.sent, 10)
        listener.abandon()
        self.assertEqual(listener.behind(100.0), 0.0)


class WhatTheBridgeSays(unittest.IsolatedAsyncioTestCase):
    """The bridge with a room whose stream a stand-in for the Raumfeld host fetches, over real connections."""

    FRAME = streaming.FLAC_FRAME_SYNC + bytes(4000)

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.house = House(directory.name)
        self.bridge, self.sink = self.house.bridge, self.house.sink
        self.sink.stream_header = b"fLaC header"
        self.server = await asyncio.start_server(self.bridge.handle_http, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.server.close()

    def play(self, start: Start | None = None) -> Zone:
        """A zone playing the room's stream; past its start unless one is given."""
        key = frozenset({self.sink.id})
        renderer = Renderer("http://192.168.0.65:50690/zone-1.xml", fetch=lambda url: DESCRIPTION)
        zone = Zone(key, self.sink.id, renderer, "http://192.168.0.17:8090/stream/wohnzimmer.flac", start)
        zone.states.append((zone.started, "PLAYING"))
        self.bridge.zones[key] = zone
        return zone

    async def stream(self, seconds: float = 0.1) -> None:
        """The encoder producing for a while."""
        for _ in range(round(seconds / 0.01)):
            self.bridge.broadcast(self.sink, self.FRAME)
            await asyncio.sleep(0.01)

    async def fetch(self, method: str = "GET") -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(f"{method} /stream/wohnzimmer.flac HTTP/1.1\r\nHost: pi\r\n\r\n".encode())
        await reader.readuntil(b"\r\n\r\n")
        return reader, writer

    async def hang_up(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Closes the connection as a program does that has read what came: the bridge is told, and
        learns that nothing more is taken when it sends on."""
        while True:
            try:
                await asyncio.wait_for(reader.read(65536), timeout=0.05)
            except asyncio.TimeoutError:
                break
        writer.close()
        await asyncio.sleep(0.05)
        await self.stream(0.3)
        self.assertEqual(self.sink.listeners, set())

    async def test_a_connection_that_ends_during_play_is_told_in_full(self) -> None:
        connection = await self.fetch()
        self.play()
        await self.stream()
        with self.assertLogs("raumfeld-airplay", "WARNING") as logged:
            await self.hang_up(*connection)
        (line,) = logged.output
        self.assertRegex(line, r"^WARNING:raumfeld-airplay:wohnzimmer: the stream's connection from 127\.0\.0\.1 was "
                               r"closed by the host \(E\w+\) after 0 s and \d+ bytes; ")
        self.assertTrue(line.endswith("Looks like: the host ended a connection that was keeping up"), line)
        self.assertNotIn("\n", line)
        self.assertEqual(self.bridge.zones[frozenset({"wohnzimmer"})].health.endings, 1)

    async def test_a_new_connection_during_play_is_told_with_what_went_before(self) -> None:
        first = await self.fetch()
        zone = self.play()
        await self.stream()
        with self.assertLogs("raumfeld-airplay", "WARNING") as logged:
            await self.hang_up(*first)
            again = await self.fetch()
            await self.stream()
        self.assertEqual(len(logged.output), 2, logged.output)
        self.assertRegex(logged.output[1], r"wohnzimmer: the host \(127\.0\.0\.1\) fetched the stream anew during play, "
                                           r"0\.\d s after its previous connection was closed by the host; "
                                           r"the renderer was polled as PLAYING throughout$")
        self.assertEqual((zone.health.connections, zone.health.endings), (1, 1))
        again[1].close()

    async def test_at_a_start_and_at_a_stop_nothing_is_cried(self) -> None:
        start = Start(began=0.0, grouped=0.0, prepared=0.0, asked=0.0, answered=0.0)
        zone = self.play(start)
        with self.assertNoLogs("raumfeld-airplay", "INFO"):
            probe = await self.fetch("HEAD")            # the host looks first, connects, and connects again
            probe[1].close()
            first = await self.fetch()
            await self.stream()
            await self.hang_up(*first)
            stays = await self.fetch()
            await self.stream()
            # The bridge stops the zone: it is off the list before the speakers are told.
            del self.bridge.zones[zone.key]
            await self.hang_up(*stays)
        self.assertEqual([(fetch.head, fetch.how) for fetch in self.sink.fetches],
                         [(True, "answered"), (False, diagnostics.HOST_CLOSED), (False, diagnostics.HOST_CLOSED)])

    async def test_a_listener_that_stops_reading_is_dropped_and_told(self) -> None:
        reader, writer = await self.fetch()
        self.play()
        await self.stream()
        (listener,) = self.sink.listeners
        listener._limit = 2 * len(self.FRAME)           # as if six seconds had piled up
        with self.assertLogs("raumfeld-airplay", "WARNING") as logged:
            for _ in range(4):                          # without a pause: nothing of it gets sent
                self.bridge.broadcast(self.sink, self.FRAME)
        (line,) = logged.output
        self.assertRegex(line, r"the stream's connection from 127\.0\.0\.1 was dropped by the bridge after 0 s and \d+ "
                               r"bytes; 0\.0 s of the stream \(12006 bytes\) were waiting for it")
        self.assertEqual(self.sink.listeners, set())
        self.assertTrue(self.bridge.zones[frozenset({"wohnzimmer"})].restart, "as before: the speakers are started anew")
        with self.assertNoLogs("raumfeld-airplay", "WARNING"):   # its end is told once
            await asyncio.sleep(0.05)
        writer.close()

    async def test_paused_speakers_are_not_started_anew(self) -> None:
        # On 2026-12-30 a sender didn't heed the speakers' pause key. They stopped reading, and 7 s later were started.
        _, writer = await self.fetch()
        zone = self.play()
        await self.stream()
        zone.speaker_state = "PAUSED_PLAYBACK"
        (listener,) = self.sink.listeners
        listener._limit = 2 * len(self.FRAME)
        with self.assertLogs("raumfeld-airplay", "WARNING"):
            for _ in range(4):
                self.bridge.broadcast(self.sink, self.FRAME)
        self.assertEqual(self.sink.listeners, set())
        self.assertFalse(zone.restart)
        writer.close()

    async def test_the_start_is_told_once_and_then_the_health(self) -> None:
        now = self.sink.last_output = 5000.0
        start = Start(began=now - 30, grouped=now - 29, prepared=now - 28.5, asked=now - 28.5, answered=now - 8,
                      wanted=now - 30.2, playing=now - 6)
        zone = self.play(start)
        self.sink.fetches.append(Fetch("192.168.0.65", now - 28))
        with self.assertLogs("raumfeld-airplay", "INFO") as logged:
            self.bridge.watch(now)
            self.bridge.watch(now + 1)
        (line,) = logged.output
        self.assertTrue(line.startswith("INFO:raumfeld-airplay:wohnzimmer: start: set out 0.2 s after the sender began; "), line)
        self.assertTrue(zone.settled)
        with self.assertNoLogs("raumfeld-airplay", "INFO"):
            self.bridge.watch(now + 59)
        with self.assertLogs("raumfeld-airplay", "INFO") as logged:
            self.bridge.watch(now + 61)                 # nobody listens, which is off
        self.assertRegex(logged.output[0], r"wohnzimmer: stream health, last 61 s: 0 listeners, .* Off: listeners$")
        self.assertEqual(zone.health.since, now + 61, "and counted anew from there")


if __name__ == "__main__":
    unittest.main()
