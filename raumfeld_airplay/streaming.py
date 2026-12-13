# SPDX-License-Identifier: GPL-3.0-or-later
"""The audio on its way to the speakers: raw PCM from shairport-sync, encoded to an endless
stream that the Raumfeld host fetches over HTTP like an internet radio station."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass

RATE, CHANNELS, BITS = 44100, 2, 16
FRAME_BYTES = CHANNELS * BITS // 8   # one sample of every channel
PCM_BYTES_PER_SECOND = RATE * FRAME_BYTES
BACKLOG_SECONDS = 6   # how far a listener may fall behind before it counts as stalled
HEAD_START = 2.0      # seconds of the stream a speaker is sent at once when it connects


@dataclass(frozen=True)
class Format:
    """An encoding the speakers can be sent."""

    name: str                 # also the stream's file extension
    content_type: str
    protocol_info: str        # how UPnP describes it
    encoder: tuple[str, ...]  # ffmpeg's output options
    bytes_per_second: int     # roughly
    has_header: bool          # the stream starts with a header that every listener needs first


MP3 = Format("mp3", "audio/mpeg",
             "http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=00;DLNA.ORG_FLAGS=01700000000000000000000000000000",
             ("-c:a", "libmp3lame", "-b:a", "320k", "-f", "mp3"), 40_000, False)
# Short frames (26 ms instead of ffmpeg's 104 ms): a listener can only be started where a frame
# begins, and the encoder holds back less than a frame of audio.
FLAC_BLOCK_SIZE = 1152
FLAC = Format("flac", "audio/flac", "http-get:*:audio/flac:*",
              ("-c:a", "flac", "-compression_level", "5", "-frame_size", str(FLAC_BLOCK_SIZE), "-f", "flac"), 120_000, True)
FORMATS = {fmt.name: fmt for fmt in (MP3, FLAC)}

# Internet radio's way of naming the track inside the stream ("ICY"), for listeners that ask for it:
# after every ICY_INTERVAL bytes of audio comes a block that is empty or holds the new title.
ICY_REQUEST = "icy-metadata"
ICY_INTERVAL = 16_000
ICY_TITLE_BYTES = 480

FLAC_MARKER = b"fLaC"
FLAC_FRAME_SYNC = b"\xff\xf8"   # how a frame of a fixed-blocksize FLAC stream starts


def stream_path(ident: str, fmt: Format) -> str:
    return f"/stream/{ident}.{fmt.name}"


def stream_response(fmt: Format, titles: bool = False, name: str = "") -> bytes:
    """The start of the answer to a request for a stream; `titles` if track titles will be woven in."""
    icy = f"icy-metaint: {ICY_INTERVAL}\r\nicy-name: {name}\r\n" if titles else ""
    return (f"HTTP/1.1 200 OK\r\nContent-Type: {fmt.content_type}\r\nCache-Control: no-cache\r\n"
            f"{icy}Connection: close\r\nAccept-Ranges: none\r\n\r\n").encode()


def wants_titles(request: bytes) -> bool:
    """Whether an HTTP request asks for track titles inside the stream."""
    for line in request.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == ICY_REQUEST.encode():
            return value.strip() == b"1"
    return False


def icy_block(title: str | None) -> bytes:
    """A title block: a length byte counting units of 16 bytes, then the padded text. None for no news."""
    if title is None:
        return b"\0"
    text = title.replace("';", "'\u200a;").encode()[:ICY_TITLE_BYTES].decode(errors="ignore")   # whole characters only
    body = f"StreamTitle='{text}';".encode()
    units = -(-len(body) // 16)
    return bytes([units]) + body.ljust(units * 16, b"\0")


class TitleWeaver:
    """Weaves title blocks into one listener's stream."""

    def __init__(self) -> None:
        self._until_block = ICY_INTERVAL
        self._told = ""

    def weave(self, data: bytes, title: str) -> bytes:
        """`data` with the blocks that fall into it; `title` goes into the first one after it changed."""
        pieces: list[bytes] = []
        while len(data) >= self._until_block:
            pieces.append(data[:self._until_block])
            data = data[self._until_block:]
            pieces.append(icy_block(title if title != self._told else None))
            self._told, self._until_block = title, ICY_INTERVAL
        self._until_block -= len(data)
        pieces.append(data)
        return b"".join(pieces)


def silence(seconds: float) -> bytes:
    return bytes(int(PCM_BYTES_PER_SECOND * seconds) & ~3)


