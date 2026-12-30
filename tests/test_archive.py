# SPDX-License-Identifier: GPL-3.0-or-later
"""Cutting the audio into tracks, as scenarios on a simulated clock."""

import contextlib
import io
import json
import unittest

from raumfeld_airplay import archive, catalogue
from raumfeld_airplay.__main__ import parse
from raumfeld_airplay.archive import Recorder, Track
from raumfeld_airplay.streaming import PCM_BYTES_PER_SECOND

T = 1_800_000_000.0   # an arbitrary "now", Unix time
CHUNK = 0.25          # seconds of audio per read from the FIFO


class FakeWriter:
    def __init__(self, stem: str) -> None:
        self.stem, self.data, self.finished = stem, bytearray(), False
        self.kept: Track | None = None
        self.encoding = ""

    def write(self, pcm: bytes) -> None:
        assert not self.finished
        self.data += pcm

    def finish(self, track: Track | None, encoding: str = archive.ALAC) -> None:
        self.finished, self.kept = True, track
        self.encoding = encoding if track else ""

    @property
    def seconds(self) -> float:
        return len(self.data) / PCM_BYTES_PER_SECOND


def track(title: str, start: float, duration: float, number: int = 1, elapsed: float = 0.0,
          playing: bool = True) -> Track:
    return Track(key=title, title=title, artist="Ezra Collective", album="Dance, No One's Watching",
                 number=number, duration=duration, elapsed=elapsed, stamp=start + elapsed, playing=playing)


class Scenario:
    """A recorder, the writers it opened, and a clock that audio arrives by."""

    def __init__(self, existing: tuple[str, ...] = ()) -> None:
        self.writers: list[FakeWriter] = []
        self.recorder = Recorder("/archive", self.open, exists=lambda path: path in existing, lead=0.0)
        self.now = T

    def open(self, stem: str) -> FakeWriter:
        writer = FakeWriter(stem)
        self.writers.append(writer)
        return writer

    def play(self, seconds: float) -> None:
        """Audio for `seconds`, arriving as it plays."""
        for _ in range(round(seconds / CHUNK)):
            self.now += CHUNK
            self.recorder.audio(bytes(int(PCM_BYTES_PER_SECOND * CHUNK)), self.now)

    def kept(self) -> dict[str, float]:
        return {w.kept.title: round(w.seconds, 1) for w in self.writers if w.kept is not None}

    def stored(self) -> dict[str, str]:
        """What each kept track is stored as."""
        return {w.kept.title: w.encoding for w in self.writers if w.kept is not None}


