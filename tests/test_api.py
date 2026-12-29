# SPDX-License-Identifier: GPL-3.0-or-later
"""The JSON API: reading requests, the recording switch and what it does to the takes."""

import asyncio
import json
import os
import tempfile
import time
import unittest

from raumfeld_airplay import __version__, api, streaming
from raumfeld_airplay.archive import Recorder, Track
from raumfeld_airplay.bridge import Bridge, LiveSink, Settings, Zone
from raumfeld_airplay.raumfeld import Room
from raumfeld_airplay.store import Identity, Store
from raumfeld_airplay.streaming import PCM_BYTES_PER_SECOND
from raumfeld_airplay.upnp import Renderer

from .test_archive import CHUNK, FakeWriter, T, track
from .test_protocols import DESCRIPTION


class House:
    """A bridge with one room, the living room, without anything running: what the API reads and switches."""

    def __init__(self, state_dir: str, archive: str = "/archive") -> None:
        self.bridge = Bridge(Settings(state_dir=state_dir, run_dir=state_dir, archive=archive))
        self.writers: list[FakeWriter] = []
        self.bridge.open_writer = self.open
        self.sink = LiveSink(Identity("wohnzimmer", 1, 7001), Room("uuid:living", "Wohnzimmer", "ACTIVE", 1),
                             state_dir, streaming.FORMATS["flac"])
        self.bridge.sinks[self.sink.id] = self.sink
        if self.bridge.recording:
            self.sink.recorder = self.bridge.new_recorder()
        self.now = T

    def open(self, stem: str) -> FakeWriter:
        writer = FakeWriter(stem)
        self.writers.append(writer)
        return writer

    @property
    def recorder(self) -> Recorder:
        assert self.sink.recorder
        self.sink.recorder.lead = 0.0   # audio arrives as it plays here
        return self.sink.recorder

    def play(self, seconds: float) -> None:
        for _ in range(round(seconds / CHUNK)):
            self.now += CHUNK
            if self.sink.recorder:      # as the bridge does it
                self.recorder.audio(bytes(int(PCM_BYTES_PER_SECOND * CHUNK)), self.now)

    def get(self, resource: str) -> dict[str, object]:
        answer = self.bridge.api("GET", api.ROOT + resource, b"")
        assert isinstance(answer, dict)
        return answer

    def takes(self) -> list[dict[str, object]]:
        takes = self.get("/recording")["takes"]
        assert isinstance(takes, list)
        return takes

    def switch(self, enabled: bool) -> dict[str, object]:
        answer = self.bridge.api("PUT", api.ROOT + "/recording", json.dumps({"enabled": enabled}).encode())
        assert isinstance(answer, dict)
        return answer

    def kept(self) -> list[str]:
        return [writer.kept.title for writer in self.writers if writer.kept is not None]


class Requests(unittest.TestCase):
    def refused(self, head: bytes) -> int:
        with self.assertRaises(api.Refusal) as caught:
            api.body_length(head)
        return caught.exception.status

    def test_request_line(self) -> None:
        asked = api.parse_request(b"GET /event?sink=wohnzimmer&name=active-begins HTTP/1.1\r\nHost: pi\r\n\r\n")
        self.assertEqual((asked.method, asked.path), ("GET", "/event"))
        self.assertEqual(asked.query, {"sink": "wohnzimmer", "name": "active-begins"})
        self.assertEqual(api.parse_request(b"\r\n\r\n"), api.Request("", "", {}), "garbage is no request, not a crash")

    def test_body_length(self) -> None:
        self.assertEqual(api.body_length(b"GET /api/v1/status HTTP/1.1\r\nHost: pi\r\n\r\n"), 0)
        self.assertEqual(api.body_length(b"PUT /x HTTP/1.1\r\ncontent-LENGTH:  17 \r\n\r\n"), 17, "any case, any spacing")
        self.assertEqual(api.body_length(b"PUT /x HTTP/1.1\r\nContent-Length: 17\r\nContent-Length: 17\r\n\r\n"), 17)

    def test_body_length_that_cannot_be_trusted(self) -> None:
        self.assertEqual(self.refused(b"PUT /x HTTP/1.1\r\nContent-Length: seventeen\r\n\r\n"), 400)
        self.assertEqual(self.refused(b"PUT /x HTTP/1.1\r\nContent-Length: -1\r\n\r\n"), 400)
        self.assertEqual(self.refused(b"PUT /x HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n"), 400)
        self.assertEqual(self.refused(b"PUT /x HTTP/1.1\r\nContent-Length: 65537\r\n\r\n"), 413)
        self.assertEqual(self.refused(b"PUT /x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"), 411)

    def test_only_a_switch_is_a_switch(self) -> None:
        self.assertIs(api.wanted_recording(b'{"enabled": true}'), True)
        self.assertIs(api.wanted_recording(b' {"enabled":false, "more": 1}\n'), False)
        for body in (b"", b"true", b"[true]", b"{}", b'{"enabled": 1}', b'{"enabled": "false"}', b'{"enabled": null}',
                     b'{"enabled": true', b"\xff\xfe"):
            with self.assertRaises(api.Refusal, msg=repr(body)) as caught:
                api.wanted_recording(body)
            self.assertEqual(caught.exception.status, 400)

    def test_response(self) -> None:
        head, _, body = api.response(405, {"error": "Küche"}, allow="GET, PUT").partition(b"\r\n\r\n")
        self.assertEqual(head.split(b"\r\n"), [
            b"HTTP/1.1 405 Method Not Allowed", b"Content-Type: application/json", b"Content-Length: 20",
            b"Allow: GET, PUT", b"Connection: close"])
        self.assertEqual(len(body), 20, "the length counts bytes, not characters")
        self.assertEqual(json.loads(body), {"error": "Küche"})


