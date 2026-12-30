# SPDX-License-Identifier: GPL-3.0-or-later
"""A private archive of what plays: every track heard from start to end is written to its own
file, tagged and with its cover, as BASE/artist/album/NN title.m4a. Tracks that are in the
archive already, in any common format, are skipped.

AirPlay doesn't mark in the audio where a track begins. The sender's now-playing record says
when the current track started on its clock (the record's timestamp minus the elapsed time)
and how long it is. Measured on the real speakers, that start always fell into the silence
between two tracks, within half a second. So the audio is cut by time: each piece of audio is
stamped with when it played, and a track gets the audio between its start and its end, or the
next track's start.

A track is kept only if it was heard whole: from its first two seconds to its last two, with
no seek in between. Pausing is fine, but not with the first AirPlay, whose stream goes on in
silence. Skipped and seeked tracks are thrown away.

A sender of the first AirPlay has no now-playing record. It tells the song's details, and where
the song begins and ends in the numbers its audio carries; shairport-sync says when those play.

What a track is stored as follows what the sender sent, which shairport-sync tells: its stream
is ALAC or AAC, and with AirPlay 2 it can switch between them as it plays. Audio that arrived
lossless is stored as ALAC (Apple Lossless), which adds no loss of its own and which the Music
app on a Mac or an iPhone takes, as it doesn't FLAC. Audio that arrived as AAC is stored as
AAC: a lossless file of it would be three times the size and hold nothing more. While a track
plays it is recorded to a hidden FLAC file, which stays readable when cut off; by the time it
is kept, all that the sender sent for it is known, and it becomes the one or the other.

The samples recorded are the sender's stream decoded and brought to the pipe's 44.1 kHz and
16 bits, so lossless here means no further codec loss, not the sender's samples bit for bit.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol

from . import catalogue, shairport
from .shairport import PIPE_AHEAD
from .streaming import CHANNELS, PCM_BYTES_PER_SECOND, RATE

log = logging.getLogger("raumfeld-airplay")

EXTENSION = ".m4a"
# What a kept track is stored as, in that container: as lossless as it arrived, and no more.
ALAC, AAC = "alac", "aac"
FORMAT_NAMES = {ALAC: "Apple Lossless", AAC: "AAC"}
ARCHIVE_FORMATS = ("auto", ALAC, AAC)   # the choices of --archive-format; auto: by what the sender sent
AAC_BITRATE = "256k"
# The codecs in shairport-sync's descriptions of what a sender sends, such as "AAC/48000/F24/2".
LOSSY_CODECS = ("AAC",)
LOSSLESS_CODECS = ("ALAC",)
# Seconds of lossy audio a take may hold and still count as lossless: shairport-sync says that the
# sender switched when it begins to decode the new format, a moment before that audio arrives.
FORMAT_TOLERANCE = 2.0
RECORDING = ".flac"   # what a track is recorded as while it plays
RECORDING_EXTENSIONS = (".flac", ".m4a")   # of hidden files left over: .flac.part, .m4a.tagged; .m4a.part: older
# A track in any of these formats counts as archived already.
ARCHIVED_EXTENSIONS = (".flac", ".m4a", ".m4p", ".alac", ".mp3", ".opus", ".ogg", ".aiff", ".aif", ".wav")
START_TOLERANCE = 2.0    # seconds of a track's beginning that may be missing from a recording
END_TOLERANCE = 2.0      # seconds of its end
SEEK_TOLERANCE = 2.0     # a record whose elapsed time is this far off from what was heard means a seek
WAIT_FOR_RECORD = 10.0   # seconds of audio past a track's end kept while the next track's record is awaited
# A sender of the first AirPlay is at least so many seconds ahead of what plays: 1.75 is usual, and Penguin's.
ON_ITS_WAY = 1.0
CLOCK_CHECK_EVERY = 3.0  # seconds of arrivals the clock is checked against
CLOCK_ERROR = 0.02       # how wrong it may be
CLOCK_SLACK = 0.3        # how far the audio's clock may lag behind when audio arrived
# How long before the sender plays it audio arrives from shairport-sync's pipe. shairport-sync
# keeps the pipe PIPE_AHEAD (1 s) ahead; measured on the Pi from an archived album, each file
# ended with 0.85-0.9 s of the next track, which began right after the previous one's silence.
AUDIO_LEAD = PIPE_AHEAD - 0.1
FRAME = 4                # bytes per stereo sample
NOW_PLAYING = "kMRMediaRemoteNowPlayingInfo"


@dataclass(frozen=True)
class Track:
    """A sender's now-playing record."""

    key: str                  # tells tracks apart
    title: str
    artist: str = ""
    album: str = ""
    genre: str = ""
    composer: str = ""
    number: int | None = None
    disc: int | None = None   # of an album with several
    discs: int | None = None  # how many it has
    duration: float = 0.0
    elapsed: float = 0.0      # how far into the track the sender was ...
    stamp: float = 0.0        # ... at this time (Unix time, the sender's clock)
    playing: bool = True
    cover: str = ""           # the cover image shairport-sync saved, if any
    song: int | None = None   # its ID in Apple's store
    codec: str = ""           # "AAC" or "ALAC", if the sender says what the song was before it was sent

    @property
    def start(self) -> float:
        """When the track started, or would have, had it played without pause."""
        return self.stamp - self.elapsed

    @property
    def end(self) -> float:
        return self.start + self.duration


