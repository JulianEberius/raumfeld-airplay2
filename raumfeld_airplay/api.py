# SPDX-License-Identifier: GPL-3.0-or-later
"""The JSON API's plumbing, free of I/O: reading a request, wording an answer.

The API lives under /api/v1 on the bridge's HTTP port. What it answers is put together in
`bridge`, which knows the rooms and the recorders.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass

from .archive import Recorder, choose_format

ROOT = "/api/v1"
VERSION = 1
MAX_BODY = 65536   # bytes of a request's body; what the API takes is a few dozen

REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict",
           411: "Length Required", 413: "Content Too Large"}


class Refusal(Exception):
    """A request the API answers with an error."""

    def __init__(self, status: int, reason: str, allow: str = "") -> None:
        super().__init__(reason)
        self.status, self.reason, self.allow = status, reason, allow


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, str]


def parse_request(head: bytes) -> Request:
    """The request line of a request's head. Lenient: what is missing is empty."""
    method, target, *_ = head.split(b"\r\n", 1)[0].decode(errors="replace").split(" ") + ["", ""]
    path, _, query_string = target.partition("?")
    return Request(method, path, {key: values[0] for key, values in urllib.parse.parse_qs(query_string).items()})


def body_length(head: bytes) -> int:
    """How many bytes of body follow a request's head, by its Content-Length."""
    lengths: set[str] = set()
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.decode(errors="replace").partition(":")
        if name.strip().lower() == "transfer-encoding":
            raise Refusal(411, "send the body with a Content-Length")
        if name.strip().lower() == "content-length":
            lengths.add(value.strip())
    if not lengths:
        return 0
    text = lengths.pop()
    if lengths or not (text.isascii() and text.isdigit()):
        raise Refusal(400, "the Content-Length is not a number")
    if int(text) > MAX_BODY:
        raise Refusal(413, f"the body is larger than {MAX_BODY} bytes")
    return int(text)


def response(status: int, payload: object, allow: str = "") -> bytes:
    """An HTTP response with `payload` as its JSON body."""
    body = json.dumps(payload, ensure_ascii=False).encode() + b"\n"
    head = f"HTTP/1.1 {status} {REASONS[status]}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    if allow:
        head += f"Allow: {allow}\r\n"
    return (head + "Connection: close\r\n\r\n").encode() + body


def refusal(refused: Refusal) -> bytes:
    return response(refused.status, {"error": refused.reason}, refused.allow)


def wanted_recording(body: bytes) -> bool:
    """What a request to switch recording asks for: its body is {"enabled": true or false}."""
    try:
        wanted = json.loads(body)
    except ValueError:   # also what bytes that aren't UTF-8 raise
        raise Refusal(400, 'the body is not JSON; send {"enabled": true} or {"enabled": false}') from None
    if not isinstance(wanted, dict) or not isinstance(wanted.get("enabled"), bool):
        raise Refusal(400, 'the body must be {"enabled": true} or {"enabled": false}')
    return bool(wanted["enabled"])


def takes(sink_id: str, room_name: str, recorder: Recorder) -> list[dict[str, object]]:
    """What a room's recorder holds right now: the track that plays and any known to follow.
    `source` is what the sender's stream was while the track's audio arrived, `format` what the
    track would be stored as by what is known so far."""
    return [{"sink": sink_id, "room": room_name, "artist": take.track.artist, "album": take.track.album,
             "title": take.track.title, "state": take.state, "position": round(recorder.progress(take), 1),
             "duration": round(take.track.duration, 1) if take.track.duration > 0 else None,
             "source": take.source or None, "format": choose_format(take.heard, recorder.preference, take.track.codec)[0]}
            for take in recorder.takes]