class TheRecordingSwitch(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_dir = directory.name

    def test_it_is_on_where_there_is_an_archive_and_shows_the_takes(self) -> None:
        house = House(self.state_dir)
        house.recorder.record(track("Intro", T, 30))
        house.play(10)
        house.recorder.record(track("Ting", T + 30, 40, number=2))   # the sender may tell what comes next
        self.assertEqual(house.get("/recording"), {
            "available": True, "enabled": True, "directory": "/archive", "takes": [
                {"sink": "wohnzimmer", "room": "Wohnzimmer", "artist": "Ezra Collective",
                 "album": "Dance, No One's Watching", "title": "Intro", "state": "recording", "position": 10.0,
                 "duration": 30.0, "source": None, "format": "alac"},
                {"sink": "wohnzimmer", "room": "Wohnzimmer", "artist": "Ezra Collective",
                 "album": "Dance, No One's Watching", "title": "Ting", "state": "waiting", "position": 0.0,
                 "duration": 40.0, "source": None, "format": "alac"}]})

    def test_a_take_says_what_was_sent_and_what_it_will_be_stored_as(self) -> None:
        house = House(self.state_dir)
        house.recorder.source = "ALAC/44100/S16_LE/2"
        house.recorder.record(track("Intro", T, 30))
        house.play(10)
        self.assertEqual([(take["source"], take["format"]) for take in house.takes()], [("ALAC/44100/S16_LE/2", "alac")])
        house.recorder.source = "AAC/48000/F24/2"
        house.play(10)
        self.assertEqual([(take["source"], take["format"]) for take in house.takes()],
                         [("ALAC/44100/S16_LE/2, AAC/48000/F24/2", "aac")])

    def test_a_format_that_is_set_shows_from_the_start(self) -> None:
        house = House(self.state_dir)
        house.bridge = Bridge(Settings(state_dir=self.state_dir, archive="/archive", archive_format="aac"))
        house.sink.recorder = house.bridge.new_recorder()
        house.bridge.sinks[house.sink.id] = house.sink
        house.recorder.record(track("Intro", T, 30))
        self.assertEqual([(take["source"], take["format"]) for take in house.takes()], [(None, "aac")])

    def test_a_track_in_the_archive_already_shows_as_skipped_at_where_it_plays(self) -> None:
        with tempfile.TemporaryDirectory() as archive:
            album = os.path.join(archive, "Ezra Collective", "Dance, No One's Watching")
            os.makedirs(album)
            with open(os.path.join(album, "01 Intro.mp3"), "wb"):
                pass
            house = House(self.state_dir, archive)
            house.recorder.record(track("Intro", T, 30))
            house.play(12)
            (take,) = house.takes()
            self.assertEqual((take["state"], take["position"]), ("skipped", 12.0))
            self.assertEqual(house.writers, [])

    def test_switching_off_drops_the_take_in_progress_and_records_no_more(self) -> None:
        house = House(self.state_dir)
        house.recorder.record(track("Intro", T, 30))
        house.play(10)
        answer = house.switch(False)
        self.assertEqual((answer["enabled"], answer["available"], answer["takes"]), (False, True, []))
        self.assertTrue(house.writers[0].finished)
        self.assertIsNone(house.writers[0].kept, "a part of a track is not kept; the writer removes its file")
        self.assertEqual(house.bridge.archiving, set(), "nor is the track still claimed")
        self.assertIsNone(house.sink.recorder)
        house.play(20.25)
        self.assertEqual((len(house.writers), house.kept()), (1, []))

    def test_switching_off_keeps_a_track_that_was_heard_to_its_end(self) -> None:
        house = House(self.state_dir)
        house.recorder.record(track("Outro", T, 30))
        house.play(30)              # all of it, and nothing after it yet that would have finished it
        house.switch(False)
        self.assertEqual(house.kept(), ["Outro"])

    def test_switching_on_begins_with_the_next_track(self) -> None:
        house = House(self.state_dir)
        house.switch(False)
        house.play(10)              # Intro plays unrecorded
        house.switch(True)
        house.recorder.record(track("Intro", T, 30, elapsed=10))
        house.play(5)
        (take,) = house.takes()
        self.assertEqual((take["title"], take["state"]), ("Intro", "missed"))
        house.play(15)
        house.recorder.record(track("Ting", T + 30, 20, number=2))
        house.play(20.25)
        self.assertEqual(house.kept(), ["Ting"])
        self.assertEqual(len(house.writers), 1, "nothing was opened for the track it joined in")

    def test_switching_to_what_it_is_leaves_the_takes_alone(self) -> None:
        house = House(self.state_dir)
        house.recorder.record(track("Intro", T, 30))
        house.play(10)
        house.switch(True)
        house.play(20.25)
        self.assertEqual(house.kept(), ["Intro"])

    def test_the_switch_is_kept_between_runs(self) -> None:
        self.assertTrue(Store(self.state_dir).recording(), "on until switched off")
        House(self.state_dir).switch(False)
        self.assertFalse(Store(self.state_dir).recording())
        again = House(self.state_dir)
        self.assertEqual((again.bridge.recording, again.sink.recorder, again.get("/recording")["enabled"]),
                         (False, None, False))
        again.switch(True)
        self.assertTrue(House(self.state_dir).bridge.recording)

    def test_a_switch_that_cannot_be_kept_still_switches(self) -> None:
        house = House(os.path.join(self.state_dir, "missing"))
        with self.assertLogs("raumfeld_airplay.store", "WARNING"):
            self.assertIs(house.switch(False)["enabled"], False)

    def test_without_an_archive_there_is_nothing_to_switch(self) -> None:
        house = House(self.state_dir, archive="")
        self.assertEqual(house.get("/recording"), {"available": False, "enabled": False, "directory": None, "takes": []})
        for enabled in (True, False):
            with self.assertRaises(api.Refusal) as caught:
                house.switch(enabled)
            self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(api.Refusal) as caught:
            house.bridge.api("PUT", api.ROOT + "/recording", b"on")
        self.assertEqual(caught.exception.status, 400, "what isn't a request is told so first")
        self.assertFalse(os.path.exists(os.path.join(self.state_dir, "recording")))


class Status(unittest.TestCase):
    def test_rooms_and_zones(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            house = House(directory)
            sink, now = house.sink, 1000.0
            self.assertEqual(house.bridge.status_report(now)["rooms"], [{
                "id": "wohnzimmer", "room": "Wohnzimmer", "port": 7001, "session_open": False, "playing": False,
                "sender": None, "volume": None, "track": None, "source_format": None, "stream_type": None,
                "yielded": False, "listeners": 0}])
            sink.session_event("active-begins", now)
            for code, value in (("clip", "192.168.0.56"), ("asar", "Pink Floyd"), ("asal", "Wish You Were Here"),
                                ("minm", "Shine On You Crazy Diamond (Pts. 1-5)"), ("styp", "Buffered"),
                                ("sdsc", "AAC/48000/F24/2")):
                sink.sender_report(code, value, now)
            sink.audio_arrived(now + 1)
            sink.volume = 61
            sink.let_go()
            key = frozenset({sink.id})
            renderer = Renderer("http://192.168.0.65:50690/zone-1.xml", fetch=lambda url: DESCRIPTION)
            house.bridge.zones[key] = Zone(key, sink.id, renderer, "http://192.168.0.65:8090/stream/wohnzimmer.flac")
            self.assertEqual(house.bridge.status_report(now + 1.2), {
                "version": __version__, "api": 1,
                "rooms": [{"id": "wohnzimmer", "room": "Wohnzimmer", "port": 7001, "session_open": True, "playing": True,
                           "sender": "192.168.0.56", "volume": 61, "yielded": True, "listeners": 0,
                           "source_format": "AAC/48000/F24/2", "stream_type": "Buffered",
                           "track": {"artist": "Pink Floyd", "album": "Wish You Were Here",
                                     "title": "Shine On You Crazy Diamond (Pts. 1-5)"}}],
                "zones": [{"rooms": ["wohnzimmer"], "leader": "wohnzimmer"}]})


class WhatTheSenderSends(unittest.IsolatedAsyncioTestCase):
    """How the bridge learns what a sender's stream is, and passes it on to the archive."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.house = House(directory.name)
        self.bridge, self.sink = self.house.bridge, self.house.sink

    def busctl(self, script: str) -> None:
        """Puts a stand-in for busctl first on the path, for as long as the test runs."""
        path = os.path.join(self.directory, "busctl")
        with open(path, "w") as file:
            file.write("#!/bin/sh\n" + script)
        os.chmod(path, 0o755)
        before = os.environ["PATH"]
        os.environ["PATH"] = self.directory + os.pathsep + before
        self.addCleanup(os.environ.__setitem__, "PATH", before)

    def test_audio_is_recorded_under_what_the_feed_last_said(self) -> None:
        self.house.recorder.record(track("Intro", time.time() - 1, 30))   # the bridge stamps audio with the real clock
        reading, writing = os.pipe()
        self.addCleanup(os.close, reading)
        self.addCleanup(os.close, writing)
        with self.assertLogs("raumfeld-airplay", "INFO") as logged:
            for said in ("ALAC/44100/S16_LE/2", "ALAC/44100/S16_LE/2", "AAC/48000/F24/2"):
                self.bridge.sender_report(self.sink, "styp", "Buffered")
                self.bridge.sender_report(self.sink, "sdsc", said)
                os.write(writing, bytes(4096))
                self.bridge.on_audio(reading, self.sink)
        (take,) = self.house.recorder.takes
        self.assertEqual(take.heard, {"ALAC/44100/S16_LE/2": 8192, "AAC/48000/F24/2": 4096})
        self.assertEqual(logged.output, [
            "INFO:raumfeld-airplay:wohnzimmer: the sender's stream is ALAC/44100/S16_LE/2 (Buffered)",
            "INFO:raumfeld-airplay:wohnzimmer: the sender's stream is AAC/48000/F24/2 (Buffered)"], "said when it changes")

    async def test_shairport_sync_is_asked_once_if_the_feed_has_not_said(self) -> None:
        self.busctl('case "$*" in\n'
                    '*RemoteControl*StreamType) echo \'{"type":"s","data":"Buffered"}\';;\n'
                    '*SourceFormat) echo \'{"type":"s","data":"AAC/48000/F24/2"}\';;\n'
                    'esac\n')
        now = 1000.0
        self.sink.session_event("active-begins", now)
        self.sink.audio_arrived(now + 1.5)
        self.bridge.ask_sources(now + 1.5)
        self.assertFalse(self.sink.source_asked, "the feed is given two seconds to say it")
        self.sink.audio_arrived(now + 2.5)
        with self.assertLogs("raumfeld-airplay", "INFO") as logged:
            self.bridge.ask_sources(now + 2.5)
            self.assertTrue(self.sink.source_asked)
            for _ in range(200):
                if self.sink.source_format:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual((self.sink.source_format, self.sink.stream_type), ("AAC/48000/F24/2", "Buffered"))
        self.assertIn("the sender's stream is AAC/48000/F24/2 (Buffered)", logged.output[0])
        # Not again in this session, whatever came of it; but in the next.
        self.sink.source_format = ""
        self.bridge.ask_sources(now + 3.0)
        self.assertEqual(len(asyncio.all_tasks()), 1)
        self.sink.source_asked = False
        self.sink.sender_report("sdsc", "ALAC/44100/S16_LE/2", now + 3.0)
        self.bridge.ask_sources(now + 3.0)
        self.assertFalse(self.sink.source_asked, "the feed has said: nothing to ask")

    async def test_what_the_feed_says_meanwhile_counts(self) -> None:
        self.busctl('sleep 0.2; echo \'{"type":"s","data":"AAC/48000/F24/2"}\'\n')
        asking = asyncio.ensure_future(self.bridge.read_source(self.sink))
        await asyncio.sleep(0.05)
        self.sink.sender_report("sdsc", "ALAC/44100/S16_LE/2", 1000.0)
        await asking
        self.assertEqual(self.sink.source_format, "ALAC/44100/S16_LE/2")

    async def test_a_shairport_sync_that_does_not_answer_leaves_it_unknown(self) -> None:
        self.busctl("echo 'Failed to get property SourceFormat: Unit not found' >&2; exit 1\n")
        with self.assertNoLogs("raumfeld-airplay", "INFO"):
            await self.bridge.read_source(self.sink)
        self.assertEqual((self.sink.source_format, self.sink.stream_type), ("", ""))


class OverHttp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.house = House(directory.name)
        self.server = await asyncio.start_server(self.house.bridge.handle_http, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def ask(self, *pieces: bytes) -> tuple[int, dict[str, str], bytes]:
        """Sends a request, in the pieces given, and returns the answer's status, headers and body."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        for piece in pieces:
            writer.write(piece)
            await writer.drain()
            await asyncio.sleep(0.01)
        answer = await asyncio.wait_for(reader.read(), timeout=5)   # to the end: the bridge closes
        writer.close()
        head, _, body = answer.partition(b"\r\n\r\n")
        status, *lines = head.decode().split("\r\n")
        return int(status.split(" ")[1]), dict(line.split(": ", 1) for line in lines), body

    async def test_switching_with_a_body_that_arrives_in_pieces(self) -> None:
        body = b'{"enabled": false}'
        head = f"PUT /api/v1/recording HTTP/1.1\r\nHost: pi\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        status, headers, answer = await self.ask(head, body[:7], body[7:])
        self.assertEqual(status, 200)
        self.assertEqual((headers["Content-Type"], headers["Connection"]), ("application/json", "close"))
        self.assertEqual(int(headers["Content-Length"]), len(answer))
        self.assertEqual(json.loads(answer), {"available": True, "enabled": False, "directory": "/archive", "takes": []})
        self.assertFalse(self.house.bridge.recording)
        status, _, answer = await self.ask(b"GET /api/v1/recording HTTP/1.1\r\n\r\n")
        self.assertEqual((status, json.loads(answer)["enabled"]), (200, False))

    async def test_refusals_are_json_too(self) -> None:
        status, headers, answer = await self.ask(b"PUT /api/v1/recording HTTP/1.1\r\nContent-Length: 2\r\n\r\non")
        self.assertEqual((status, headers["Content-Type"], list(json.loads(answer))), (400, "application/json", ["error"]))
        status, headers, answer = await self.ask(b"DELETE /api/v1/recording HTTP/1.1\r\n\r\n")
        self.assertEqual((status, headers["Allow"], list(json.loads(answer))), (405, "GET, PUT", ["error"]))
        status, headers, _ = await self.ask(b"POST /api/v1/status HTTP/1.1\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual((status, headers["Allow"]), (405, "GET"))
        status, _, _ = await self.ask(b"PUT /api/v1/recording HTTP/1.1\r\nContent-Length: 99999999\r\n\r\n")
        self.assertEqual(status, 413)
        status, _, answer = await self.ask(b"GET /api/v1/rooms HTTP/1.1\r\n\r\n")
        self.assertEqual((status, list(json.loads(answer))), (404, ["error"]))
        self.assertTrue(self.house.bridge.recording, "none of them switched anything")

    async def test_status_in_both_forms(self) -> None:
        status, headers, answer = await self.ask(b"GET /api/v1/status HTTP/1.1\r\n\r\n")
        self.assertEqual((status, headers["Content-Type"]), (200, "application/json"))
        self.assertEqual((json.loads(answer)["version"], json.loads(answer)["rooms"][0]["room"]), (__version__, "Wohnzimmer"))
        status, headers, answer = await self.ask(b"GET /status HTTP/1.1\r\n\r\n")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/plain; charset=utf-8"))
        self.assertTrue(answer.startswith(b"wohnzimmer: room='Wohnzimmer' port=7001 "))


if __name__ == "__main__":
    unittest.main()