def parse_now_playing(data: bytes | str) -> Track | None:
    """The record in busctl's JSON form of shairport-sync's NowPlayingInformation property.
    None if it lacks what cutting needs: a title, a duration and the timing."""
    try:
        fields = json.loads(data)["data"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(fields, dict):
        return None

    def get(name: str, full: bool = False) -> object:
        item = fields.get(name if full else NOW_PLAYING + name)
        return item.get("data") if isinstance(item, dict) else None

    def text(name: str) -> str:
        value = get(name)
        return value.strip() if isinstance(value, str) else ""

    def count(name: str) -> int | None:
        value = get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

    title, stamp_text = text("Title"), get("Timestamp")
    duration, elapsed, rate = get("Duration"), get("ElapsedTime"), get("PlaybackRate")
    if not title or not isinstance(stamp_text, str) or not isinstance(duration, (int, float)) \
            or not isinstance(elapsed, (int, float)) or duration <= 0:
        return None
    try:
        stamp = datetime.fromisoformat(stamp_text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    artist, album = text("Artist"), text("Album")
    identifier = get("UniqueIdentifier") or get("ContentItemIdentifier")
    cover = get("kShairportSyncNowPlayingInfoArtworkFilePath", full=True)
    cover_path = urllib.parse.unquote(cover[len("file://"):]) if isinstance(cover, str) and cover.startswith("file://") else ""
    return Track(key=str(identifier) if identifier else f"{artist}\n{album}\n{title}",
                 title=title, artist=artist, album=album, genre=text("Genre"), composer=text("Composer"),
                 number=count("TrackNumber"), disc=count("DiscNumber"), discs=count("TotalDiscCount"),
                 duration=float(duration), elapsed=float(elapsed), stamp=stamp,
                 playing=not isinstance(rate, (int, float)) or rate > 0, cover=cover_path,
                 song=count("iTunesStoreIdentifier"))


class SongReports:
    """The song as a sender of the first AirPlay tells it, in items of the metadata feed: its details, between
    "mdst" and "mden", and then where it begins and ends in the stream, counted in frames ("prgr"). shairport-sync
    says when a frame plays ("phbt"), by its own clock."""

    PAUSED = ("2", "3")   # of the play state "caps": stopped, paused

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        """The session is over."""
        self._arriving: dict[str, str] = {}
        self._details: dict[str, str] = {}
        self._span: tuple[int, int] | None = None       # the frames it begins and ends at
        self._clock: tuple[int, float] | None = None    # a frame, and when it plays (Unix time)
        self._new = False

    def report(self, code: str, value: str, clock_offset: float) -> None:
        """An item of the feed. `clock_offset` is what to add to shairport-sync's clock for Unix time."""
        if code == "mdst":
            self._arriving = {}
        elif code == "mden":
            self._details, self._span, self._new = self._arriving, None, False   # its progress follows
        elif code == "prgr":
            begin, _, end = numbers(value, 3)
            self._span, self._new = (begin, end), begin != end
        elif code == "phbt":
            frame, nanoseconds = numbers(value, 2)
            self._clock = frame, nanoseconds / 1e9 + clock_offset
        else:
            self._arriving[code] = value

    @property
    def paused(self) -> bool:
        return self._details.get("caps") in self.PAUSED

    def track(self, now: float) -> Track | None:
        """What was told since this was last asked, once it is complete."""
        details = self._details
        if not self._new or not self._span or not self._clock or not details.get("minm"):
            return None
        self._new = False
        (begin, end), (frame, plays) = self._span, self._clock
        ahead = (begin - frame + 2**31) % 2**32 - 2**31    # the count starts over at 2^32
        # shairport-sync's clock is right to a hundredth of a second, unlike the records AUDIO_LEAD was measured by.
        start = plays + ahead / RATE - (PIPE_AHEAD - AUDIO_LEAD)

        def count(code: str) -> int | None:
            return int(details.get(code, "0")) or None

        artist, album, title = (details.get(code, "") for code in ("asar", "asal", "minm"))
        return Track(key=details.get("aeSI") or f"{artist}\n{album}\n{title}", title=title, artist=artist, album=album,
                     genre=details.get("asgn", ""), composer=details.get("ascp", ""), number=count("astn"),
                     disc=count("asdn"), discs=count("asdc"), duration=(end - begin) % 2**32 / RATE,
                     elapsed=now - start, stamp=now, playing=not self.paused, song=count("aeSI"),
                     codec=codec if (codec := details.get("asfm", "").upper()) in LOSSY_CODECS + LOSSLESS_CODECS else "")


def numbers(value: str, count: int) -> list[int]:
    """The numbers in a text such as "1/2/3"; zeros if it isn't one of so many."""
    parts = value.strip().split("/")
    return [int(part) for part in parts] if len(parts) == count and all(map(str.isdecimal, parts)) else [0] * count


# ---------------------------------------------------------------- what tracks are stored as

def lossy(description: str) -> bool | None:
    """Whether a description of the sender's stream names a lossy codec; None if it names none that is known."""
    codec = description.partition("/")[0].upper()
    return True if codec in LOSSY_CODECS else False if codec in LOSSLESS_CODECS else None


def choose_format(heard: Mapping[str, int], preference: str = "auto", codec: str = "") -> tuple[str, str]:
    """What a take is stored as, and why. `heard` is how many bytes of its audio arrived under each
    description of the sender's stream, "" for none, and `codec` what the sender says the song was
    before that, if it does. Audio that was lossy on its way gains nothing from a lossless file;
    where the sender didn't say, the file is lossless, which is never wrong."""
    if preference in (ALAC, AAC):
        return preference, "as set with --archive-format"
    if lossy(codec):
        return AAC, f"the sender says it was {codec}"
    lossy_ones = [description for description in heard if lossy(description)]
    others = [description for description in heard if description and description not in lossy_ones]
    if sum(heard[description] for description in lossy_ones) > FORMAT_TOLERANCE * PCM_BYTES_PER_SECOND:
        return AAC, (f"the sender's stream was {' and '.join(lossy_ones)}"
                     + (f", besides {' and '.join(others)}" if others else ""))
    if others:
        return ALAC, f"the sender's stream was {' and '.join(others)}"
    return ALAC, "the sender didn't say what its stream was"


# ---------------------------------------------------------------- where tracks go

_UNSAFE = re.compile(r'[\x00-\x1f:*?"<>|]')


def clean(name: str, fallback: str) -> str:
    """A name made safe as a file or folder name, here and on the Mac or Windows reading the share."""
    name = _UNSAFE.sub("_", name.replace("/", "-").replace("\\", "-")).strip().lstrip(".").rstrip(". ")
    while len(name.encode()) > 150:
        name = name[:-1].rstrip(". ")
    return name or fallback


def track_stem(base: str, track: Track) -> str:
    """BASE/artist/album/NN title, without the extension."""
    title = clean(track.title, "Unknown Track")
    name = f"{track.number:02d} {title}" if track.number else title
    return os.path.join(base, clean(track.artist, "Unknown Artist"), clean(track.album, "Unknown Album"), name)


def archived(stem: str, exists: Callable[[str], bool] = os.path.exists) -> bool:
    return any(exists(stem + extension) for extension in ARCHIVED_EXTENSIONS)


def encoder_command(output: str) -> list[str]:
    """ffmpeg turning the PCM on its standard input into a FLAC file."""
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "s16le", "-ar", str(RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
            "-c:a", "flac", "-compression_level", "8", "-f", "flac", output]


def disc_tag(track: Track) -> str:
    """Which disc the track is on, as in "2/5". Raumfeld lists an album by track number and mixes
    its discs up without it; with it each further disc is an album of its own, "Title [Disc 2]"."""
    if not track.disc:
        return ""
    return f"{track.disc}/{track.discs}" if track.discs and track.discs >= track.disc else str(track.disc)


def tagging_command(source: str, track: Track, cover: str | None, output: str, encoding: str = ALAC) -> list[str]:
    """ffmpeg turning the recorded audio into the track's file, as Apple Lossless or as AAC, with
    its tags and cover."""
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", source]
    if cover:
        command += ["-i", cover]
    command += ["-map", "0:a", "-c:a", *(("aac", "-b:a", AAC_BITRATE) if encoding == AAC else ("alac",))]
    if cover:
        command += ["-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
    tags = {"title": track.title, "artist": track.artist, "album": track.album, "genre": track.genre,
            "composer": track.composer, "track": str(track.number) if track.number else "", "disc": disc_tag(track)}
    for name, value in tags.items():
        if value:
            command += ["-metadata", f"{name}={value}"]
    return command + ["-f", "ipod", output]


# ---------------------------------------------------------------- cutting the audio into tracks

class Writer(Protocol):
    """Where one track's audio goes."""

    def write(self, pcm: bytes) -> None: ...

    def finish(self, track: Track | None, encoding: str = ALAC) -> None:
        """Ends the recording: keeps it as `track`, as the latest record describes it and stored
        as `encoding`, or drops it if None."""


OpenWriter = Callable[[str], Writer]   # given the track's stem


@dataclass
class Take:
    """One track as it plays, and its recording."""

    track: Track
    state: str = "waiting"   # waiting for its audio, recording, skipped (archived already), missed, done
    writer: Writer | None = None
    stem: str = ""
    first: float = 0.0       # how far into the track the recording begins, seconds
    recorded: int = 0        # bytes
    # How many bytes of its audio arrived under each description of the sender's stream, "" for none.
    heard: dict[str, int] = field(default_factory=dict)

    @property
    def source(self) -> str:
        """What the sender's stream was while the track's audio arrived."""
        return ", ".join(description for description in self.heard if description)

    @property
    def position(self) -> float:
        """How far into the track the recording has got."""
        return self.first + self.recorded / PCM_BYTES_PER_SECOND


@dataclass
class Recorder:
    """Cuts one AirPlay speaker's audio into tracks and has the complete ones written."""

    base: str
    open_writer: OpenWriter
    busy: set[str] = field(default_factory=set)   # stems being recorded, shared by all speakers' recorders
    exists: Callable[[str], bool] = os.path.exists
    takes: list[Take] = field(default_factory=list)     # by start: the track playing, and any that follow
    waiting: list[tuple[float, bytes]] = field(default_factory=list)   # audio past the last track's end
    clock: float | None = None          # when the next audio plays, as far as is known
    last_record: tuple[str, float, float] | None = None
    last_owner: tuple[str, float] | None = None   # the track the latest audio was for, and its start then
    settled_at: float = 0.0             # when the clock is checked next, and by how much the audio was late at least ...
    least_late: float = 0.0             # ... since it was last checked
    silent: bool = False                # the sender paused, and what arrives is silence
    lead: float = AUDIO_LEAD            # how much earlier than it plays audio arrives
    preference: str = "auto"            # what kept tracks are stored as: one of ARCHIVE_FORMATS
    source: str = ""                    # the sender's stream as shairport-sync describes it now, if it has

    # --- what the sender says

    def record(self, track: Track) -> None:
        """A now-playing record from the sender."""
        if not track.playing:
            return   # paused, or a track's end reported: the audio says the same
        self.silent = False
        signature = (track.key, track.stamp, track.elapsed)
        if signature == self.last_record:
            return
        self.last_record = signature
        take = next((take for take in self.takes if take.track.key == track.key), None)
        if take is None:
            self._add(Take(track))
        elif take.state == "recording" and abs(track.elapsed - take.position) <= SEEK_TOLERANCE:
            take.track = track   # the same track, its timing refreshed (as after a pause)
        elif track.elapsed <= START_TOLERANCE and abs(track.start - take.track.start) > SEEK_TOLERANCE:
            self._drop(take)     # started over: try anew
            self.takes.remove(take)
            self._add(Take(track))
        elif take.state == "recording":
            log.info("not archiving %s: it was seeked in", describe(track))
            self._drop(take)
            take.state = "missed"
        else:
            take.track = track
        self.takes.sort(key=lambda take: take.track.start)
        self._place_waiting()

    def _add(self, take: Take) -> None:
        self.takes.append(take)

    def stop(self) -> None:
        """The sender is gone: keeps what is complete, drops the rest."""
        for take in self.takes:
            self._finish(take)
        self.takes, self.waiting, self.clock, self.last_record, self.last_owner = [], [], None, None, None
        self.silent, self.settled_at, self.least_late = False, 0.0, 0.0

    def progress(self, take: Take) -> float:
        """How far into its track a take is, in seconds: what was recorded of it, or for a track
        that isn't recorded, where the audio has got to."""
        if take.state == "recording":
            return take.position
        if self.clock is None:
            return 0.0
        return min(max(self.clock - take.track.start, 0.0), take.track.duration)

    def idle(self) -> None:
        """No audio for a while: a track that has been heard to its end is finished now, rather
        than when the next audio arrives."""
        for take in [take for take in self.takes if take.state == "recording"
                     and take.position >= take.track.duration - END_TOLERANCE]:
            self._finish(take)
            self.takes.remove(take)

    def paused(self, now: float) -> None:
        """The sender paused, but its stream goes on, in silence, as the first AirPlay's does. What it played is no
        whole track, except for one whose last audio is on its way already."""
        self.silent, self.waiting = True, []
        for take in self.takes:
            if take.state in ("waiting", "recording") and take.track.end > now + ON_ITS_WAY:
                log.info("not archiving %s: it was paused", describe(take.track))
                self._drop(take)
                take.state = "missed"

    # --- the audio

    def audio(self, pcm: bytes, arrived: float) -> None:
        """Audio that just arrived; `arrived` is the time it did (Unix time)."""
        arrived += self.lead   # when it plays, which is what the sender's timing refers to
        seconds = len(pcm) / PCM_BYTES_PER_SECOND
        earliest = arrived - seconds
        if self.clock is None:
            begins = earliest
        elif earliest - self.clock > 1.0:
            # After a pause the tracks' timeline has moved on by its length. The sender's new
            # record says so, but it may come after the audio, as it did on the Pi.
            self._shift_for_pause(earliest - self.clock)
            begins = earliest
        else:
            late = max(earliest - self.clock, 0.0)
            begins = min(max(self.clock, earliest - CLOCK_SLACK), earliest)
            # One late arrival is a delay on the way. If all are late, the clock is wrong: a session's first audio can
            # come early.
            self.least_late = min(self.least_late, late)
            if arrived >= self.settled_at:
                if self.settled_at and CLOCK_ERROR < self.least_late <= CLOCK_SLACK:
                    log.debug("archive: the audio's clock is set forward by %.2f s", self.least_late)
                    begins = min(begins + self.least_late, earliest)
                self.settled_at, self.least_late = arrived + CLOCK_CHECK_EVERY, late
        self.clock = begins + seconds
        self._place(begins, pcm)

    def _shift_for_pause(self, pause: float) -> None:
        playing = next((take for take in self.takes if self.last_owner and take.track.key == self.last_owner[0]), None)
        if not playing or not self.last_owner:
            return
        shift = pause - (playing.track.start - self.last_owner[1])   # less what a new record moved it already
        if shift > SEEK_TOLERANCE / 2:
            for take in self.takes:
                take.track = replace(take.track, stamp=take.track.stamp + shift)

    def _place(self, at: float, pcm: bytes) -> None:
        while pcm:
            self._finish_before(at)
            index = self._owner(at)
            if index is None:
                later = [take.track.start for take in self.takes if take.track.start > at]
                if not later:
                    if self.silent:
                        return
                    self.waiting.append((at, pcm))   # the next track's record is on its way
                    while self.waiting and at - self.waiting[0][0] > WAIT_FOR_RECORD:
                        self.waiting.pop(0)
                    return
                # Before the next known track: the rest of one that isn't known, or isn't recorded.
                skipped = pcm[:max(int((later[0] - at) * RATE), 1) * FRAME]
                pcm, at = pcm[len(skipped):], at + len(skipped) / PCM_BYTES_PER_SECOND
                continue
            take = self.takes[index]
            self.last_owner = (take.track.key, take.track.start)
            boundary = self._boundary(index)
            frames = int((boundary - at) * RATE) if boundary < float("inf") else len(pcm) // FRAME
            piece = pcm[:max(frames, 1) * FRAME]
            self._feed(take, at, piece)
            pcm, at = pcm[len(piece):], at + len(piece) / PCM_BYTES_PER_SECOND
        self._finish_before(at)

    def _place_waiting(self) -> None:
        waiting, self.waiting = self.waiting, []
        for at, pcm in waiting:
            self._place(at, pcm)

    def _owner(self, at: float) -> int | None:
        """The take the audio at `at` belongs to."""
        for index in range(len(self.takes) - 1, -1, -1):
            if self.takes[index].track.start <= at:
                return index if at < self._boundary(index) else None
        return None

    def _boundary(self, index: int) -> float:
        """Where the take's audio ends: at its end, or where the next track starts."""
        end = self.takes[index].track.end
        if index + 1 < len(self.takes):
            end = min(end, self.takes[index + 1].track.start)
        return end

    def _finish_before(self, at: float) -> None:
        """Finishes the takes whose audio all lies before `at`."""
        for index in range(len(self.takes) - 1, -1, -1):
            if self._boundary(index) <= at:
                self._finish(self.takes.pop(index))

    def _feed(self, take: Take, at: float, pcm: bytes) -> None:
        take.heard[self.source] = take.heard.get(self.source, 0) + len(pcm)
        if take.state == "waiting":
            into = at - take.track.start
            if into > START_TOLERANCE:
                take.state = "missed"   # its beginning was before this speaker's audio began
                return
            take.stem = track_stem(self.base, take.track)
            if take.stem in self.busy or archived(take.stem, self.exists):
                take.state = "skipped"
                log.debug("%s is archived already", describe(take.track))
                return
            take.writer, take.first, take.state = self.open_writer(take.stem), max(into, 0.0), "recording"
            self.busy.add(take.stem)
        if take.state == "recording" and take.writer:
            take.writer.write(pcm)
            take.recorded += len(pcm)

    def _finish(self, take: Take) -> None:
        if take.state == "recording":
            if take.position >= take.track.duration - END_TOLERANCE:
                assert take.writer
                encoding, why = choose_format(take.heard, self.preference, take.track.codec)
                take.writer.finish(take.track, encoding)
                self.busy.discard(take.stem)
                log.info("archiving %s%s as %s: %s", describe(take.track),
                         f" (disc {disc_tag(take.track)})" if take.track.disc else "", FORMAT_NAMES[encoding], why)
            else:
                log.info("not archiving %s: heard %.0f of %.0f seconds", describe(take.track),
                         take.position - take.first, take.track.duration)
                self._drop(take)
        take.state = "done"

    def _drop(self, take: Take) -> None:
        if take.writer:
            take.writer.finish(None)
            take.writer = None
        self.busy.discard(take.stem)


def describe(track: Track) -> str:
    return " - ".join(part for part in (track.artist, track.album, track.title) if part)


# ---------------------------------------------------------------- the files

def make_directories(path: str) -> None:
    """Creates the folders writable by their group. They take the group of the folder they are
    in, if that is set to pass it on, as on a share; changing their mode afterwards would undo
    that for a user outside the group, so it is set only by the umask."""
    previous = os.umask(0o002)
    try:
        os.makedirs(path, exist_ok=True)
    finally:
        os.umask(previous)


def claim_file(path: str) -> None:
    """Creates the folders for `path` and an empty file there. The file keeps the folders from
    being removed as empty by a recording of the same album that was dropped meanwhile."""
    for attempt in range(3):
        make_directories(os.path.dirname(path))
        try:
            with open(path, "wb"):
                return
        except FileNotFoundError:
            if attempt == 2:
                raise


def save_cover(track: Track, directory: str) -> str | None:
    """The album's cover file, saved next to its tracks from what shairport-sync received."""
    for name in ("cover.jpg", "cover.png"):
        if os.path.exists(os.path.join(directory, name)):
            return os.path.join(directory, name)
    if not track.cover:
        return None
    try:
        with open(track.cover, "rb") as file:
            return write_cover(file.read(), directory)
    except OSError:
        return None


def write_cover(data: bytes, directory: str) -> str | None:
    if not data:
        return None
    path = os.path.join(directory, "cover.png" if data.startswith(b"\x89PNG") else "cover.jpg")
    with open(path, "wb") as file:
        file.write(data)
    os.chmod(path, 0o664)
    return path


_finishing: set[asyncio.Future[None]] = set()   # the recordings being turned into their files


class FileWriter:
    """Records one track with ffmpeg into a hidden file next to where it is to go. A kept
    recording is then copied into the track's file with its tags and cover, which are known
    for certain only by then."""

    def __init__(self, stem: str, store: str = "us") -> None:
        self.store = store   # the country whose store is asked for what the sender left out
        self.directory, name = os.path.split(stem)
        self.final = stem + EXTENSION
        self.recording = os.path.join(self.directory, f".{name}{RECORDING}.part")
        self.tagged = os.path.join(self.directory, f".{name}{EXTENSION}.tagged")
        self.process: asyncio.subprocess.Process | None = None
        self.pending: list[bytes] = []
        self.started = asyncio.ensure_future(self._start())

    async def _start(self) -> None:
        claim_file(self.recording)
        self.process = await asyncio.create_subprocess_exec(
            *encoder_command(self.recording), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        assert self.process.stdin
        for pcm in self.pending:
            self.process.stdin.write(pcm)
        self.pending = []

    def write(self, pcm: bytes) -> None:
        if self.process and self.process.stdin:
            if not self.process.stdin.is_closing():
                self.process.stdin.write(pcm)
        elif not self.started.done():
            self.pending.append(pcm)

    def finish(self, track: Track | None, encoding: str = ALAC) -> None:
        # Held until it is done: by then the recorder has let go of the writer, and the event loop
        # holds on to no task.
        task = asyncio.ensure_future(self._finish(track, encoding))
        _finishing.add(task)
        task.add_done_callback(_finishing.discard)

    def _remove_empty_folders(self) -> None:
        """Removes the album's and the artist's folder again if nothing is in them."""
        directory = self.directory
        for _ in range(2):
            try:
                os.rmdir(directory)
            except OSError:
                return
            directory = os.path.dirname(directory)

    async def _finish(self, track: Track | None, encoding: str) -> None:
        try:
            await self.started
            assert self.process and self.process.stdin
            self.process.stdin.close()
            _, errors = await self.process.communicate()
            if track is None:
                os.remove(self.recording)
                self._remove_empty_folders()
                return
            if self.process.returncode:
                log.error("archive: recording %s failed: %s", self.final, errors.decode(errors="replace").strip()[-300:])
                return
            cover = save_cover(track, self.directory)
            if track.song and not (track.disc and cover):
                track, cover = await self._complete(track, cover)
            tagging = await asyncio.create_subprocess_exec(
                *tagging_command(self.recording, track, cover, self.tagged, encoding),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, errors = await tagging.communicate()
            if tagging.returncode:
                log.error("archive: tagging %s failed: %s", self.final, errors.decode(errors="replace").strip()[-300:])
                return
            os.chmod(self.tagged, 0o664)
            os.replace(self.tagged, self.final)
        except OSError as error:
            log.error("archive: can't write %s: %s", self.final, error)
        finally:
            for leftover in (self.recording, self.tagged):
                try:
                    os.remove(leftover)
                except OSError:
                    pass

    async def _complete(self, track: Track, cover: str | None) -> tuple[Track, str | None]:
        """Adds the disc and the cover from Apple's catalogue where the sender didn't tell them."""
        assert track.song
        entry = await asyncio.to_thread(catalogue.look_up, track.song, self.store)
        if not entry:
            log.info("archive: the store (%s) doesn't have %s, song %d", self.store, describe(track), track.song)
            return track, cover
        if not track.disc and entry.disc:
            track = replace(track, disc=entry.disc, discs=entry.discs)
            log.info("archive: %s is on disc %s, by the store", describe(track), disc_tag(track))
        if not cover and entry.cover:
            cover = write_cover(await asyncio.to_thread(catalogue.fetch, entry.cover), self.directory)
        return track, cover


def remove_leftovers(base: str) -> int:
    """Removes the hidden files of recordings that were cut off, as by a restart. Returns how many."""
    removed = 0
    for directory, _, names in os.walk(base):
        for name in names:
            if name.startswith(".") and name.endswith(tuple(extension + leftover for extension in RECORDING_EXTENSIONS
                                                            for leftover in (".part", ".tagged"))):
                try:
                    os.remove(os.path.join(directory, name))
                    removed += 1
                except OSError:
                    pass
    return removed


def now_playing_command(tag: str) -> list[str]:
    """busctl reading the now-playing record of the shairport-sync instance `tag`."""
    return shairport.property_command(tag, "org.gnome.ShairportSync.Client", "NowPlayingInformation")