def encoder_command(fmt: Format) -> list[str]:
    """ffmpeg turning PCM on its standard input into `fmt` on its standard output, without delay."""
    return ["ffmpeg", "-hide_banner", "-loglevel", "error",
            # Without these ffmpeg collects seconds of input before it produces anything.
            "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
            "-f", "s16le", "-ar", str(RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
            *fmt.encoder, "-flush_packets", "1", "pipe:1"]


def flac_header_length(data: bytes) -> int | None:
    """The length of the header a FLAC stream starts with: the marker and its metadata blocks.
    None while `data` doesn't hold all of it yet."""
    if len(data) < 4:
        return None
    if data[:4] != FLAC_MARKER:
        raise ValueError("not a FLAC stream")
    position = 4
    while True:
        if len(data) < position + 4:
            return None
        last = bool(data[position] & 0x80)
        position += 4 + int.from_bytes(data[position + 1:position + 4], "big")
        if len(data) < position:
            return None
        if last:
            return position


def flac_block_size(header: bytes) -> int:
    """The block size, in samples, that a FLAC stream's header announces: the smallest it will use,
    which is the size of all its frames but the last. 0 if the header is too short to say."""
    return int.from_bytes(header[8:10], "big") if len(header) >= 10 and header[:4] == FLAC_MARKER else 0


def _crc8(data: bytes) -> int:
    """The checksum a FLAC frame's header ends with."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def flac_frame_number(data: bytes) -> int | None:
    """The number of the frame that `data` begins with, in a FLAC stream of fixed block size.
    None if it doesn't begin with a frame's header; the header's checksum tells, since the two
    bytes a frame starts with also turn up inside frames."""
    if len(data) < 6 or not data.startswith(FLAC_FRAME_SYNC):
        return None
    # After the four bytes that every header has comes the number, written the way UTF-8 writes characters.
    first = data[4]
    if first < 0x80:
        length, number = 1, first
    else:
        length, mask = 0, 0x80
        while first & mask:
            length, mask = length + 1, mask >> 1
        if not 2 <= length <= 7 or len(data) < 4 + length:
            return None
        number = first & (mask - 1)
        for byte in data[5:4 + length]:
            if byte & 0xC0 != 0x80:
                return None
            number = (number << 6) | (byte & 0x3F)
    # A header may go on to spell out its block size (1 or 2 bytes) and its sample rate (1 or 2).
    end = 4 + length + {6: 1, 7: 2}.get(data[2] >> 4, 0) + {12: 1, 13: 2, 14: 2}.get(data[2] & 0x0F, 0)
    if len(data) <= end or _crc8(data[:end]) != data[end]:
        return None
    return number


FRAME_HEADER_BYTES = 16   # no frame header is longer


def split_frames(data: bytes, last: int | None) -> list[tuple[bytes, int | None]]:
    """`data`, a piece of a FLAC stream, cut where its frames begin: (piece, number of the frame it
    begins with), in order. The first piece's number is None if `data` begins inside a frame.

    `last` is the number of the last frame seen before `data`, None if there was none. A frame
    counts only if its number follows on from there, which rules out what merely looks like one.
    A frame whose header is cut off by the end of `data` isn't seen; it stays part of the piece
    before it, and the frame after it still follows on."""
    def frame_at(position: int) -> int | None:
        number = flac_frame_number(data[position:position + FRAME_HEADER_BYTES])
        if number is None or (last is not None and not last < number <= last + 64):
            return None
        return number

    pieces: list[tuple[bytes, int | None]] = []
    start, begins = 0, frame_at(0)
    if begins is not None:
        last = begins
    position = data.find(FLAC_FRAME_SYNC, 1)
    while position != -1:
        number = frame_at(position)
        if number is not None:
            pieces.append((data[start:position], begins))
            start, begins, last = position, number, number
        position = data.find(FLAC_FRAME_SYNC, position + 1)
    pieces.append((data[start:], begins))
    return pieces


class Listener:
    """One HTTP connection fetching a stream."""

    def __init__(self, peer: str, fmt: Format, titles: bool = False) -> None:
        self.peer = peer
        self.titles = TitleWeaver() if titles else None   # set if it asked for track titles
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.queued = 0   # bytes waiting to be sent
        self.sent = 0
        self.started = not fmt.has_header   # whether it has been sent the stream's header, if there is one
        self.connected = time.monotonic()
        self.last_sent = self.connected     # when it last took data
        self._limit = BACKLOG_SECONDS * fmt.bytes_per_second

    def offer(self, data: bytes, header: bytes = b"") -> bool:
        """Queues data for the listener. A listener that hasn't started yet waits for the stream's
        header to be known and for data that begins a frame, and is given the header first.
        False if the listener has fallen too far behind to take more."""
        if not self.started:
            if not header or not data.startswith(FLAC_FRAME_SYNC):
                return True
            self.started = True
            data = header + data
        if self.queued > self._limit:
            return False
        self.queued += len(data)
        self.queue.put_nowait(data)
        return True

    def abandon(self) -> None:
        """Drops what is still waiting and ends the connection."""
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queued = 0
        self.queue.put_nowait(None)


class RecentStream:
    """The last few seconds of a stream, given to a speaker as a head start when it connects:
    the stream is live, so without one a speaker's buffer holds only what it waited for before
    starting, and a short network stall empties it. It plays that much later than the sender."""

    def __init__(self, seconds: float = HEAD_START) -> None:
        self.seconds = seconds
        self._chunks: deque[tuple[float, bytes, int | None]] = deque()

    def add(self, data: bytes, now: float, sample: int | None = None) -> None:
        """`sample`: where in the stream `data` begins, counted in samples, if it begins a frame."""
        self._chunks.append((now, data, sample))
        while self._chunks and self._chunks[0][0] < now - self.seconds:
            self._chunks.popleft()

    def since(self, now: float) -> list[bytes]:
        """What arrived within the last few seconds, oldest first."""
        return [data for at, data, _ in self._chunks if at >= now - self.seconds]

    def starting_at(self, sample: int) -> tuple[list[bytes], int | None]:
        """What is held from the first piece on that begins a frame at or after `sample`, and
        where that piece begins. Nothing, and None, if no piece held does."""
        chunks = list(self._chunks)
        for index, (_, _, begins) in enumerate(chunks):
            if begins is not None and begins >= sample:
                return [data for _, data, _ in chunks[index:]], begins
        return [], None

    def clear(self) -> None:
        self._chunks.clear()
