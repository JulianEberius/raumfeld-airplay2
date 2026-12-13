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


class MeasuringTheStart(unittest.TestCase):
    """Speakers began to play 0.6 s after they were handed the stream; their counter is read about
    every 60 ms, and an answer takes 20 to 60 ms."""

    BEGAN = T + 0.6

    def estimate(self, began: float = BEGAN, readings: int = 120) -> timing.StartEstimate:
        estimate = timing.StartEstimate(T)
        at = T
        for index in range(readings):
            at += 0.06 + 0.04 * (index % 3)
            before, after = at, at + 0.02 + 0.02 * (index % 3)
            middle = (before + after) / 2
            estimate.reading(int(middle - began) if middle > began else 0, before, after)
            at = after
        return estimate

    def test_the_counter_pins_down_when_they_began(self) -> None:
        estimate = self.estimate()
        self.assertTrue(estimate.known())
        self.assertAlmostEqual(estimate.began, self.BEGAN, delta=0.04)
        self.assertLess(estimate.within, 0.04)

    def test_not_known_from_a_few_readings(self) -> None:
        self.assertFalse(self.estimate(readings=10).known())

    def test_what_played_before_and_slow_answers_are_left_out(self) -> None:
        estimate = timing.StartEstimate(T)
        estimate.reading(57, T + 0.1, T + 0.15)    # the count of the stream that played before
        estimate.reading(3, T + 3.5, T + 4.0)      # an answer that took half a second
        estimate.reading(0, T + 0.3, T + 0.33)     # not playing yet
        self.assertEqual(estimate.readings, 0)

    def test_enough_once_there_are_readings_and_time_has_passed(self) -> None:
        estimate = self.estimate()
        self.assertFalse(estimate.enough(T + 3))
        self.assertTrue(estimate.enough(T + 7))
        self.assertTrue(timing.StartEstimate(T).enough(T + 16), "slow speakers: give up after a while")

    def test_how_late(self) -> None:
        # Handed 2 s of audio due 0.5 s later (lead 2.5): began 0.6 s after, so 0.1 s late.
        start = timing.Start(at=T, position=0, handed=2.0)
        self.assertAlmostEqual(timing.lateness(T + 0.6, start, lead=2.5, sound_delay=0.0, off=0.0), 0.1)
        self.assertAlmostEqual(timing.lateness(T + 0.6, start, lead=2.5, sound_delay=-0.1, off=0.0), 0.0)
        self.assertAlmostEqual(timing.lateness(T + 0.4, start, lead=2.5, sound_delay=0.0, off=0.05), -0.05,
                               msg="the stream ran ahead meanwhile: they are behind by that much as well")


class KeepingItThere(unittest.TestCase):
    def settled(self) -> timing.Start:
        start = timing.Start(at=T, position=0, handed=2.0)
        start.settled = 0.02
        return start

    def test_left_alone_while_it_wobbles(self) -> None:
        start = self.settled()
        for second in range(30):
            self.assertEqual(start.keep(0.02 + (0.03 if second % 2 else -0.03), T + 10 + second), 0.0)

    def test_made_up_once_it_has_moved_for_sure(self) -> None:
        start = self.settled()
        moved = [start.keep(0.06, T + 10 + second) for second in range(10)]
        self.assertEqual(moved[:9], [0.0] * 9, "ten looks first")
        self.assertAlmostEqual(moved[9], 0.04)
        self.assertAlmostEqual(start.settled or 0.0, 0.06)
        self.assertEqual(start.keep(0.06, T + 21), 0.0, "where it is now counts as in step")

    def test_once_a_second_and_only_once_measured(self) -> None:
        start = self.settled()
        start.keep(0.5, T + 10)
        start.keep(0.5, T + 10.5)
        self.assertEqual(len(start.moves), 1)
        self.assertEqual(timing.Start(at=T, position=0, handed=2.0).keep(0.5, T + 10), 0.0)

    def test_what_was_made_up_on_purpose_doesnt_count_as_a_move(self) -> None:
        start = timing.Start(at=T, position=0, handed=2.0)
        fed = 10 * PCM_BYTES_PER_SECOND - 4410 * 4   # 0.1 s left out ...
        start.adjusted = 4410 * 4                    # ... on purpose
        self.assertAlmostEqual(start.off(fed, T + 10), 0.0)
        self.assertFalse(start.out_of_step(0.2, T + 10))


class Drifting(unittest.TestCase):
    """The counter stood at zero at T + 0.6 after the start; later findings of that moment move
    when the speakers' clock runs off the sender's."""

    def measured(self) -> timing.Start:
        start = timing.Start(at=T, position=0, handed=2.0)
        start.zero = T + 0.6
        return start

    def test_made_up_once_three_findings_agree(self) -> None:
        start = self.measured()
        self.assertEqual(start.recount(T + 0.65), 0.0)
        self.assertEqual(start.recount(T + 0.66), 0.0)
        self.assertAlmostEqual(start.recount(T + 0.67), 0.06, msg="60 ms behind: their clock is slow")
        for zero in (T + 0.67, T + 0.68, T + 0.66):
            self.assertEqual(start.recount(zero), 0.0, "made up already")

    def test_ahead_as_well(self) -> None:
        start = self.measured()
        self.assertAlmostEqual([start.recount(T + 0.55) for _ in range(3)][-1], -0.05)

    def test_left_alone_within_the_tolerance_and_its_wobble(self) -> None:
        start = self.measured()
        for zero in (T + 0.63, T + 0.57, T + 0.62, T + 0.58, T + 0.70):
            self.assertEqual(start.recount(zero), 0.0)

    def test_a_counter_started_over_is_the_new_base(self) -> None:
        start = self.measured()
        self.assertEqual(start.recount(T + 600.0), 0.0)
        self.assertEqual(start.zero, T + 600.0)
        self.assertEqual(timing.Start(at=T, position=0, handed=2.0).recount(T + 0.9), 0.0, "not measured: nothing to go by")


class LearningTheStartUp(unittest.TestCase):
    def test_the_middle_of_the_last_starts(self) -> None:
        self.assertEqual(timing.startup([], 0.6, lead=2.5), 0.6, "nothing learned yet: the default")
        self.assertEqual(timing.startup([1.2, 1.4, 3.1], 0.6, lead=2.5), 1.4, "one slow start doesn't count much")

    def test_never_so_long_that_too_little_is_handed_over(self) -> None:
        self.assertEqual(timing.startup([2.0, 2.2, 2.1], 0.6, lead=2.5), 2.5 - timing.MIN_HANDED)
