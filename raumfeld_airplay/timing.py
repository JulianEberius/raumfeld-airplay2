# SPDX-License-Identifier: GPL-3.0-or-later
"""When the speakers play: starting them in step with other AirPlay 2 speakers (--in-step).

An AirPlay 2 sender has every speaker play at the same moment by telling each one when its audio
is due. shairport-sync hands the bridge the audio `lead` seconds before it is due. The Raumfeld
speakers know nothing of that: they play what they are sent as soon as they can, and keep playing
at their own pace. So a speaker is sent the audio that will be due when it has started up, and
nothing before it.

Everything here works on plain numbers; times are monotonic seconds handed in by the caller, so
the rules can be tested without a speaker or a clock.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .streaming import PCM_BYTES_PER_SECOND, RATE

BREAK = 0.15            # a gap this long in the audio ends a flow of it
SETTLED_AFTER = 0.5     # audio counts as flowing evenly only once it has flowed this long
POURING_WINDOW = 0.4    # seconds over which the rate of arrival is judged
POURING_RATE = 1.5      # audio arriving this many times faster than it plays is the sender delivering its lead
SETTLE_LIMIT = 4.0      # how long a speaker that connects is kept waiting for the audio to flow evenly
OUT_OF_STEP = 0.3       # seconds the stream may run off the sender's timing before the speakers are started afresh
OUT_OF_STEP_AFTER = 3.0  # ... not checked this soon after a start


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

    def off(self, fed: int, now: float) -> float:
        """How far the stream has run off the sender's timing since: positive when more audio
        came than time passed, as after a skip, which the speakers still have to play through, so
        that they are behind; negative when less came and a gap was bridged with silence."""
        return (fed - self.position) / PCM_BYTES_PER_SECOND - (now - self.at)

    def out_of_step(self, off: float, now: float) -> bool:
        """Whether the speakers should be started afresh: only then are they in step again."""
        return now - self.at > OUT_OF_STEP_AFTER and abs(off) > OUT_OF_STEP
