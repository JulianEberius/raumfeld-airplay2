# SPDX-License-Identifier: GPL-3.0-or-later
"""Command line: python3 -m raumfeld_airplay"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import os

from . import __version__, archive, streaming
from .bridge import Bridge, Settings


def bundled(home: str, program: str, otherwise: str) -> str:
    """The copy of `program` that is installed with the bridge, if there is one."""
    path = os.path.join(home, "bin", program)
    return path if os.access(path, os.X_OK) else otherwise


def head_start(text: str) -> float:
    """The --head-start option's value: seconds, within what a listener can be given at once."""
    try:
        seconds = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not 0 <= seconds <= streaming.MAX_HEAD_START:
        raise argparse.ArgumentTypeError(f"must be from 0 to {streaming.MAX_HEAD_START:g} seconds")
    return seconds


def parse(arguments: list[str] | None = None) -> tuple[Settings, bool]:
    home = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    defaults = Settings(hook_dir=home, shairport=bundled(home, "shairport-sync", Settings.shairport),
                        nqptp=bundled(home, "nqptp", Settings.nqptp))
    parser = argparse.ArgumentParser(prog="raumfeld_airplay",
                                     description="AirPlay to Raumfeld bridge: one AirPlay speaker per Raumfeld room.")
    add = parser.add_argument
    add("--run-dir", default=defaults.run_dir, help="where the sinks' FIFOs and configurations live")
    add("--state-dir", default=defaults.state_dir, help="where the host's address and the rooms' identities are kept")
    add("--hook-dir", default=defaults.hook_dir, help="where event-hook and volume-hook are")
    add("--shairport", default=defaults.shairport, help="the shairport-sync to run")
    add("--nqptp", default=defaults.nqptp,
        help="the nqptp to run; empty to run none, on a machine that runs its own")
    add("--port", type=int, default=defaults.port,
        help="HTTP port the speakers fetch the streams from; the API is there too")
    add("--airplay-port", type=int, default=defaults.airplay_port, help="port of the first room's AirPlay speaker")
    add("--first-offset", type=int, default=defaults.first_offset, help="first AirPlay device ID offset to hand out")
    add("--host", default=defaults.host, help="the Raumfeld host's IP; found over SSDP if empty")
    add("--no-search", action="store_true", help="never search the network for the host (for tests)")
    add("--max-volume", type=int, default=defaults.max_volume, help="Raumfeld volume (0-100) at full AirPlay volume")
    add("--pause-after", type=float, default=defaults.pause_after,
        help="seconds without audio, once it was flowing, before the speakers are stopped")
    add("--idle-timeout", type=float, default=defaults.idle_timeout,
        help="seconds a new session may stay silent before the speakers are stopped again")
    add("--grace", type=float, default=defaults.grace,
        help="seconds a room may be missing before its AirPlay speaker is removed")
    add("--discover-interval", type=float, default=defaults.discover_interval, help="seconds between looks at the rooms")
    add("--title", default=defaults.title, help="what the speakers show as playing")
    add("--format", default=defaults.format, choices=sorted(streaming.FORMATS), help="what the speakers are sent")
    add("--head-start", type=head_start, default=defaults.head_start, metavar="SECONDS",
        help="how much of the stream a speaker is sent at once when it connects, as a buffer against stalls; "
             f"the speakers play that much later (0 to {streaming.MAX_HEAD_START:g})")
    add("--archive", default=defaults.archive, metavar="DIRECTORY",
        help="archive every track heard whole as DIRECTORY/artist/album/NN title.m4a, skipping those there already; "
             "recording can then be switched off and on over the API")
    add("--archive-format", default=defaults.archive_format, choices=archive.ARCHIVE_FORMATS,
        help="what archived tracks are stored as: Apple Lossless, AAC, or (auto) by what the sender sent: "
             "AAC if that was lossy, Apple Lossless otherwise")
    add("--store", default=defaults.store, metavar="COUNTRY",
        help="the country, such as de, whose Apple store is asked for the disc and the cover of archived tracks")
    parser.add_argument("--version", action="version", version=__version__)
    add("--verbose", action="store_true",
        help="also log routine events: sender reports, volume steps, listeners, audio statistics")
    values = vars(parser.parse_args(arguments))
    verbose = bool(values.pop("verbose"))
    names = {field.name for field in dataclasses.fields(Settings)}
    return Settings(**{name: value for name, value in values.items() if name in names}), verbose


def main() -> None:
    settings, verbose = parse()
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(message)s")
    logging.getLogger("asyncio").setLevel(logging.INFO)
    asyncio.run(Bridge(settings).run())


if __name__ == "__main__":
    main()