class CuttingTracks(unittest.TestCase):
    def test_tracks_heard_whole_are_kept_and_cut_where_the_next_starts(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 30))
        s.play(30)
        s.recorder.record(track("Ting", T + 30, 40, number=2))   # arrives a little after its start, as measured
        s.play(40.5)
        self.assertEqual(s.kept(), {"Intro": 30.0, "Ting": 40.0})
        self.assertEqual(s.writers[1].stem, "/archive/Ezra Collective/Dance, No One's Watching/02 Ting")

    def test_record_arriving_late_loses_no_audio(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 10))
        s.play(10.75)                                    # 0.75 s of the next track before its record
        s.recorder.record(track("Ting", T + 10, 10, number=2))
        s.play(9.75)
        self.assertEqual(s.kept(), {"Intro": 10.0, "Ting": 10.0})

    def test_joining_in_the_middle_skips_that_track(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T - 20, 30))    # began 20 s before this speaker's audio
        s.play(10)
        s.recorder.record(track("Ting", T + 10, 10, number=2))
        s.play(10.25)
        self.assertEqual(s.kept(), {"Ting": 10.0})
        self.assertEqual(len(s.writers), 1)

    def test_tracks_in_the_archive_are_skipped(self) -> None:
        s = Scenario(existing=("/archive/Ezra Collective/Dance, No One's Watching/01 Intro.m4a",))
        s.recorder.record(track("Intro", T, 10))
        s.play(10.25)
        self.assertEqual(s.writers, [])

    def test_two_speakers_playing_the_same_track_record_it_once(self) -> None:
        a, b = Scenario(), Scenario()
        b.recorder.busy = a.recorder.busy
        a.recorder.record(track("Intro", T, 10))
        b.recorder.record(track("Intro", T, 10))
        a.play(1)
        b.play(1)
        self.assertEqual((len(a.writers), len(b.writers)), (1, 0))

    def test_skipped_track_is_dropped(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 60))
        s.play(20)
        s.recorder.record(track("Ting", T + 20, 10, number=2))   # next pressed after 20 s
        s.play(10.25)
        self.assertEqual(s.kept(), {"Ting": 10.0})
        self.assertTrue(s.writers[0].finished)
        self.assertIsNone(s.writers[0].kept)

    def test_pause_in_a_track_keeps_it(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 30))
        s.play(10)
        s.recorder.record(track("Intro", T, 30, elapsed=10, playing=False))
        s.now += 120                                               # paused for two minutes
        s.recorder.record(Track(**{**track("Intro", T, 30).__dict__, "elapsed": 10.0, "stamp": s.now}))
        s.play(20.25)
        self.assertEqual(s.kept(), {"Intro": 30.0})

    def test_pause_with_the_new_record_after_the_audio_keeps_the_track(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 30))
        s.play(25)
        s.now += 50                                                # paused past where the track would have ended
        s.play(0.5)
        s.recorder.record(Track(**{**track("Intro", T, 30).__dict__, "elapsed": 25.0, "stamp": s.now - 0.5}))
        s.play(5)
        self.assertEqual(s.kept(), {"Intro": 30.0})

    def test_seek_drops_the_track_and_going_back_to_its_start_tries_again(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 30))
        s.play(10)
        s.recorder.record(Track(**{**track("Intro", T, 30).__dict__, "elapsed": 25.0, "stamp": s.now}))   # forward
        self.assertIsNone(s.writers[0].kept)
        self.assertTrue(s.writers[0].finished)
        s.recorder.record(Track(**{**track("Intro", T, 30).__dict__, "elapsed": 0.0, "stamp": s.now}))    # back to 0
        s.play(30.25)
        self.assertEqual(s.kept(), {"Intro": 30.0})

    def test_end_of_track_report_changes_nothing(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 10))
        s.play(10)
        s.recorder.record(track("Intro", T, 10, elapsed=10, playing=False))
        s.recorder.record(track("Ting", T + 10, 10, number=2))
        s.play(10.25)
        self.assertEqual(s.kept(), {"Intro": 10.0, "Ting": 10.0})

    def test_last_track_is_finished_once_audio_stops(self) -> None:
        s = Scenario()
        s.recorder.record(track("Outro", T, 10))
        s.play(10)
        s.recorder.idle()
        self.assertEqual(s.kept(), {"Outro": 10.0})

    def test_sender_leaving_mid_track_drops_it(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 30))
        s.play(10)
        s.recorder.stop()
        self.assertEqual(s.kept(), {})
        self.assertTrue(s.writers[0].finished)


ALAC_44, ALAC_48, AAC_48 = "ALAC/44100/S16_LE/2", "ALAC/48000/S24_LE/2", "AAC/48000/F24/2"
SECOND = PCM_BYTES_PER_SECOND


