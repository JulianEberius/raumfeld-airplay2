# SPDX-License-Identifier: GPL-3.0-or-later
"""Announcing the bridge: D-Bus messages as the Pi's bus and Avahi sent and took them, and the
publishing against a stand-in for the two."""

import asyncio
import gc
import os
import tempfile
import unittest
from unittest import mock

from raumfeld_airplay import __version__, announce
from raumfeld_airplay.announce import (CALL, DESTINATION, ERROR, ERROR_NAME, INTERFACE, MEMBER, PATH, REPLY_SERIAL,
                                       RETURN, SENDER, SIGNAL, SIGNATURE, Message, Service)
from raumfeld_airplay.bridge import Bridge, Settings

# On the Pi (Debian 13, Avahi 0.8) on 2026-12-29: the call that published a service, which Avahi
# took and a Mac then found; Avahi's answer to EntryGroupNew; its report that the group is established.
ADD_SERVICE = bytes.fromhex(
    "6c0100018c000000040000009900000001016f00140000002f436c69656e74342f456e74727947726f7570310000000002017300200000"
    "006f72672e667265656465736b746f702e41766168692e456e74727947726f75700000000000000000030173000a000000416464536572"
    "7669636500000000000006017300150000006f72672e667265656465736b746f702e4176616869000000080167000b6969757373737371"
    "6161790000000000000000ffffffffffffffff000000001d0000005261756d66656c6420416972506c6179206272696467652074726961"
    "6c000000100000005f72662d616972706c61792e5f7463700000000000000000000000000000000000009a1f300000000d000000766572"
    "73696f6e3d312e322e30000000050000006170693d310000000c000000706174683d2f6170692f7631")
GROUP_REPLY = bytes.fromhex(
    "6c02010119000000cd0000002d00000006017300070000003a312e3536303300050175000300000008016700016f000007017300040000"
    "003a312e3300000000140000002f436c69656e74342f456e74727947726f75703100")
ESTABLISHED = bytes.fromhex(
    "6c04010126000000d10000008d00000001016f00140000002f436c69656e74342f456e74727947726f7570310000000002017300200000"
    "006f72672e667265656465736b746f702e41766168692e456e74727947726f75700000000000000000030173000c000000537461746543"
    "68616e67656400000000080167000269730006017300070000003a312e353630330007017300040000003a312e3300000000020000001d"
    "0000006f72672e667265656465736b746f702e41766168692e5375636365737300")

TRIAL = Service("Raumfeld AirPlay bridge trial", 8090, {"version": "1.2.0", "api": "1", "path": "/api/v1"})


class Wire(unittest.TestCase):
    def test_a_call_is_written_as_avahi_took_it(self) -> None:
        txt = [b"version=1.2.0", b"api=1", b"path=/api/v1"]
        call = Message(CALL, 4, {PATH: "/Client4/EntryGroup1", INTERFACE: "org.freedesktop.Avahi.EntryGroup",
                                 MEMBER: "AddService", DESTINATION: "org.freedesktop.Avahi", SIGNATURE: "iiussssqaay"},
                       (-1, -1, 0, TRIAL.name, "_rf-airplay._tcp", "", "", 8090, txt))
        self.assertEqual(announce.encode(call), ADD_SERVICE)

    def test_a_reply_is_read(self) -> None:
        reply = announce.decode(GROUP_REPLY)
        self.assertEqual((reply.kind, reply.serial, reply.fields[REPLY_SERIAL], reply.fields[SENDER]),
                         (RETURN, 205, 3, ":1.3"))
        self.assertEqual(reply.values, ("/Client4/EntryGroup1",))

    def test_a_signal_is_read(self) -> None:
        signal = announce.decode(ESTABLISHED)
        self.assertEqual((signal.kind, signal.member, signal.fields[PATH]),
                         (SIGNAL, "org.freedesktop.Avahi.EntryGroup.StateChanged", "/Client4/EntryGroup1"))
        self.assertEqual(signal.values, (announce.ESTABLISHED, "org.freedesktop.Avahi.Success"))

    def test_a_message_s_length_is_known_from_its_beginning(self) -> None:
        for message in (ADD_SERVICE, GROUP_REPLY, ESTABLISHED):
            self.assertEqual(announce.message_length(message[:16]), len(message))

    def test_what_is_not_a_message_is_an_error_not_a_crash(self) -> None:
        for data in (b"HTTP/1.1 400 Bad Request", GROUP_REPLY[:40], ESTABLISHED[:-20]):
            with self.assertRaises(ValueError, msg=repr(data)):
                announce.decode(data)

    def test_values_of_a_type_it_does_not_read_end_the_body(self) -> None:
        call = announce.decode(ADD_SERVICE)
        self.assertEqual(call.values, (-1, -1, 0, TRIAL.name, "_rf-airplay._tcp", "", "", 8090))


