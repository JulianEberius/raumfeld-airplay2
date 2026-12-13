# SPDX-License-Identifier: GPL-3.0-or-later
"""Starting the speakers in step with other AirPlay 2 speakers (--in-step)."""

import contextlib
import io
import unittest

from raumfeld_airplay import timing
from raumfeld_airplay.__main__ import parse
from raumfeld_airplay.streaming import PCM_BYTES_PER_SECOND, RATE

T = 100.0   # an arbitrary "now"
CHUNK = 1408   # bytes shairport-sync writes at a time: 352 samples, 8 ms


def flowing(pace: timing.Pace, start: float, seconds: float, rate: float = 1.0) -> float:
    """Audio arriving from `start` on for `seconds`, `rate` times as fast as it plays. Returns the end."""
    step = CHUNK / PCM_BYTES_PER_SECOND / rate
    at = start
    while at < start + seconds:
        pace.arrived(CHUNK, at)
        at += step
    return at


class TheAudiosPace(unittest.TestCase):
    def test_audio_that_comes_as_it_plays_flows_evenly(self) -> None:
        pace = timing.Pace()
        end = flowing(pace, T, 2.0)
        self.assertFalse(pace.pouring(end))
        self.assertTrue(pace.steady(end))

    def test_the_lead_pours_in_when_play_starts(self) -> None:
        pace = timing.Pace()
        end = flowing(pace, T, 0.4, rate=6.0)
        self.assertTrue(pace.pouring(end))
        self.assertFalse(pace.steady(end))
        end = flowing(pace, end, 1.5)
        self.assertTrue(pace.steady(end), "flowing as it plays again")

    def test_not_steady_right_after_a_break(self) -> None:
        pace = timing.Pace()
        end = flowing(pace, T, 2.0)
        end = flowing(pace, end + 1.0, 0.3)   # play resumes after a pause, at its pace at once
        self.assertFalse(pace.steady(end), "the sender may be about to deliver its lead")
        self.assertTrue(pace.steady(flowing(pace, end, 0.3)))
        self.assertFalse(pace.steady(end + 2.0), "nothing comes any more")


class WhereToStart(unittest.TestCase):
    def test_at_the_audio_due_when_the_speakers_play(self) -> None:
        # The newest audio is due in 2.5 s; speakers that take 0.5 s to start get the last 2 s.
        self.assertEqual(timing.start_sample(10 * RATE, lead=2.5, startup=0.5), 8 * RATE)

    def test_never_ahead_of_the_newest(self) -> None:
        self.assertEqual(timing.start_sample(10 * RATE, lead=1.0, startup=1.5), 10 * RATE)


class StayingInStep(unittest.TestCase):
    def start(self) -> timing.Start:
        return timing.Start(at=T, position=1_000_000, handed=2.0)

    def test_audio_that_comes_as_it_plays_keeps_the_stream_where_it_was(self) -> None:
        start = self.start()
        fed = start.position + 20 * PCM_BYTES_PER_SECOND
        self.assertAlmostEqual(start.off(fed, T + 20), 0.0)
        self.assertFalse(start.out_of_step(0.0, T + 20))

    def test_a_skip_puts_the_speakers_behind(self) -> None:
        start = self.start()
        fed = start.position + 22 * PCM_BYTES_PER_SECOND   # the new place's lead poured in on top
        off = start.off(fed, T + 20)
        self.assertAlmostEqual(off, 2.0)
        self.assertTrue(start.out_of_step(off, T + 20))

    def test_a_bridged_gap_puts_them_ahead(self) -> None:
        start = self.start()
        self.assertAlmostEqual(start.off(start.position + 19 * PCM_BYTES_PER_SECOND, T + 20), -1.0)
        self.assertTrue(start.out_of_step(-1.0, T + 20))

    def test_small_wobbles_and_the_first_seconds_are_left_alone(self) -> None:
        start = self.start()
        self.assertFalse(start.out_of_step(0.1, T + 20))
        self.assertFalse(start.out_of_step(2.0, T + 2), "too soon after the start")


class Options(unittest.TestCase):
    def test_in_step(self) -> None:
        settings, _ = parse(["--format", "flac", "--in-step", "--lead", "2.5", "--startup", "0.5"])
        self.assertTrue(settings.in_step)
        self.assertEqual((settings.lead, settings.startup), (2.5, 0.5))
        settings, _ = parse([])
        self.assertFalse(settings.in_step, "off unless asked for")

    def test_in_step_needs_flac_and_a_lead_to_hand_over(self) -> None:
        for arguments in (["--format", "mp3", "--in-step", "--lead", "2.5"], ["--format", "flac", "--in-step"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                parse(arguments)
