# SPDX-License-Identifier: GPL-3.0-or-later
"""Announcing the bridge on the network, so that an app finds it without being told where it is:
a DNS-SD service of type `_rf-airplay._tcp` on the HTTP port, published through the system's Avahi.

Avahi keeps what a D-Bus client publishes only for as long as that client stays connected. That
is what is wanted here: the announcement is gone the moment the bridge is, however it ended. It
also means that a helper like busctl, which connects for one call, can't do it. So this module
speaks the little of D-Bus that it takes itself, over the system bus's socket: the handshake,
method calls with the few argument types Avahi's publishing needs, and reading replies and signals.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field

from . import __version__

log = logging.getLogger("raumfeld-airplay")

SERVICE_TYPE = "_rf-airplay._tcp"   # DNS-SD allows a service name 15 characters
SYSTEM_BUS = "/run/dbus/system_bus_socket"
RETRY_SECONDS = 60.0
CALL_TIMEOUT = 10.0

DBUS = "org.freedesktop.DBus"
AVAHI = "org.freedesktop.Avahi"
AVAHI_RESTARTS = f"type='signal',sender='{DBUS}',interface='{DBUS}',member='NameOwnerChanged',arg0='{AVAHI}'"
# The states of an Avahi entry group.
ESTABLISHED, COLLISION, FAILURE = 2, 3, 4

# Message types and header fields of the D-Bus wire format.
CALL, RETURN, ERROR, SIGNAL = 1, 2, 3, 4
PATH, INTERFACE, MEMBER, ERROR_NAME, REPLY_SERIAL, DESTINATION, SENDER, SIGNATURE = range(1, 9)
_FIELD_TYPES = {PATH: "o", INTERFACE: "s", MEMBER: "s", ERROR_NAME: "s", REPLY_SERIAL: "u", DESTINATION: "s",
                SENDER: "s", SIGNATURE: "g"}
_NUMBERS = {"y": "B", "b": "I", "q": "H", "i": "i", "u": "I"}
_TYPES = re.compile(r"aay|[ybqiusog]")   # the argument types this module can write; it reads all but the first


class BusError(Exception):
    """The bus or Avahi refused a call, or said something that makes no sense."""


@dataclass(frozen=True)
class Message:
    kind: int
    serial: int
    fields: dict[int, object] = field(default_factory=dict)   # the header's, by code
    values: tuple[object, ...] = ()                           # the body's

    @property
    def member(self) -> str:
        return f"{self.fields.get(INTERFACE, '')}.{self.fields.get(MEMBER, '')}"


# ---------------------------------------------------------------- the wire format

def _pad(buffer: bytearray, alignment: int) -> None:
    buffer.extend(bytes(-len(buffer) % alignment))


def _write(buffer: bytearray, signature: str, values: Sequence[object]) -> None:
    """Appends the values in D-Bus's little-endian form. Alignment counts from the buffer's start."""
    kinds = _TYPES.findall(signature)
    if "".join(kinds) != signature or len(kinds) != len(values):
        raise ValueError(f"can't write {len(values)} value(s) as {signature!r}")
    for kind, value in zip(kinds, values):
        if kind in _NUMBERS and isinstance(value, int):
            code = _NUMBERS[kind]
            _pad(buffer, struct.calcsize(code))
            buffer += struct.pack("<" + code, value)
        elif kind in "so" and isinstance(value, str):
            _pad(buffer, 4)
            buffer += struct.pack("<I", len(value.encode())) + value.encode() + b"\0"
        elif kind == "g" and isinstance(value, str):
            buffer += bytes([len(value)]) + value.encode() + b"\0"
        elif kind == "aay" and isinstance(value, (list, tuple)):
            _pad(buffer, 4)
            at = len(buffer)
            buffer += bytes(4)
            for item in value:
                _pad(buffer, 4)
                buffer += struct.pack("<I", len(item)) + bytes(item)
            buffer[at:at + 4] = struct.pack("<I", len(buffer) - at - 4)
        else:
            raise ValueError(f"can't write {value!r} as {kind!r}")


def encode(message: Message) -> bytes:
    """The message as it goes over the wire. The body's types are the header's SIGNATURE field."""
    signature = message.fields.get(SIGNATURE, "")
    assert isinstance(signature, str)
    body = bytearray()
    _write(body, signature, message.values)
    data = bytearray(b"l" + bytes([message.kind, 0, 1]) + struct.pack("<III", len(body), message.serial, 0))
    for code, value in message.fields.items():
        if code == SIGNATURE and not value:
            continue
        _pad(data, 8)
        data.append(code)
        _write(data, "g" + _FIELD_TYPES[code], (_FIELD_TYPES[code], value))
    data[12:16] = struct.pack("<I", len(data) - 16)
    _pad(data, 8)
    return bytes(data + body)


class _Reader:
    def __init__(self, data: bytes, order: str) -> None:
        self.data, self.order, self.at = data, order, 0

    def number(self, code: str) -> int:
        size = struct.calcsize(code)
        self.at += -self.at % size
        (value,) = struct.unpack_from(self.order + code, self.data, self.at)
        self.at += size
        return int(value)

    def text(self, length: int) -> str:
        if self.at + length >= len(self.data):
            raise ValueError("a D-Bus message that is cut short")
        value = self.data[self.at:self.at + length].decode(errors="replace")
        self.at += length + 1
        return value

    def value(self, kind: str) -> object:
        if kind in _NUMBERS:
            return self.number(_NUMBERS[kind])
        if kind in "so":
            return self.text(self.number("I"))
        if kind == "g":
            return self.text(self.number("B"))
        raise ValueError(f"can't read a {kind!r}")


def _order(data: bytes) -> str:
    if data[:1] not in (b"l", b"B"):
        raise ValueError("not a D-Bus message")
    return "<" if data[:1] == b"l" else ">"


def message_length(beginning: bytes) -> int:
    """How long the message is whose first 16 bytes these are."""
    body, _, fields = struct.unpack_from(_order(beginning) + "III", beginning, 4)
    return 16 + int(fields) + -int(fields) % 8 + int(body)


def decode(data: bytes) -> Message:
    """A message off the wire. Of its body, the values up to the first of a type this module
    doesn't read; those of the header fields it doesn't know are left out likewise."""
    reader = _Reader(data, _order(data))
    try:
        reader.at = 8
        serial = reader.number("I")
        end = reader.number("I") + 16
        fields: dict[int, object] = {}
        while reader.at < end:
            reader.at += -reader.at % 8
            code, kind = reader.number("B"), reader.value("g")
            if kind != _FIELD_TYPES.get(code, "u"):
                raise ValueError(f"header field {code} of type {kind!r}")
            fields[code] = reader.value(str(kind))
        reader.at = end + -end % 8
        values: list[object] = []
        for kind in str(fields.get(SIGNATURE, "")):
            if kind not in _NUMBERS and kind not in "sog":
                break
            values.append(reader.value(kind))
    except struct.error as error:
        raise ValueError(f"a D-Bus message that is cut short: {error}") from None
    return Message(data[1], serial, fields, tuple(values))


# ---------------------------------------------------------------- the bus

class Bus:
    """A connection to the system bus."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self.serial = 0
        self.signals: list[Message] = []   # those that arrived while a reply was awaited

    @classmethod
    async def connect(cls, path: str = SYSTEM_BUS) -> Bus:
        async with asyncio.timeout(CALL_TIMEOUT):
            reader, writer = await asyncio.open_unix_connection(path)
            bus = cls(reader, writer)
            try:
                # The handshake: the bus takes the user from the socket, and is told the same.
                writer.write(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
                answer = await reader.readline()
                if not answer.startswith(b"OK"):
                    raise BusError(f"the bus doesn't let us in: {answer.decode(errors='replace').strip()}")
                writer.write(b"BEGIN\r\n")
                await bus.call(DBUS, "/org/freedesktop/DBus", DBUS, "Hello")
            except BaseException:
                bus.close()
                raise
        return bus

    def close(self) -> None:
        self.writer.close()

    async def read(self) -> Message:
        beginning = await self.reader.readexactly(16)
        return decode(beginning + await self.reader.readexactly(message_length(beginning) - 16))

    async def call(self, destination: str, path: str, interface: str, member: str, signature: str = "",
                   *values: object) -> tuple[object, ...]:
        """Calls a method and returns what it answers. BusError if it answers with an error."""
        self.serial += 1
        self.writer.write(encode(Message(CALL, self.serial, {
            PATH: path, INTERFACE: interface, MEMBER: member, DESTINATION: destination, SIGNATURE: signature}, values)))
        async with asyncio.timeout(CALL_TIMEOUT):
            await self.writer.drain()
            while True:
                reply = await self.read()
                if reply.kind == SIGNAL:
                    self.signals.append(reply)
                elif reply.fields.get(REPLY_SERIAL) == self.serial:
                    if reply.kind == ERROR:
                        raise BusError(f"{member}: {' '.join(str(value) for value in reply.values)} "
                                       f"({reply.fields.get(ERROR_NAME)})")
                    return reply.values

    async def signal(self) -> Message:
        """The next signal, waiting for it as long as it takes."""
        while not self.signals:
            message = await self.read()
            if message.kind == SIGNAL:
                self.signals.append(message)
        return self.signals.pop(0)


# ---------------------------------------------------------------- the announcement

@dataclass(frozen=True)
class Service:
    name: str
    port: int
    txt: dict[str, str]
    kind: str = SERVICE_TYPE


def bridge_service(port: int, hostname: str | None = None) -> Service:
    """What the bridge announces: where its HTTP server is, and what it speaks there."""
    host = (hostname if hostname is not None else socket.gethostname()).split(".")[0]
    name = f"Raumfeld AirPlay bridge on {host}" if host else "Raumfeld AirPlay bridge"
    while len(name.encode()) > 63:   # as long as a DNS label may be
        name = name[:-1]
    return Service(name, port, {"version": __version__, "api": "1", "path": "/api/v1"})


async def _add(bus: Bus, service: Service, name: str, group: str | None = None) -> str:
    """Publishes the service under `name` as an entry group, a new one or the one given, and
    returns the group's path."""
    if group is None:
        (path,) = await bus.call(AVAHI, "/", AVAHI + ".Server", "EntryGroupNew")
        group = str(path)
    else:
        await bus.call(AVAHI, group, AVAHI + ".EntryGroup", "Reset")
    txt = [f"{key}={value}".encode() for key, value in service.txt.items()]
    # On every interface (-1), over IPv4 and IPv6 (-1), in the default domain, for this host.
    await bus.call(AVAHI, group, AVAHI + ".EntryGroup", "AddService", "iiussssqaay",
                   -1, -1, 0, name, service.kind, "", "", service.port, txt)
    await bus.call(AVAHI, group, AVAHI + ".EntryGroup", "Commit")
    return group


async def publish(bus: Bus, service: Service) -> None:
    """Publishes the service and keeps it published: under another name if somebody else on the
    network has taken this one, and again after Avahi was restarted. Returns only by an error."""
    await bus.call(DBUS, "/org/freedesktop/DBus", DBUS, "AddMatch", "s", AVAHI_RESTARTS)
    name, attempt = service.name, 1
    group = await _add(bus, service, name)
    while True:
        signal = await bus.signal()
        if signal.member == DBUS + ".NameOwnerChanged" and signal.values[:1] == (AVAHI,):
            if len(signal.values) == 3 and signal.values[2]:
                log.info("Avahi was restarted; announcing the bridge again")
                group = await _add(bus, service, name)
        elif signal.member == AVAHI + ".EntryGroup.StateChanged" and signal.fields.get(PATH) == group:
            state = signal.values[0] if signal.values else None
            if state == ESTABLISHED:
                log.info("announced on the network as %r (%s, port %d)", name, service.kind, service.port)
            elif state == COLLISION:
                attempt += 1
                name = f"{service.name} #{attempt}"
                log.info("the name is taken on the network; announcing as %r", name)
                group = await _add(bus, service, name, group)
            elif state == FAILURE:
                raise BusError(f"Avahi couldn't publish the service: {' '.join(str(v) for v in signal.values[1:])}")


async def keep_announced(service: Service, bus_path: str = SYSTEM_BUS, retry: float = RETRY_SECONDS) -> None:
    """Announces the service for as long as this runs. A failure is logged, once, and tried again.
    Whoever starts this as a task has to hold the task: while it waits for the bus, nothing else does."""
    failed = False
    while True:
        bus: Bus | None = None
        try:
            bus = await Bus.connect(bus_path)
            await publish(bus, service)
        except (OSError, EOFError, ValueError, BusError, TimeoutError) as error:
            log.log(logging.DEBUG if failed else logging.WARNING,
                    "can't announce the bridge on the network (%s: %s); it works without, and this is tried again "
                    "every %d s", error.__class__.__name__, error, retry)
            failed = True
        finally:
            if bus:
                bus.close()
        await asyncio.sleep(retry)