class WhatIsAnnounced(unittest.TestCase):
    def test_the_bridge_s_service(self) -> None:
        service = announce.bridge_service(8091, "pi.local")
        self.assertEqual((service.name, service.kind, service.port), ("Raumfeld AirPlay bridge on pi", "_rf-airplay._tcp", 8091))
        self.assertEqual(service.txt, {"version": __version__, "api": "1", "path": "/api/v1"})
        self.assertLessEqual(len(service.kind.split(".")[0].lstrip("_")), 15, "DNS-SD's limit for a service name")

    def test_a_long_host_name_still_makes_a_name_that_fits(self) -> None:
        name = announce.bridge_service(8090, "wohnzimmerschrank-hinten-links-" + "ü" * 20).name
        self.assertLessEqual(len(name.encode()), 63)
        self.assertTrue(name.startswith("Raumfeld AirPlay bridge on wohnzimmerschrank-hinten-links-ü"))
        name.encode().decode()   # cut between characters, not inside one


class FakeBus:
    """Stands in for the system bus with Avahi on it: answers calls and notes them."""

    def __init__(self, directory: str) -> None:
        self.path = os.path.join(directory, "bus")
        self.calls: list[Message] = []
        self.connections = 0
        self.closed = 0               # how many of them have ended
        self.refuse = ""              # the member to answer with an error
        self.after_commit: list[int] = []   # the entry group states to report after each Commit, in turn
        self.writer: asyncio.StreamWriter | None = None
        self.serial = 100

    async def start(self) -> asyncio.Server:
        return await asyncio.start_unix_server(self.serve, self.path)

    def send(self, kind: int, fields: dict[int, object], *values: object) -> None:
        assert self.writer
        self.serial += 1
        self.writer.write(announce.encode(Message(kind, self.serial, fields, values)))

    def state_changed(self, state: int) -> None:
        self.send(SIGNAL, {PATH: "/Client1/EntryGroup1", INTERFACE: "org.freedesktop.Avahi.EntryGroup",
                           MEMBER: "StateChanged", SIGNATURE: "is"}, state, "org.freedesktop.Avahi.Success")

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self.writer = writer
        try:
            assert (await reader.readline()).startswith(b"\0AUTH EXTERNAL ")
            writer.write(b"OK 1234deadbeef\r\n")
            assert await reader.readline() == b"BEGIN\r\n"
            while True:
                beginning = await reader.readexactly(16)
                call = announce.decode(beginning + await reader.readexactly(announce.message_length(beginning) - 16))
                self.calls.append(call)
                member = call.fields[MEMBER]
                if member == self.refuse:
                    self.send(ERROR, {REPLY_SERIAL: call.serial, ERROR_NAME: "org.freedesktop.Avahi.NotPermittedError",
                                      SIGNATURE: "s"}, "Not permitted")
                elif member == "EntryGroupNew":
                    self.send(RETURN, {REPLY_SERIAL: call.serial, SIGNATURE: "o"}, "/Client1/EntryGroup1")
                else:
                    self.send(RETURN, {REPLY_SERIAL: call.serial})
                if member == "Commit" and self.after_commit:
                    self.state_changed(self.after_commit.pop(0))
        except asyncio.IncompleteReadError:
            pass
        finally:
            self.closed += 1
            writer.close()

    def members(self) -> list[object]:
        return [call.fields[MEMBER] for call in self.calls]

    def names(self) -> list[object]:
        return [call.values[3] for call in self.calls if call.fields[MEMBER] == "AddService"]


