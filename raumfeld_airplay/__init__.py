# SPDX-License-Identifier: GPL-3.0-or-later
"""AirPlay to Raumfeld bridge: one AirPlay 2 speaker per Raumfeld room.

    model      the decision rules, free of I/O
    bridge     the asyncio program that applies them
    raumfeld   the Raumfeld host: rooms and zones
    upnp       UPnP AV: playing a stream on a renderer
    shairport  shairport-sync: configuration, metadata feed, remote control
    streaming  PCM to FLAC or MP3 over HTTP
    diagnostics  what is said when the sound drops
    store      what is kept between runs
    archive    complete tracks as tagged files, if asked for
    api        the JSON API: reading requests, wording answers
    announce   making the bridge findable on the network, through Avahi
"""

__version__ = "1.2.0"
