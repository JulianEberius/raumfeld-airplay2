# SPDX-License-Identifier: GPL-3.0-or-later
"""Apple's public catalogue of songs, asked for what a sender leaves out.

The Music app sends a song's number and its ID in the store, but not which disc it is on.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from dataclasses import dataclass

log = logging.getLogger("raumfeld-airplay")

URL = "https://itunes.apple.com/lookup?entity=song&id={song}&country={store}"
TIMEOUT = 10.0
LARGEST = 10_000_000     # bytes of an answer
COVER_SIZE = "1200x1200bb"


@dataclass(frozen=True)
class Entry:
    disc: int | None = None    # None on an album of one disc
    discs: int | None = None
    cover: str = ""            # the cover's address


def parse(answer: bytes | str) -> Entry | None:
    """What the catalogue answered for one song. None if it doesn't have it."""
    try:
        results = json.loads(answer)["results"]
        song = next(result for result in results if result.get("kind") == "song")
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return None
    disc, discs, cover = song.get("discNumber"), song.get("discCount"), song.get("artworkUrl100")
    several = isinstance(disc, int) and isinstance(discs, int) and 1 <= disc <= discs and discs > 1
    return Entry(disc if several else None, discs if several else None,
                 re.sub(r"/100x100bb(?=\.\w+$)", "/" + COVER_SIZE, cover)
                 if isinstance(cover, str) and cover.startswith("https://") else "")


def fetch(url: str) -> bytes:
    """What is at an address; empty, and logged, if it can't be had."""
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT) as answer:
            data: bytes = answer.read(LARGEST + 1)
            return data if len(data) <= LARGEST else b""
    except (OSError, ValueError) as error:
        log.warning("archive: can't read %s: %s", url, error)
        return b""


def look_up(song: int, store: str) -> Entry | None:
    """The song with this ID in a country's store."""
    answer = fetch(URL.format(song=song, store=store))
    return parse(answer) if answer else None