class WhatATrackIsStoredAs(unittest.TestCase):
    """The file follows what the sender sent, in shairport-sync's descriptions of it."""

    def test_lossless_in_lossless_out_and_lossy_as_aac(self) -> None:
        self.assertEqual(archive.choose_format({ALAC_44: 200 * SECOND}),
                         ("alac", "the sender's stream was ALAC/44100/S16_LE/2"))
        self.assertEqual(archive.choose_format({AAC_48: 200 * SECOND}), ("aac", "the sender's stream was AAC/48000/F24/2"))
        self.assertEqual(archive.choose_format({"AAC/48000/F24/5.1": 200 * SECOND})[0], "aac")

    def test_a_track_that_was_lossy_for_a_part_is_lossy(self) -> None:
        self.assertEqual(archive.choose_format({ALAC_48: 150 * SECOND, AAC_48: 50 * SECOND}),
                         ("aac", "the sender's stream was AAC/48000/F24/2, besides ALAC/48000/S24_LE/2"))
        self.assertEqual(archive.choose_format({AAC_48: 3 * SECOND, ALAC_44: 197 * SECOND})[0], "aac")
        self.assertEqual(archive.choose_format({"AAC/44100/F24/2": 2 * SECOND, AAC_48: 1 * SECOND, ALAC_44: 197 * SECOND}),
                         ("aac", "the sender's stream was AAC/44100/F24/2 and AAC/48000/F24/2, besides ALAC/44100/S16_LE/2"))

    def test_word_of_a_switch_that_comes_a_moment_early_does_not_make_a_lossless_track_lossy(self) -> None:
        # shairport-sync says "AAC" when it begins to decode it, while the last of the lossless track still arrives.
        self.assertEqual(archive.choose_format({ALAC_44: 199 * SECOND, AAC_48: 1 * SECOND}),
                         ("alac", "the sender's stream was ALAC/44100/S16_LE/2"))
        self.assertEqual(archive.choose_format({ALAC_44: 198 * SECOND, AAC_48: 2 * SECOND})[0], "alac")
        self.assertEqual(archive.choose_format({ALAC_44: 198 * SECOND, AAC_48: 2 * SECOND + 4})[0], "aac")

    def test_what_is_not_known_to_be_lossy_is_kept_lossless(self) -> None:
        self.assertEqual(archive.choose_format({"": 200 * SECOND}), ("alac", "the sender didn't say what its stream was"))
        self.assertEqual(archive.choose_format({}), ("alac", "the sender didn't say what its stream was"))
        self.assertEqual(archive.choose_format({"": 5 * SECOND, ALAC_44: 195 * SECOND}),
                         ("alac", "the sender's stream was ALAC/44100/S16_LE/2"))
        self.assertEqual(archive.choose_format({"": 5 * SECOND, AAC_48: 195 * SECOND})[0], "aac")
        self.assertEqual(archive.choose_format({"OPUS/48000/F24/2": 200 * SECOND}),
                         ("alac", "the sender's stream was OPUS/48000/F24/2"))
        self.assertEqual((archive.lossy("aac/44100/F24/2"), archive.lossy(ALAC_48), archive.lossy("PCM/44100/S16_LE/2"),
                          archive.lossy("")), (True, False, None, None))

    def test_a_format_that_is_set_is_used_whatever_was_sent(self) -> None:
        self.assertEqual(archive.choose_format({AAC_48: 200 * SECOND}, "alac"), ("alac", "as set with --archive-format"))
        self.assertEqual(archive.choose_format({ALAC_44: 200 * SECOND}, "aac"), ("aac", "as set with --archive-format"))
        self.assertEqual(archive.choose_format({}, "aac")[0], "aac")

    def test_each_track_goes_by_what_was_sent_while_it_played(self) -> None:
        s = Scenario()
        s.recorder.source = ALAC_44
        s.recorder.record(track("Intro", T, 30))
        s.play(30)
        s.recorder.record(track("Ting", T + 30, 40, number=2))
        s.play(15)
        s.recorder.source = AAC_48                  # the sender switches in the middle of the second track
        s.play(25)
        s.recorder.record(track("Outro", T + 70, 20, number=3))
        with self.assertLogs("raumfeld-airplay", "INFO") as logged:
            s.play(20.5)
        self.assertEqual(s.stored(), {"Intro": "alac", "Ting": "aac", "Outro": "aac"})
        self.assertEqual(logged.output, [
            "INFO:raumfeld-airplay:archiving Ezra Collective - Dance, No One's Watching - Outro as AAC: "
            "the sender's stream was AAC/48000/F24/2"])

    def test_a_switch_right_at_a_track_s_end_leaves_that_track_as_it_was(self) -> None:
        s = Scenario()
        s.recorder.source = ALAC_44
        s.recorder.record(track("Intro", T, 30))
        s.play(29)
        s.recorder.source = AAC_48                  # said a second before the next track's audio
        s.play(1)
        s.recorder.record(track("Ting", T + 30, 20, number=2))
        s.play(20.5)
        self.assertEqual(s.stored(), {"Intro": "alac", "Ting": "aac"})

    def test_a_sender_that_never_says_is_recorded_lossless_and_shown_so(self) -> None:
        s = Scenario()
        s.recorder.record(track("Intro", T, 30))
        s.play(10)
        (take,) = s.recorder.takes
        self.assertEqual((take.source, archive.choose_format(take.heard)[0]), ("", "alac"))
        s.recorder.source = AAC_48                  # shairport-sync is asked, and says
        s.play(10)
        self.assertEqual((take.source, archive.choose_format(take.heard)[0]), ("AAC/48000/F24/2", "aac"))

    def test_what_the_sender_says_of_the_song_counts_more_than_how_it_was_sent(self) -> None:
        self.assertEqual(archive.choose_format({ALAC_44: 200 * SECOND}, codec="AAC"), ("aac", "the sender says it was AAC"))
        self.assertEqual(archive.choose_format({ALAC_44: 200 * SECOND}, codec="ALAC")[0], "alac")
        self.assertEqual(archive.choose_format({AAC_48: 200 * SECOND}, codec="ALAC")[0], "aac")
        self.assertEqual(archive.choose_format({ALAC_44: 200 * SECOND}, "alac", "AAC")[0], "alac")

    def test_the_option_takes_the_three_choices(self) -> None:
        self.assertEqual(parse(["--archive", "/a"])[0].archive_format, "auto")
        self.assertEqual(parse(["--archive", "/a", "--archive-format", "aac"])[0].archive_format, "aac")
        self.assertEqual(parse(["--archive-format", "alac"])[0].archive_format, "alac")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            parse(["--archive-format", "flac"])

    def test_the_recorder_s_setting_decides_if_there_is_one(self) -> None:
        s = Scenario()
        s.recorder.preference, s.recorder.source = "alac", AAC_48
        s.recorder.record(track("Intro", T, 10))
        s.play(10)
        s.recorder.idle()
        self.assertEqual(s.stored(), {"Intro": "alac"})


