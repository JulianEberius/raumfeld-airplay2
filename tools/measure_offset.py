#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""How far apart a Raumfeld speaker and the other AirPlay speakers play, measured with a microphone.

Play something on the Raumfeld room and on other AirPlay 2 speakers together, put this computer
where its microphone hears both, and run

    python3 tools/measure_offset.py wohnzimmer --bridge raspberrypi --ssh pi@raspberrypi

ROOM is the room's id as the bridge's /status lists it. --ssh says how to reach the bridge's
handles this uses, which answer only on the bridge's own machine; leave it out when the bridge
runs on this computer. What it measures is what --sound-delay is for, so run the bridge with
--in-step.

It records the room for half a minute and listens in on the bridge's stream at the same time:
the same music, straight from the source. Comparing the two shows the delays at which the music
reaches the microphone. To tell the speakers apart it turns the Raumfeld room down for the first
part, so that the others are heard alone, and plays its stream 150 ms later in the second part:
on the stream's time axis the Raumfeld speaker then stays put and everything else moves by 150 ms.
Afterwards the volume and the stream are as before. The recording is kept in memory only.

    python3 tools/measure_offset.py --selftest

Needs ffmpeg, and numpy and sounddevice: python3 -m pip install numpy sounddevice
"""

from __future__ import annotations

import argparse
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

import numpy as np

RATE = 48000      # what the analysis works in
SHIFT = 150       # ms the Raumfeld speaker's stream is played later in the second part
ALONE = 14.0      # seconds the other speakers are heard alone
SHIFTED = 18.0    # seconds of the second part
SETTLED = 14.0    # seconds something has to have been playing before a run: the bridge has made up its start by then
BAND = (300.0, 4000.0)   # Hz compared: what both a microphone and small speakers get right


# ------------------------------------------------------------ the analysis

def decode(data: bytes) -> np.ndarray:
    """Encoded audio as mono samples at RATE."""
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", str(RATE),
                          "-f", "f32le", "pipe:1"], input=data, capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).astype(np.float64)


def comparison(mic: np.ndarray, ref: np.ndarray, start: float, end: float,
               span: tuple[float, float] = (-0.5, 6.0), piece: float = 2.0) -> tuple[np.ndarray, np.ndarray]:
    """How strongly `ref` shows up in the part of `mic` from `start` to `end` seconds, at every delay
    in `span`: (delays in ms, strength). Strength is relative to the noise; chance alone gives
    about 2, a speaker 4 and more.

    Whitened (every frequency counts the same), so that the peaks are sharp even with music, which
    repeats itself. The recording is compared piece by piece and the results are added up: the
    microphone's clock and the music's differ a little, which would blur one long comparison."""
    n = 1 << int(np.ceil(np.log2(len(mic) + len(ref))))
    reference = np.conj(np.fft.rfft(ref, n))
    frequencies = np.fft.rfftfreq(n, 1 / RATE)
    band = (frequencies >= BAND[0]) & (frequencies <= BAND[1])
    lags = np.arange(n)
    lags[lags > n // 2] -= n
    keep = (lags >= span[0] * RATE) & (lags <= span[1] * RATE)
    order = np.argsort(lags[keep])
    delays = lags[keep][order] / RATE * 1000
    length = int(piece * RATE)
    total, pieces = np.zeros(len(delays)), 0
    for at in range(int(start * RATE), int(end * RATE) - length, length // 2):
        part = np.zeros(len(mic))
        part[at:at + length] = mic[at:at + length] * np.hanning(length)
        spectrum = np.fft.rfft(part, n) * reference
        spectrum /= np.abs(spectrum) + 1e-12
        spectrum[~band] = 0
        strength = np.abs(np.fft.irfft(spectrum, n))[keep][order]
        total += strength / (np.median(strength) + 1e-18)
        pieces += 1
    total /= max(pieces, 1)
    width = max(int(0.001 * RATE), 1)
    return delays, np.convolve(total, np.ones(width) / width, mode="same")


def first_arrival(delays: np.ndarray, strength: np.ndarray, near: float | None = None, reach: float = 45.0) -> tuple[float, float]:
    """Where a speaker's sound first reaches the microphone, in ms, and how strongly: the earliest
    point that reaches half of its strongest arrival. A speaker's drivers and the room's walls
    give a bundle of arrivals; the strongest of them isn't the same one every time, the first is.
    `near`: look for it there, else at the strongest arrival of all."""
    if near is None:
        near = float(delays[int(np.argmax(strength))])
    window = np.abs(delays - near) <= reach
    peak = float(strength[window].max())
    return float(delays[window][np.argmax(strength[window] >= 0.5 * peak)]), peak


def offset(mic: np.ndarray, ref: np.ndarray, shifted_at: float) -> tuple[float, bool, str]:
    """How much later the Raumfeld speaker plays than the others, in ms, whether that is sure, and
    what was found. Up to `shifted_at` seconds the others play alone, from then on the Raumfeld
    speaker's stream is SHIFT ms later. A Raumfeld speaker about SHIFT ms earlier than the others
    can't be told from them in the second part; that comes out as unsure."""
    delays, alone = comparison(mic, ref, 2.5, shifted_at - 0.3)
    _, both = comparison(mic, ref, shifted_at + 1.0, len(mic) / RATE - 0.5)
    noise = float(np.median(both))
    others, others_strength = first_arrival(delays, alone)
    strongest_alone = float(delays[int(np.argmax(alone))])
    # On the stream's axis the others moved by SHIFT when the stream did; the Raumfeld speaker stayed.
    others_moved, _ = first_arrival(delays, both, near=strongest_alone - SHIFT)
    rest = both.copy()
    rest[np.abs(delays - (strongest_alone - SHIFT)) <= 45] = 0
    raumfeld, raumfeld_strength = first_arrival(delays, rest)
    moved = others - others_moved
    sure = others_strength > 3 * noise and raumfeld_strength > 2.5 * noise and abs(moved - SHIFT) < 8
    found = (f"others first at {others:.1f} ms (strength {others_strength:.1f}), moved {moved:.1f} of {SHIFT} ms; "
             f"Raumfeld first at {raumfeld:.1f} ms (strength {raumfeld_strength:.1f}); noise {noise:.1f}")
    return raumfeld - others, sure, found


