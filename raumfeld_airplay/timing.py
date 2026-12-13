# SPDX-License-Identifier: GPL-3.0-or-later
"""When the speakers play: starting them in step with other AirPlay 2 speakers (--in-step).

An AirPlay 2 sender has every speaker play at the same moment by telling each one when its audio
is due. shairport-sync hands the bridge the audio `lead` seconds before it is due. The Raumfeld
speakers know nothing of that: they play what they are sent as soon as they can, and keep playing
at their own pace. So a speaker is sent the audio that will be due when it has started up, and
nothing before it.

Speakers don't take the same time to start every time: 0.45 to 0.71 s on one system. So after a
start the bridge reads their position counter, which tells when they began to play, and leaves out
or puts in that much audio. Afterwards it keeps the stream where it was, and every two minutes it
reads the counter again: when the speakers' clock runs a little off the sender's, they drift away
by a few milliseconds a minute, and the counter shows it.

Everything here works on plain numbers; times are monotonic seconds handed in by the caller, so
the rules can be tested without a speaker or a clock.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field

from .streaming import PCM_BYTES_PER_SECOND, RATE

BREAK = 0.15            # a gap this long in the audio ends a flow of it
SETTLED_AFTER = 0.5     # audio counts as flowing evenly only once it has flowed this long
POURING_WINDOW = 0.4    # seconds over which the rate of arrival is judged
POURING_RATE = 1.5      # audio arriving this many times faster than it plays is the sender delivering its lead
SETTLE_LIMIT = 4.0      # how long a speaker that connects is kept waiting for the audio to flow evenly
OUT_OF_STEP = 0.3       # seconds the stream may run off the sender's timing before the speakers are started afresh
OUT_OF_STEP_AFTER = 3.0  # ... not checked this soon after a start
MEASURE_SECONDS = 6.0   # how long the speakers' position counter is read after a start, at least
MEASURE_LIMIT = 15.0    # ... and at most, when they are slow to start
MEASURE_READINGS = 25   # readings that count, before the start is taken as known
SLOW_ANSWER = 0.3       # a reading that took longer than this says too little
TOO_FAR = 1.0           # a start found further off than this is started afresh rather than made up
TOO_FAR_AGAIN = 60.0    # ... once: a second time within this many seconds it is left alone
MIN_HANDED = 1.0        # seconds of audio, at least, that speakers started in step are handed at once
STARTUPS = 5            # start-up times remembered per zone
KEEP_LOOKS = 10         # once a second: how far the stream has moved, judged by the middle of these
KEEP_TOLERANCE = 0.03   # seconds it may move before it is put back
RECOUNT_EVERY = 120.0   # seconds between later readings of the speakers' counter
RECOUNT_SECONDS = 8.0   # how long the counter is read each time
RECOUNTS = 3            # drift is judged by the middle of this many readings
DRIFT_TOLERANCE = 0.04  # seconds the speakers may drift before it is made up
DRIFT_LIMIT = 0.5       # a counter that moved further than this was started over: it is taken as the new base


class Pace:
    """How audio arrives from shairport-sync for one speaker.

    It arrives as it is due, `lead` seconds ahead, except when play starts and after a skip or
    seek: then the sender delivers the lead all at once, and it pours in."""

    def __init__(self) -> None:
        self.arrivals: deque[tuple[float, int]] = deque()   # (when, bytes) of the last second
        self.flow_began = 0.0
        self.last = 0.0

    def arrived(self, size: int, now: float) -> None:
        if now - self.last > BREAK:
            self.flow_began = now
        self.last = now
        self.arrivals.append((now, size))
        while self.arrivals and self.arrivals[0][0] < now - 1.0:
            self.arrivals.popleft()

    def pouring(self, now: float) -> bool:
        """Whether audio arrives faster than it plays."""
        recent = sum(size for at, size in self.arrivals if at >= now - POURING_WINDOW)
        return recent > POURING_RATE * POURING_WINDOW * PCM_BYTES_PER_SECOND

    def steady(self, now: float) -> bool:
        """Whether audio flows evenly: it has flowed for a moment and doesn't pour in. Then the
        newest of it is due `lead` seconds from now, and no more of it is on its way."""
        return now - self.last < BREAK and now - self.flow_began > SETTLED_AFTER and not self.pouring(now)


def startup(learned: Iterable[float], default: float, lead: float) -> float:
    """How long speakers will take to start: the middle of what they took the last times, the
    default while there is none. Never so long that they would be handed less than MIN_HANDED."""
    times = list(learned)
    return min(statistics.median(times) if times else default, lead - MIN_HANDED)


def start_sample(newest: int, lead: float, startup: float) -> int:
    """Where to start a speaker that takes `startup` seconds to start, when `newest` is the newest
    sample and due `lead` seconds from now: at the sample that will be due when it plays."""
    return newest - int(max(lead - startup, 0.0) * RATE)


@dataclass
class Start:
    """A start of a stream's speakers in step, and what the stream held then: what tells later
    whether they still are."""

    at: float          # when the speakers were handed the stream
    position: int      # PCM bytes fed to the encoder by then
    handed: float      # seconds of audio handed over at once
    adjusted: int = 0  # PCM bytes left out of the stream (+) or put into it (-) since, on purpose
    settled: float | None = None   # how far the stream was off once the start was measured and made up
    moves: deque[float] = field(default_factory=lambda: deque(maxlen=KEEP_LOOKS))
    looked_at: float = 0.0
    zero: float | None = None      # when the speakers' counter stood at zero, as found after the start
    drifts: deque[float] = field(default_factory=lambda: deque(maxlen=RECOUNTS))
    drift_made_up: float = 0.0

    def off(self, fed: int, now: float) -> float:
        """How far the stream has run off the sender's timing since: positive when more audio
        came than time passed, as after a skip, which the speakers still have to play through, so
        that they are behind; negative when less came and a gap was bridged with silence. What
        was left out or put in on purpose doesn't count."""
        return (fed + self.adjusted - self.position) / PCM_BYTES_PER_SECOND - (now - self.at)

    def out_of_step(self, off: float, now: float) -> bool:
        """Whether the speakers should be started afresh: only then are they in step again."""
        return now - self.at > OUT_OF_STEP_AFTER and abs(off - (self.settled or 0.0)) > OUT_OF_STEP

    def keep(self, off: float, now: float) -> float:
        """Once the start is made up: how far the stream has moved since, in seconds, to be made
        up as well; 0 while it hasn't for sure. Audio that arrives a little late, or a sender's
        clock that runs a little differently, moves it by hundredths of a second; how far it is
        off wobbles by as much from moment to moment, so it is judged by the middle of ten looks."""
        if self.settled is None or now - self.looked_at < 1.0:
            return 0.0
        self.looked_at = now
        self.moves.append(off - self.settled)
        moved = statistics.median(self.moves)
        if len(self.moves) < KEEP_LOOKS or abs(moved) <= KEEP_TOLERANCE:
            return 0.0
        self.settled += moved
        self.moves.clear()
        return moved

    def recount(self, zero: float) -> float:
        """A later finding of when the speakers' counter stood at zero. It moves when their clock
        runs off: later when they play slower than the sender sends, so that they fall behind.
        Returns how far they have drifted behind (negative: ahead) and not yet made up, in
        seconds, once the middle of three findings says so for sure; else 0."""
        if self.zero is None:
            return 0.0
        drift = zero - self.zero - self.drift_made_up
        if abs(drift) > DRIFT_LIMIT:
            # The counter was started over, as when rooms were regrouped: count from here.
            self.zero, self.drift_made_up = zero, 0.0
            self.drifts.clear()
            return 0.0
        self.drifts.append(drift)
        middle = statistics.median(self.drifts)
        if len(self.drifts) < RECOUNTS or abs(middle) <= DRIFT_TOLERANCE:
            return 0.0
        self.drift_made_up += middle
        self.drifts.clear()
        return middle