class AudioAheadOfItsTime(unittest.TestCase):
    def test_audio_arriving_early_is_cut_where_it_plays(self) -> None:
        # shairport-sync's pipe delivers audio before the sender plays it: here 0.9 s, as on the Pi.
        s = Scenario()
        s.recorder.lead = 0.9
        s.now -= 0.9
        s.recorder.record(track("Intro", T, 10))
        s.play(10)                                      # arrives from T - 0.9, plays from T
        s.recorder.record(track("Ting", T + 10, 10, number=2))
        s.play(10.25)
        self.assertEqual(s.kept(), {"Intro": 10.0, "Ting": 10.0})


    def test_a_session_s_first_audio_may_come_early(self) -> None:
        s = Scenario()
        s.recorder.audio(bytes(int(PCM_BYTES_PER_SECOND * CHUNK)), s.now - 0.25)   # a quarter of a second early
        s.play(8)
        assert s.recorder.clock is not None
        self.assertAlmostEqual(s.recorder.clock, s.now, places=2)

    def test_audio_that_is_late_now_and_then_leaves_the_clock_alone(self) -> None:
        s = Scenario()
        for i in range(40):
            s.now += CHUNK
            s.recorder.audio(bytes(int(PCM_BYTES_PER_SECOND * CHUNK)), s.now + (0.2 if i % 3 else 0.0))
        assert s.recorder.clock is not None
        self.assertAlmostEqual(s.recorder.clock, s.now, places=2)