# ------------------------------------------------------------ the bridge and the room

class Bridge:
    def __init__(self, host: str, port: int, ssh: str | None) -> None:
        self.base, self.port, self.ssh = f"http://{host}:{port}", port, ssh

    def status(self) -> str:
        with urllib.request.urlopen(self.base + "/status", timeout=5) as response:
            return str(response.read().decode())

    def handle(self, path: str) -> None:
        """One of the handles that answer only on the bridge's own machine."""
        url = f"http://127.0.0.1:{self.port}{path}"
        if self.ssh:
            subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self.ssh, f"curl -sf -m 5 -o /dev/null '{url}'"],
                           check=True)
        else:
            urllib.request.urlopen(url, timeout=5).close()

    def playing(self, room: str) -> str | None:
        """The sink whose stream the room's zone plays, if the room plays."""
        status = self.status()
        line = re.search(r"^%s: .*$" % re.escape(room), status, re.M)
        if line is None:
            sys.exit(f"the bridge has no room {room!r}:\n{status}")
        if "session_open=True" not in line.group(0) or not re.search(r"audio_age=[0-2]\.", line.group(0)):
            return None
        for rooms, leader in re.findall(r"^zone (\S+): stream of (\S+)$", status, re.M):
            if room in rooms.split("+"):
                return str(leader)
        return None


def wait_for_play(bridge: Bridge, room: str, wait: float) -> str:
    deadline, since = time.time() + wait, None
    while True:
        leader = bridge.playing(room)
        since = (since or time.time()) if leader else None
        if leader and time.time() - since >= SETTLED:
            return leader
        if time.time() > deadline:
            sys.exit(f"nothing has been playing on {room} for {SETTLED:.0f} s")
        time.sleep(2)


def record(bridge: Bridge, room: str, leader: str, device: str | None) -> tuple[np.ndarray, np.ndarray, float]:
    """The microphone and the stream, recorded together: the room turned down at first, the stream
    shifted later. Returns both, and when the shift began, in seconds."""
    import sounddevice   # only needed here, so that --selftest runs without it

    stream: list[bytes] = []
    stop = threading.Event()

    def listen_in() -> None:
        with urllib.request.urlopen(f"{bridge.base}/stream/{leader}.flac?tap=1", timeout=10) as response:
            while not stop.is_set():
                stream.append(response.read(16384))

    chunks: list[np.ndarray] = []
    tap = threading.Thread(target=listen_in, daemon=True)
    tap.start()
    began = time.time()
    try:
        with sounddevice.InputStream(samplerate=RATE, channels=1, dtype="float32", device=device,
                                     callback=lambda data, frames, at, status: chunks.append(data.copy())):
            bridge.handle(f"/quiet?sink={room}&on=1")
            time.sleep(ALONE)
            bridge.handle(f"/quiet?sink={room}&on=0")
            bridge.handle(f"/nudge?sink={leader}&ms={SHIFT}")
            shifted_at = time.time() - began
            time.sleep(SHIFTED)
    finally:
        bridge.handle(f"/nudge?sink={leader}&ms={-SHIFT}")
        bridge.handle(f"/quiet?sink={room}&on=0")
        stop.set()
    tap.join(timeout=5)
    return np.concatenate(chunks)[:, 0].astype(np.float64), decode(b"".join(stream)), shifted_at


