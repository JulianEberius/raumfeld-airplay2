# AirPlay to Raumfeld bridge

Makes every room of a Teufel Raumfeld system show up as an AirPlay 2 speaker. Runs on a small
Linux machine on the same network, such as a Raspberry Pi.

- One AirPlay speaker per Raumfeld room, named after the room. Rooms that are unplugged
  disappear, and come back when they are plugged in again.
- Rooms selected together on one sender are joined into a Raumfeld zone and play in sync.
- Lossless: the speakers are sent FLAC.
- Pause, play and volume work from the sender and from the keys on the speakers.
- The Raumfeld app shows the playing track's artist and title.
- Steps aside when another source, such as Spotify, takes a room.
- Can keep an archive of what plays, as tagged files, and has a small API for apps: status, and
  switching the archive's recording off and on.

How it works is described in `protocol-flow.html`.

This is a private, non-commercial project. It is not affiliated with, endorsed by or supported
by Apple or Lautsprecher Teufel; see [Licence](#licence).

## Install

Download the package for your system from the
[releases](https://github.com/JulianEberius/raumfeld-airplay2/releases) and install it:

```bash
sudo apt install ./raumfeld-airplay_*.deb
```

That is all: the bridge starts, finds the Raumfeld system on its own and offers one AirPlay
speaker per room. There are packages for Debian 13 and 12 (which Raspberry Pi OS is based on),
for arm64 (Raspberry Pi 3 and later with a 64-bit system) and amd64. The package's name says
which: `raumfeld-airplay_1.4.1+debian13_arm64.deb`.

The package brings its own copies of [shairport-sync](https://github.com/mikebrady/shairport-sync)
and [nqptp](https://github.com/mikebrady/nqptp) in `/opt/raumfeld-airplay/bin`, and runs both
itself. It doesn't touch a shairport-sync you may already have; if the machine already runs
nqptp, the bridge uses that one.

To update, install a newer package the same way. The options and what the bridge remembers
about the rooms are kept.

### From a checkout

For another system, or when working on the bridge:

```bash
sudo ./install.sh
```

```bash
./install.sh --on pi
```

This builds the package on the machine it is for (the second form: on another machine, over
ssh) and installs it. The first run builds shairport-sync and nqptp, which takes a few minutes
on a Raspberry Pi; later runs reuse them. `packaging/build-deb.sh` only builds the package,
into `dist/`.

## Options

Options are in `/etc/default/raumfeld-airplay`:

```
OPTIONS="--max-volume 70 --format flac"
```

| Option | Default | Meaning |
|---|---|---|
| `--max-volume N` | 50 | Raumfeld volume (0 to 100) at full AirPlay volume |
| `--format flac\|mp3` | flac, as installed | What the speakers are sent |
| `--host ADDRESS` | found over SSDP | The Raumfeld host's IP address |
| `--grace SECONDS` | 60 | How long a room may be missing before its AirPlay speaker is removed |
| `--head-start SECONDS` | 2 | How much of the stream the speakers are sent at once when they connect, as their buffer against short stalls. They play that much later than the sender. 0 to 8 |
| `--archive DIRECTORY` | none | Where every track heard whole is archived; see [Archive](#archive). Recording is on unless switched off over the [API](#api) |
| `--archive-format auto\|alac\|aac` | auto | What archived tracks are stored as: by what the sender sent, or always the one; see [What is stored](#what-is-stored) |
| `--store COUNTRY` | us | The country, such as `de`, whose Apple store is asked for the disc and the cover of archived tracks |
| `--port N` | 8090 | The HTTP port: the speakers' streams, the status and the [API](#api). The bridge announces itself with it |
| `--verbose` | off | Also log routine events |

`cd /opt/raumfeld-airplay && python3 -m raumfeld_airplay --help` lists all of them. After a
change:

```bash
sudo systemctl restart raumfeld-airplay
```

## Archive

With `--archive DIRECTORY` the bridge also keeps a private archive of what plays: every track
heard from start to end is written to

```
DIRECTORY/Artist/Album/NN Title.m4a
```

which the Music app on a Mac or an iPhone plays, tagged with title, artist, album, track
number, disc number, genre and composer, with the cover embedded and saved next to it as `cover.jpg`.
The Music app doesn't say which disc a song is on, so the bridge asks Apple's public catalogue,
by the song's ID; the same goes for a cover that wasn't sent.
Tracks already in the archive, as M4A (also protected M4P from old iTunes
purchases), FLAC, MP3, Opus, Ogg, AIFF or WAV, are skipped. The layout is the one
the Music app and iTunes use for their folders, so the archive can share a folder with a library
exported from them. Tracks that were skipped, seeked in or only partly heard are not kept;
pausing is fine, except from a sender of the first AirPlay. There is no archive unless the option is given.

Recording can be switched off and on while the bridge runs, over the [API](#api). Switching off
ends what is being recorded: a track that was not heard to its end leaves nothing behind.
Switching on begins with the next track. The bridge remembers the switch across restarts; it is
on until somebody switches it off.

The directory must be writable by the service's user, `raumfeld-airplay`:

```bash
sudo install -d -o raumfeld-airplay -m 2775 /srv/music-archive
```

How it finds where tracks begin: AirPlay doesn't mark that in the audio, but the sender's
now-playing record says when the current track started and how long it is. Measured on real
speakers, that start fell into the silence between tracks every time. On gapless albums a cut
can be off by up to half a second.

A sender of the first AirPlay (`Classic`) has no such record. From one the bridge archives if it
tells the song's title and its progress.

### What is stored

The file follows what the sender sent. An AirPlay sender sends either Apple Lossless (ALAC) or
AAC, which is lossy, and with AirPlay 2 it can switch between the two while it plays. The bridge
is told which, per stretch of audio, and decides for each track when it is kept:

| What arrived while the track played | Stored as |
|---|---|
| Lossless (ALAC) throughout | Apple Lossless |
| AAC, for all of it or for more than two seconds of it | AAC, 256 kbit/s |
| Lossless, but the sender says that the song itself was AAC (`daap.songformat`) | AAC, 256 kbit/s |
| Not said | Apple Lossless |

Audio that was AAC on its way has lost what AAC drops; a lossless file of it would only be
larger. Stored as AAC it goes through the codec a second time, which is one more lossy
generation, and takes about a third of the space. Both are `.m4a` files with the same tags.
`--archive-format alac` or `aac` stores everything as the one or the other; the default is
`auto`. A sender may send AAC even for music it has in lossless: the Music app on a Mac did
when it was looked at. The log says for each track what it was, as does the [API](#api):

```
archiving Pink Floyd - Wish You Were Here - Welcome to the Machine as AAC: the sender's stream was AAC/48000/F24/2
```

Lossless here means that no codec took anything away after the sender's. It does not mean the
sender's samples bit for bit: the bridge takes the audio from shairport-sync at 44.1 kHz and
16 bits, so a stream of 48 kHz or 24 bits is converted before it is recorded. And for a
streaming service, what the sender has is that service's stream, not the original recording.
Keeping copies of tracks from a subscription service may be against its terms.

## Looking at it

```bash
curl http://127.0.0.1:8090/status
```

```bash
journalctl -u raumfeld-airplay -f
```

## When the sound drops

The speakers get their sound from the Raumfeld host, which fetches the room's stream from the
bridge over one HTTP connection. A dropout is that connection ending, stalling or being made
anew. The bridge says so in its log, without `--verbose`:

```bash
journalctl -u raumfeld-airplay --since -1h | grep -E "connection|fetched|health|start:|report state"
```

**A connection ended during play** (a warning):

```
wohnzimmer: the stream's connection from 192.168.0.65 was closed by the host (EPIPE) after 1843 s and
201534112 bytes; 0.0 s of the stream (0 bytes) were waiting for it, 0 bytes on their way to the socket, it
last took data 0.09 s before; kernel 0.4 s before: 0 segments unacknowledged, 12 sent again in all (0 in the
last 10 s), round trip 2.0 ms, last answer 0.1 s before, 0 bytes unsent in the socket, the host's window
1048576 bytes, of the last 10 s busy 1.0 s, the host's window full 0.0 s, the socket's buffer full 0.0 s; the
encoder last produced 0.09 s before, audio last arrived 0.02 s before. Looks like: the host ended a connection
that was keeping up
```

- Who ended it: *closed by the host* (it closed the connection in order), *reset by the host* (it
  refused data without closing), *given up by the kernel* (nothing came back for minutes),
  *dropped by the bridge* (more than six seconds of the stream were waiting for it).
- How far behind it was: what waited in the bridge, and when it last took data.
- The kernel's statistics of the connection, read about once a second while it lives. Segments
  unacknowledged and sent again with the last answer long ago: data is being lost on the way.
  The host's window at 0 or full most of the time: the host isn't reading.
- Whether the bridge had something to send: when its encoder last produced, when audio last
  arrived from the sender.
- `Looks like` puts that together: the host ended a connection that was keeping up; data was
  getting lost on the way; the host had stopped taking data; the bridge had nothing to send.

**The host fetched the stream anew during play** (a warning): how long after its previous
connection ended, how that ended, and what the renderer said it was doing in between.

```
wohnzimmer: the host (192.168.0.65) fetched the stream anew during play, 0.3 s after its previous connection
was closed by the host; the renderer was polled as PLAYING throughout
```

Neither is said at a start or a stop that the bridge asked for. A room that is given another
source, such as Spotify, also shows as a connection closed by the host, followed by the line that
says the bridge leaves the room alone.

**A change of the renderer's state during play**, such as `speakers of wohnzimmer report state
TRANSITIONING (was PLAYING)`: the speakers are buffering.

**How a start went**, once per start: where the time between the sender beginning and the sound
went.

```
wohnzimmer: start: set out 0.2 s after the sender began; grouping the rooms took 0.8 s; waking them and
setting volumes 0.5 s; the speakers answered the request to play after 20.0 s; the host fetched the stream
0.5 s after the request, made 2 connections (one closed by the host after 0.2 s and 8192 bytes), of which the
one begun after 1.5 s stayed; the renderer reported PLAYING after 21.5 s
```

**The stream's health**, per zone: every ten minutes while it plays, and within a minute when
something is off, which the line's end names.

```
wohnzimmer: stream health, last 600 s: 1 listener, backlog up to 0.03 s, encoder gaps up to 0.11 s, gaps
between sends up to 0.12 s, 0 segments sent again, the host's answers took up to 0.04 s. All as it should be
```

The kernel's statistics are there on Linux only. If stalls are short and the connection
survives them, a larger `--head-start` gives the speakers more to bridge them with.

## API

For apps, the bridge answers JSON under `/api/v1` on its HTTP port, to anyone on the local
network, as `/status` does.

| Request | Answer |
|---|---|
| `GET /api/v1/status` | The bridge's version, its rooms and the zones it plays |
| `GET /api/v1/recording` | Whether the archive records, and the tracks the recorders hold right now |
| `PUT /api/v1/recording` with `{"enabled": false}` or `{"enabled": true}` | Switches recording, and answers as the `GET` does |

```bash
curl http://pi.local:8090/api/v1/recording
```

```json
{"available": true, "enabled": true, "directory": "/srv/music-archive", "takes": [
  {"sink": "wohnzimmer", "room": "Wohnzimmer", "artist": "Pink Floyd", "album": "Wish You Were Here",
   "title": "Shine On You Crazy Diamond (Pts. 1-5)", "state": "recording", "position": 211.5, "duration": 811.0,
   "source": "AAC/48000/F24/2", "format": "aac"}]}
```

`available` says whether the bridge runs with `--archive`, `directory` is where that points. A
take is a track as a room plays it: `recording`; `skipped`, as it is in the archive already or
another room is recording it; `missed`, as its beginning wasn't heard or it was seeked in; or
`waiting` for its audio. `position` is how far into the track it is, in seconds. `source` is
what the sender's stream was while the track's audio arrived, as shairport-sync describes it
(codec/rate/sample format/channels; several if it switched, `null` if it didn't say), and
`format` what the track will be stored as by what is known so far: `alac` or `aac`.

```bash
curl -X PUT -d '{"enabled": false}' http://pi.local:8090/api/v1/recording
```

```bash
curl http://pi.local:8090/api/v1/status
```

```json
{"version": "1.4.1", "api": 1, "rooms": [
  {"id": "wohnzimmer", "room": "Wohnzimmer", "port": 7001, "session_open": true, "playing": true,
   "sender": "192.168.0.56", "volume": 61, "yielded": false, "listeners": 1,
   "source_format": "AAC/48000/F24/2", "stream_type": "Buffered",
   "track": {"artist": "Pink Floyd", "album": "Wish You Were Here", "title": "Shine On You Crazy Diamond (Pts. 1-5)"}}],
 "zones": [{"rooms": ["wohnzimmer"], "leader": "wohnzimmer"}]}
```

`port` is the room's AirPlay port, `sender` the address of the device playing to it, `volume`
is on Raumfeld's scale of 0 to 100, and `yielded` says that the room was given another source
and is left alone. `source_format` is what the sender sends now and `stream_type` how
(`Buffered` or `Realtime` with AirPlay 2, `Classic` with the first AirPlay). `sender`, `volume`,
`track` and these two are `null` while not known.

Errors are answered as `{"error": "..."}`: 400 for a request that isn't understood, 405 for a
method a path doesn't take, 409 when recording is switched on a bridge that runs without
`--archive`.

### Finding the bridge

While it runs, the bridge announces itself on the network as a DNS-SD (Bonjour) service of type
`_rf-airplay._tcp`, named `Raumfeld AirPlay bridge on HOSTNAME`, on its HTTP port, with the TXT
records `version` (the bridge's), `api=1` and `path=/api/v1`. An app browses for that type
instead of asking for an address:

```bash
dns-sd -B _rf-airplay._tcp
```

```bash
avahi-browse -rt _rf-airplay._tcp
```

It is published through the system's Avahi, over D-Bus, and is gone when the bridge stops. If it
can't be published the bridge says so in its log and works as before.

## Remove

```bash
sudo apt remove raumfeld-airplay
```

`sudo apt purge raumfeld-airplay` also removes the options and what it remembered.

## What it needs

- Debian 12 or later, or a system based on it, with systemd. The package pulls in what it
  needs: Python, ffmpeg, Avahi and the libraries shairport-sync uses.
- The Raumfeld system on the same network.
- TCP port 8090 and, per room, one port from 7000 upward; UDP ports 319 and 320 for the clock
  that AirPlay 2 needs. Port 8090 is open to the local network without a password, as the
  speakers need it; keep it from the internet.

## Working on it

The bridge is the Python package `raumfeld_airplay`, standard library only.

```bash
python3 -m unittest discover -s tests -t .
```

```bash
mypy raumfeld_airplay tests
```

`tests/fake_raumfeld.py` stands in for a Raumfeld system, so the bridge can be tried without
real speakers; its first lines say how.

A tag like `v1.0.0` (matching `__version__`) makes GitHub build the packages and publish them as a
release; every push to `main` builds them as downloadable artifacts of the run.

Releases also carry the source code of shairport-sync and nqptp as the packages were built from
it; `packaging/source-archives.sh` writes those archives.

## Licence

Copyright (C) 2026 Julian Eberius

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, either version 3 of
the License, or (at your option) any later version. It is distributed in the hope that it will
be useful, but without any warranty; without even the implied warranty of merchantability or
fitness for a particular purpose. The licence's text is in [LICENSE](LICENSE).

The packages contain two separate programs, unmodified, which the bridge runs:

| Program | Licence | Source |
|---|---|---|
| [shairport-sync](https://github.com/mikebrady/shairport-sync) by Mike Brady and contributors, based on Shairport by James Laird | MIT, with parts under other permissive licences | tag 5.6.3 |
| [nqptp](https://github.com/mikebrady/nqptp) by Mike Brady | GNU General Public License, version 2 | tag 1.2.9 |

Their full licence texts and copyright notices are installed with the package, in
`/usr/share/doc/raumfeld-airplay/`, and their source code is attached to each release.

The bridge runs `ffmpeg` and uses Python, Avahi, D-Bus and systemd as the system provides them;
they are not part of the packages.

AirPlay is a trademark of Apple Inc. Raumfeld and Teufel are trademarks of Lautsprecher Teufel
GmbH. The names are used here only to say what the software works with.