class Records(unittest.TestCase):
    # As busctl printed it on the Pi on 2026-11-22, shortened.
    RECORD = json.dumps({"type": "a{sv}", "data": {
        "kMRMediaRemoteNowPlayingInfoTitle": {"type": "s", "data": "Activate (Live)"},
        "kMRMediaRemoteNowPlayingInfoArtist": {"type": "s", "data": "Julian Lage"},
        "kMRMediaRemoteNowPlayingInfoAlbum": {"type": "s", "data": "Live in Los Angeles"},
        "kMRMediaRemoteNowPlayingInfoGenre": {"type": "s", "data": "Jazz"},
        "kMRMediaRemoteNowPlayingInfoTrackNumber": {"type": "t", "data": 5},
        "kMRMediaRemoteNowPlayingInfoDuration": {"type": "d", "data": 255.81725},
        "kMRMediaRemoteNowPlayingInfoElapsedTime": {"type": "d", "data": 0.044655977},
        "kMRMediaRemoteNowPlayingInfoTimestamp": {"type": "s", "data": "2026-11-22T08:35:46.132182Z"},
        "kMRMediaRemoteNowPlayingInfoPlaybackRate": {"type": "d", "data": 1.0},
        "kMRMediaRemoteNowPlayingInfoUniqueIdentifier": {"type": "t", "data": 1850038115},
        "kShairportSyncNowPlayingInfoArtworkFilePath": {
            "type": "s", "data": "file:///tmp/shairport-sync/.cache/coverart/cover-5bb8.jpg"}}})

    def test_record_is_read(self) -> None:
        t = archive.parse_now_playing(self.RECORD)
        assert t is not None
        self.assertEqual((t.title, t.artist, t.album, t.number, t.key), ("Activate (Live)", "Julian Lage",
                                                                         "Live in Los Angeles", 5, "1850038115"))
        self.assertAlmostEqual(t.start, 1795336546.087526, places=3)
        self.assertEqual(t.cover, "/tmp/shairport-sync/.cache/coverart/cover-5bb8.jpg")
        self.assertTrue(t.playing)

    def test_the_disc_is_read_and_tagged(self) -> None:
        def tagged(**values: object) -> list[str]:
            data = json.loads(self.RECORD)
            for name, value in values.items():
                data["data"]["kMRMediaRemoteNowPlayingInfo" + name] = {"type": "t", "data": value}
            t = archive.parse_now_playing(json.dumps(data))
            assert t is not None
            return [part for part in archive.tagging_command("in", t, None, "out") if part.startswith("disc=")]
        self.assertEqual(tagged(DiscNumber=2, TotalDiscCount=5), ["disc=2/5"])
        self.assertEqual(tagged(DiscNumber=2), ["disc=2"])
        self.assertEqual(tagged(DiscNumber=0), [])
        self.assertEqual(tagged(), [])

    def test_record_without_timing_is_useless(self) -> None:
        data = json.loads(self.RECORD)
        del data["data"]["kMRMediaRemoteNowPlayingInfoTimestamp"]
        self.assertIsNone(archive.parse_now_playing(json.dumps(data)))
        self.assertIsNone(archive.parse_now_playing("Failed to get property"))