def measure(arguments: argparse.Namespace) -> None:
    bridge = Bridge(arguments.bridge, arguments.port, arguments.ssh)
    offsets: list[float] = []
    for run in range(arguments.runs):
        if run:
            bridge.handle(f"/again?sink={leader}")
            time.sleep(4)
        leader = wait_for_play(bridge, arguments.room, arguments.wait if not run else 60)
        print(f"run {run + 1}: measuring {arguments.room} (the stream of {leader}), {ALONE + SHIFTED:.0f} s", flush=True)
        mic, ref, shifted_at = record(bridge, arguments.room, leader, arguments.device)
        late, sure, found = offset(mic, ref, shifted_at)
        print(f"   {found}")
        print(f"   the Raumfeld speaker plays {abs(late):.1f} ms {'later' if late > 0 else 'earlier'} than the others"
              f"{'' if sure else ' (UNSURE: too weak or not where expected; left out)'}", flush=True)
        if sure:
            offsets.append(late)
    if not offsets:
        sys.exit("no sure measurement: move the microphone, or turn the music up")
    middle = statistics.median(offsets)
    print(f"\n{len(offsets)} sure of {arguments.runs}: {middle:+.1f} ms (from {min(offsets):+.1f} to {max(offsets):+.1f}), "
          "positive: the Raumfeld speaker is later")
    if abs(middle) >= 5:
        print(f"{'raise' if middle > 0 else 'lower'} --sound-delay by {abs(middle) / 1000:.3f}, then restart the bridge")


# ------------------------------------------------------------ checking the analysis

def selftest() -> None:
    """Two speakers a known distance apart, each with an echo, heard by a microphone whose clock
    runs 80 ppm off, in noise; the Raumfeld one plays SHIFT ms later from `shifted_at` on."""
    rng = np.random.default_rng(5)
    seconds = ALONE + SHIFTED
    t = np.arange(int(seconds * RATE)) / RATE
    music = sum(np.sin(2 * np.pi * f * t) * (np.sin(2 * np.pi * (0.5 + i * 0.37) * t) > 0)
                for i, f in enumerate((220, 277, 330, 440, 880, 1320)))
    music = music + rng.normal(0, 1.5, len(t)) * (np.sin(2 * np.pi * 2 * t) > 0.6)

    def heard(delay: np.ndarray | float) -> np.ndarray:
        positions = (t * (1 + 80e-6) - delay) * RATE
        return np.asarray(np.interp(positions, np.arange(len(music)), music, left=0, right=0))

    shifted_at = ALONE
    for apart in (-60.0, -12.0, 0.0, 45.0, 400.0):
        others = 1.300
        raumfeld = others + apart / 1000 + np.where(t >= shifted_at, SHIFT / 1000, 0.0)
        loud = np.where(t >= shifted_at, 0.5, 0.02)   # turned down at first
        # The stream itself is SHIFT ms later from then on: on its axis the others seem to move earlier.
        ref = np.asarray(np.interp(t - np.where(t >= shifted_at, SHIFT / 1000, 0.0), t, music, left=0))
        mic = (0.6 * heard(others) + 0.3 * heard(others + 0.0071) + loud * heard(raumfeld)
               + 0.2 * loud * heard(raumfeld + 0.0113) + rng.normal(0, 0.8, len(t)))
        late, sure, found = offset(mic, ref, shifted_at)
        print(f"{apart:+6.1f} ms apart: measured {late:+6.1f} ms, {'sure' if sure else 'UNSURE'} | {found}")
        assert sure and abs(late - apart) < 1.5, (late, apart)
    print("ok")


def main() -> None:
    parser = argparse.ArgumentParser(description="How far apart a Raumfeld speaker and other AirPlay speakers play.")
    parser.add_argument("room", nargs="?", help="the room near the microphone, as the bridge's /status lists it")
    parser.add_argument("--bridge", default="127.0.0.1", help="the address of the machine the bridge runs on")
    parser.add_argument("--port", type=int, default=8090, help="the bridge's --port")
    parser.add_argument("--ssh", help="ssh destination of the bridge's machine, e.g. pi@raspberrypi")
    parser.add_argument("--runs", type=int, default=1, help="with more, the speakers are started afresh before each further run")
    parser.add_argument("--wait", type=float, default=600, help="seconds to wait for something to play")
    parser.add_argument("--device", help="the microphone, if not the default one")
    parser.add_argument("--selftest", action="store_true", help="check the analysis on made-up sound")
    arguments = parser.parse_args()
    if arguments.selftest:
        selftest()
    elif not arguments.room:
        parser.error("which room? (as the bridge's /status lists it)")
    else:
        measure(arguments)


if __name__ == "__main__":
    main()