class StartEstimate:
    """When the speakers began to play a stream, from readings of their position counter.

    The counter shows whole seconds. A reading of n, taken between `before` and `after`, says it
    stood at zero between before - n - 1 and after - n; each reading narrows that down, and those
    taken just after it turns over pin it down."""

    def __init__(self, handed_at: float) -> None:
        self.handed_at = handed_at
        self.earliest, self.latest, self.readings = handed_at, math.inf, 0

    def reading(self, seconds: int | None, before: float, after: float) -> None:
        if not seconds or after - before > SLOW_ANSWER or after - seconds < self.handed_at:
            return   # not playing yet, a slow answer, or still the count of what played before
        self.earliest = max(self.earliest, before - seconds - 1)
        self.latest = min(self.latest, after - seconds)
        self.readings += 1

    def enough(self, now: float) -> bool:
        elapsed = now - self.handed_at
        return elapsed > MEASURE_LIMIT or (elapsed > MEASURE_SECONDS and self.readings >= MEASURE_READINGS)

    def known(self, few: bool = False) -> bool:
        """Whether the readings say when the counter stood at zero; `few` for a short look."""
        return self.readings >= (MEASURE_READINGS // 2 if few else MEASURE_READINGS) and self.latest >= self.earliest - 0.1

    @property
    def began(self) -> float:
        return (self.earliest + self.latest) / 2

    @property
    def within(self) -> float:
        """How far `began` may be off."""
        return max(self.latest - self.earliest, 0.0) / 2


def lateness(began: float, start: Start, lead: float, sound_delay: float, off: float) -> float:
    """How late speakers that began to play at `began` are, in seconds; negative when early.

    The first audio they were handed was due `lead` - `handed` seconds after it was handed over,
    and they sound `sound_delay` after their counter starts. `off` is how far the stream has run
    off the sender's timing since, which they are behind by as well."""
    return began + sound_delay - (start.at + lead - start.handed) + off