class ClassicAirPlay(unittest.TestCase):
    """The first AirPlay: the song's details, then its first, current and last frame."""
    FRAME = 4_294_900_000     # what plays at T; the count starts over soon after

    def reports(self, start: float, seconds: float, **details: str) -> archive.SongReports:
        reports = archive.SongReports()
        self.tell(reports, start, seconds, **details)
        reports.report("phbt", f"{self.FRAME}/5000000000", T - 5)
        return reports

    def tell(self, reports: archive.SongReports, start: float, seconds: float, **details: str) -> None:
        first = self.FRAME + round((start - T) * 44100)
        reports.report("mdst", "", T - 5)
        for code, value in {"minm": "Ting", "asar": "Ezra Collective", "asal": "Live", **details}.items():
            reports.report(code, value, T - 5)
        reports.report("mden", "", T - 5)
        reports.report("prgr", "/".join(str(frame % 2**32) for frame in (first, first, first + round(seconds * 44100))), T - 5)

    def test_a_song_is_placed_in_time_across_the_count_starting_over(self) -> None:
        for start in (T - 100, T + 1.5, T + 100):
            t = self.reports(start, 180, astn="4", asdn="2", asdc="5", aeSI="1452536887", asfm="aac", caps="4").track(T + 3)
            assert t is not None
            self.assertAlmostEqual(t.start, start - 0.1, places=3)   # as the audio is taken to play so much sooner
            self.assertAlmostEqual(t.duration, 180, places=3)
            self.assertEqual((t.title, t.artist, t.album, t.number, t.disc, t.discs, t.song, t.codec, t.playing),
                             ("Ting", "Ezra Collective", "Live", 4, 2, 5, 1452536887, "AAC", True))

    def test_it_is_told_once_and_only_when_complete(self) -> None:
        reports = self.reports(T, 180)
        self.assertIsNotNone(reports.track(T))
        self.assertIsNone(reports.track(T))
        reports.report("mdst", "", 0)
        reports.report("minm", "Outro", 0)
        reports.report("mden", "", 0)
        self.assertIsNone(reports.track(T), "the progress is still the last song's")
        reports.report("prgr", "0/0/0", 0)
        self.assertIsNone(reports.track(T), "a station's song has no length")
        reports.clear()
        self.tell(reports, T, 180)
        self.assertIsNone(reports.track(T), "nor is it known yet which frame plays when")

    def test_two_songs_are_cut_where_the_second_begins(self) -> None:
        s = Scenario()
        reports = self.reports(T, 30, minm="Intro", astn="1")
        for title, seconds in (("Intro", 30), ("Outro", 20)):
            if title == "Outro":
                self.tell(reports, T + 30, 20, minm=title, astn="2")
            t = reports.track(s.now)
            assert t is not None
            s.recorder.record(t)
            s.play(seconds)
        s.play(1)
        self.assertEqual({w.kept.title: round(w.seconds) for w in s.writers if w.kept}, {"Intro": 30, "Outro": 20})

    def test_a_paused_song_is_not_kept_unless_it_was_over(self) -> None:
        for heard, kept in ((10, 0), (29, 1)):
            s = Scenario()
            reports = self.reports(T, 30)
            t = reports.track(T)
            assert t is not None
            s.recorder.record(t)
            s.play(heard)
            self.tell(reports, T, 30, caps="3")
            t = reports.track(s.now)
            assert t is not None
            self.assertFalse(t.playing)
            s.recorder.paused(s.now)
            s.play(40)       # the stream goes on, in silence
            self.assertEqual(sum(w.kept is not None for w in s.writers), kept, heard)


    def test_a_paused_song_that_goes_on_is_not_filled_up_with_the_silence(self) -> None:
        for pause in (3, 25, 60):     # shorter than the rest of the song, and longer
            s = Scenario()
            reports = self.reports(T, 30)
            t = reports.track(T)
            assert t is not None
            s.recorder.record(t)
            s.play(8)
            s.recorder.paused(s.now)
            s.play(pause)
            self.tell(reports, T + pause, 30)
            self.tell_on(s, reports)
            s.play(22)
            self.tell(reports, T + pause + 30, 20, minm="Outro")
            self.tell_on(s, reports)
            s.play(21)
            self.assertEqual([(w.kept.title, round(w.seconds)) for w in s.writers if w.kept], [("Outro", 20)], pause)

    def tell_on(self, s: Scenario, reports: archive.SongReports) -> None:
        t = reports.track(s.now)
        assert t is not None
        s.recorder.record(t)