class Publishing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bus = FakeBus(directory.name)
        self.server = await self.bus.start()

    async def asyncTearDown(self) -> None:
        self.server.close()

    async def announced(self, until: int, retry: float = 60.0) -> None:
        """Runs the announcing until the stand-in has taken `until` calls, then ends it as the bridge's end does."""
        task = asyncio.ensure_future(announce.keep_announced(TRIAL, self.bus.path, retry))
        async with asyncio.timeout(5):
            while len(self.bus.calls) < until:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)
        self.assertFalse(task.done(), "it goes on whatever happens")
        task.cancel()

    async def test_the_service_is_published_on_one_connection_that_stays(self) -> None:
        self.bus.after_commit = [announce.ESTABLISHED]
        with self.assertLogs("raumfeld-airplay", "INFO") as logged:
            await self.announced(5)
        self.assertEqual(self.bus.members(), ["Hello", "AddMatch", "EntryGroupNew", "AddService", "Commit"])
        self.assertEqual(self.bus.calls[3].values, (-1, -1, 0, TRIAL.name, "_rf-airplay._tcp", "", "", 8090))
        self.assertEqual(self.bus.connections, 1)
        self.assertIn("announced on the network as 'Raumfeld AirPlay bridge trial'", logged.output[0])

    async def test_a_name_that_is_taken_is_given_up_for_another(self) -> None:
        self.bus.after_commit = [announce.COLLISION, announce.COLLISION, announce.ESTABLISHED]
        with self.assertLogs("raumfeld-airplay", "INFO"):
            await self.announced(11)
        self.assertEqual(self.bus.members()[5:], ["Reset", "AddService", "Commit"] * 2)
        self.assertEqual(self.bus.names(), [TRIAL.name, TRIAL.name + " #2", TRIAL.name + " #3"])

    async def test_it_is_published_again_when_avahi_comes_back(self) -> None:
        with self.assertLogs("raumfeld-airplay", "INFO"):
            task = asyncio.ensure_future(self.announced(8))
            while len(self.bus.calls) < 5:
                await asyncio.sleep(0.01)
            name_owner_changed: dict[int, object] = {PATH: "/org/freedesktop/DBus", INTERFACE: "org.freedesktop.DBus",
                                                     MEMBER: "NameOwnerChanged", SIGNATURE: "sss"}
            self.bus.send(SIGNAL, name_owner_changed, "org.freedesktop.Avahi", ":1.3", "")   # stopped: nothing to do
            self.bus.send(SIGNAL, name_owner_changed, "org.freedesktop.Avahi", "", ":1.90")
            await task
        self.assertEqual(self.bus.members()[5:], ["EntryGroupNew", "AddService", "Commit"])

    async def test_a_refusal_is_logged_once_and_tried_again(self) -> None:
        self.bus.refuse = "AddService"
        with self.assertLogs("raumfeld-airplay", "DEBUG") as logged:
            await self.announced(12, retry=0.01)
        self.assertGreaterEqual(self.bus.connections, 3)
        warnings = [record for record in logged.records if record.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Not permitted (org.freedesktop.Avahi.NotPermittedError)", warnings[0].getMessage())

    async def test_no_bus_at_all_is_only_logged(self) -> None:
        with self.assertLogs("raumfeld-airplay", "WARNING") as logged:
            task = asyncio.ensure_future(announce.keep_announced(TRIAL, self.bus.path + "-missing", 0.01))
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            task.cancel()
        self.assertEqual(len(logged.output), 1)
        self.assertIn("can't announce the bridge on the network", logged.output[0])


class WhileTheBridgeRuns(unittest.IsolatedAsyncioTestCase):
    """The announcement lasts as long as the bridge. On the Pi it was gone within seconds: the
    bridge started the announcing as a task and held it nowhere, and Python collects a task that
    waits for something only the task itself holds, as this one does between Avahi's signals."""

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.bus = FakeBus(directory.name)
        self.server = await self.bus.start()
        self.bridge = Bridge(Settings(run_dir=directory.name, state_dir=directory.name, port=0, no_search=True))

    async def asyncTearDown(self) -> None:
        self.server.close()

    async def calls(self, count: int) -> None:
        async with asyncio.timeout(5):
            while len(self.bus.calls) < count:
                await asyncio.sleep(0.01)

    async def test_the_announcement_outlives_a_garbage_collection(self) -> None:
        keep_announced = announce.keep_announced

        def announced(service: Service) -> object:   # on the stand-in for the bus, not the system's
            return keep_announced(service, self.bus.path)

        with mock.patch.object(announce, "keep_announced", announced), \
                mock.patch.object(self.bridge, "connect", side_effect=RuntimeError("no Raumfeld host here")), \
                self.assertLogs("raumfeld-airplay", "INFO"):
            running = asyncio.ensure_future(self.bridge.run())
            await self.calls(5)                       # published: from here on it waits for what Avahi says
            gc.collect()
            await asyncio.sleep(0.05)
            self.assertEqual((self.bus.connections, self.bus.closed), (1, 0), "the connection to the bus is kept")
            self.bus.state_changed(announce.COLLISION)   # and what Avahi says is still heard
            await self.calls(8)
            self.assertEqual(self.bus.members()[5:], ["Reset", "AddService", "Commit"])
            self.assertEqual([task.done() for task in self.bridge.background], [False] * 3,
                             "announcing, looking for rooms and watching the speakers all go on")
            running.cancel()
            await asyncio.sleep(0.05)
        self.assertEqual((self.bus.closed, self.bridge.background), (1, set()), "and all of it ends with the bridge")


if __name__ == "__main__":
    unittest.main()