class TheCatalogue(unittest.TestCase):
    # As the store answered on 2026-12-30, shortened.
    ANSWER = {"resultCount": 1, "results": [{
        "wrapperType": "track", "kind": "song", "discCount": 2, "discNumber": 2, "trackNumber": 4,
        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/Music114/v4/00028946854921.rgb.jpg/100x100bb.jpg"}]}

    def test_the_disc_and_a_large_cover(self) -> None:
        self.assertEqual(catalogue.parse(json.dumps(self.ANSWER)), catalogue.Entry(
            2, 2, "https://is1-ssl.mzstatic.com/image/thumb/Music114/v4/00028946854921.rgb.jpg/1200x1200bb.jpg"))

    def test_an_only_disc_has_no_number_and_an_unknown_song_no_entry(self) -> None:
        song = {**self.ANSWER["results"][0], "discCount": 1, "discNumber": 1}     # type: ignore[index]
        entry = catalogue.parse(json.dumps({"results": [song]}))
        assert entry is not None
        self.assertEqual((entry.disc, entry.discs), (None, None))
        for answer in ('{"resultCount":0,"results":[]}', "", "<html>", "[]", '{"results":[1]}'):
            self.assertIsNone(catalogue.parse(answer), answer)


class Files(unittest.TestCase):
    def test_new_folders_take_the_share_s_group_and_stay_group_writable(self) -> None:
        import os, stat, tempfile
        with tempfile.TemporaryDirectory() as base:
            os.chmod(base, 0o2775)
            archive.make_directories(os.path.join(base, "Artist", "Album"))
            mode = os.stat(os.path.join(base, "Artist", "Album")).st_mode
            self.assertTrue(mode & stat.S_IWGRP)
            if os.uname().sysname == "Linux":   # BSD folders always take their parent's group
                self.assertTrue(mode & stat.S_ISGID)

    def test_a_new_recording_keeps_its_folder_from_a_dropped_one_s_cleanup(self) -> None:
        # A take of the album was dropped just as the next one started: its cleanup removes the
        # album's folder if empty, which must not pull the folder from under the new recording.
        import os, tempfile
        with tempfile.TemporaryDirectory() as base:
            album = os.path.join(base, "Ezra Collective", "Here Because of Hope")
            recording = os.path.join(album, ".01 Part 1.flac.part")
            archive.claim_file(recording)
            self.assertTrue(os.path.isfile(recording))
            with self.assertRaises(OSError):
                os.rmdir(album)

    def test_cut_off_recordings_are_cleaned_up(self) -> None:
        import os, tempfile
        with tempfile.TemporaryDirectory() as base:
            album = os.path.join(base, "Asaf Avidan", "Unfurl")
            os.makedirs(album)
            for name in (".02 Unfurling Dream.flac.part", ".03 X.m4a.tagged", ".04 Old.m4a.part", "01 Intro.m4a", "cover.jpg"):
                open(os.path.join(album, name), "w").close()
            self.assertEqual(archive.remove_leftovers(base), 3)
            self.assertEqual(sorted(os.listdir(album)), ["01 Intro.m4a", "cover.jpg"])

    def test_names_are_safe_everywhere(self) -> None:
        self.assertEqual(archive.clean("AC/DC", "x"), "AC-DC")
        self.assertEqual(archive.clean('What? "Live": 1/2', "x"), "What_ _Live__ 1-2")
        self.assertEqual(archive.clean("...", "Unknown"), "Unknown")
        self.assertEqual(archive.clean(".hidden. ", "x"), "hidden")
        self.assertLessEqual(len(archive.clean("ü" * 200, "x").encode()), 150)

    def test_path_is_artist_album_number_title(self) -> None:
        t = Track(key="k", title="Sweet Echo", artist="Ezra Collective", album="Here Because of Hope", number=3)
        self.assertEqual(archive.track_stem("/a", t), "/a/Ezra Collective/Here Because of Hope/03 Sweet Echo")
        self.assertEqual(archive.track_stem("/a", Track(key="k", title="Radio")), "/a/Unknown Artist/Unknown Album/Radio")

    def test_tags_and_cover_go_into_the_file(self) -> None:
        t = Track(key="k", title="Sweet Echo", artist="Ezra Collective", album="Here Because of Hope", number=3)
        command = archive.tagging_command("in.part", t, "cover.jpg", "out.m4a")
        self.assertEqual(command[command.index("-c:a") + 1], "alac")
        self.assertEqual(command[-3:], ["-f", "ipod", "out.m4a"])
        self.assertIn("title=Sweet Echo", command)
        self.assertIn("track=3", command)
        self.assertNotIn("genre=", " ".join(command))
        self.assertEqual(command[command.index("-disposition:v") + 1], "attached_pic")
        self.assertNotIn("-disposition:v", archive.tagging_command("in.part", t, None, "out.m4a"))

    def test_an_aac_file_differs_from_a_lossless_one_only_in_its_codec(self) -> None:
        t = Track(key="k", title="Sweet Echo", artist="Ezra Collective", album="Here Because of Hope", number=3)
        lossless = archive.tagging_command("in.part", t, "cover.jpg", "out.m4a")
        lossy = archive.tagging_command("in.part", t, "cover.jpg", "out.m4a", archive.AAC)
        at = lossless.index("alac")
        self.assertEqual(lossy[:at] + ["alac"] + lossy[at + 3:], lossless, "the same container, tags and cover")
        self.assertEqual(lossy[at:at + 3], ["aac", "-b:a", "256k"])

    def test_either_way_the_track_counts_as_archived_under_every_name_it_did(self) -> None:
        self.assertEqual(archive.EXTENSION, ".m4a")
        for extension in (".flac", ".m4a", ".m4p", ".alac", ".mp3", ".opus", ".ogg", ".aiff", ".aif", ".wav"):
            self.assertTrue(archive.archived("/a/Artist/Album/01 Title", lambda path: path.endswith(extension)), extension)
        self.assertFalse(archive.archived("/a/Artist/Album/01 Title", lambda path: path.endswith(".txt")))


if __name__ == "__main__":
    unittest.main()
