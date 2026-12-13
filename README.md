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
which: `raumfeld-airplay_1.0.0+debian13_arm64.deb`.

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
| `--lead SECONDS` | 1 | How long before it is due the bridge gets the audio from shairport-sync |
| `--in-step` | off | Play in step with other AirPlay 2 speakers; see [In step](#in-step) |
| `--startup SECONDS` | 0.6 | With `--in-step`: how long the speakers take to start playing a stream |
| `--sound-delay SECONDS` | 0 | With `--in-step`: what is left over, measured with a microphone |
| `--hold-quiet` | off | With `--in-step`: keep the rooms turned down after a start until it is made up |
| `--host ADDRESS` | found over SSDP | The Raumfeld host's IP address |
| `--grace SECONDS` | 60 | How long a room may be missing before its AirPlay speaker is removed |
| `--archive DIRECTORY` | off | Archive every track heard whole; see [Archive](#archive) |
| `--verbose` | off | Also log routine events |

`cd /opt/raumfeld-airplay && python3 -m raumfeld_airplay --help` lists all of them. After a
change:

```bash
sudo systemctl restart raumfeld-airplay
```

## In step

Rooms selected together play in sync among themselves: Raumfeld sees to that. Selected together
with other AirPlay 2 speakers, such as a HomePod or a soundbar, they don't: an AirPlay sender has
every speaker play at the same moment by telling each one when its audio is due, and the Raumfeld
speakers know nothing of that time. They play what they are sent as soon as they can. Without
`--in-step` they are sent the stream from the last two seconds that arrived, and play about half
a second to a second later than the others; after a skip in the track, later still.

With `--in-step` a speaker is sent the stream from the audio that will be due when it has started
up: `--startup` seconds after it asks for the stream at first, then what the speakers of that zone
took the last times (two rooms together took more than twice as long as one). Speakers don't take
the same time every time, so for the next six seconds the bridge reads their position counter,
which tells when they began to play, and leaves out or puts in what they were late or early by; a
short jolt may be heard. From then on it keeps the stream where it was, and every two minutes it
reads the counter again: the speakers' clock and the sender's don't run quite alike, and what the
speakers drift by is made up as well. When the stream runs off the sender's timing, as after a
skip, the speakers are started afresh: there is a gap of about a second, then they are in step
again. So are speakers that took so long to start, as when a room joined the zone, that they are
more than a second off.

What the counter can't tell is how long after it starts the speakers sound, compared with the other
speakers. That is `--sound-delay`: larger makes the Raumfeld speakers play earlier. It depends on the
speakers on both sides, and is measured once with a microphone; see [Measuring](#measuring).

```
OPTIONS="--format flac --in-step --lead 2.5"
```

It needs the FLAC stream, where a speaker can be started at any frame, and a lead well longer
than the start-up time: the speakers are started with the difference, `--lead` minus `--startup`
seconds of audio, which is what tides them over a hiccup in the network. With a longer lead the
bridge gets the audio that much earlier; the sender keeps it in step all the same.

## Measuring

`tools/measure_offset.py` measures with a microphone how far apart a Raumfeld room and the other
AirPlay speakers play. Play something on both, put a laptop where its microphone hears both, and
run on it:

```bash
python3 -m pip install numpy sounddevice    # and ffmpeg
python3 tools/measure_offset.py wohnzimmer --bridge raspberrypi --ssh pi@raspberrypi --runs 4
```

The room is its id in `curl http://raspberrypi:8090/status`. It takes half a minute a run: first
the room is turned down, so that the others are heard alone, then its stream is played 150 ms
later, which tells the speakers apart. Afterwards both are as before; with `--runs` the speakers
are started afresh between runs. The recording stays in memory. At the end it says by how much to
raise or lower `--sound-delay`.

It uses the bridge's stream (`/stream/<room>.flac?tap=1` listens in without the speakers noticing)
and three handles that answer only on the bridge's own machine, hence `--ssh`: `/quiet?sink=<room>&on=1`
or `0`, `/nudge?sink=<room>&ms=<N>`, which plays the stream N ms later (earlier if negative), and
`/again?sink=<room>`, which starts the speakers afresh.

On one system, a Teufel One M and a Samsung soundbar, four starts measured 0 to 16 ms apart with
`--in-step --lead 2.5 --startup 0.5 --sound-delay -0.07`; without `--in-step` it was about 0.5 s.

## Archive

With `--archive DIRECTORY` the bridge also keeps a private archive of what plays: every track
heard from start to end is written to

```
DIRECTORY/Artist/Album/NN Title.m4a
```

as Apple Lossless (ALAC), which the Music app on a Mac or an iPhone plays, tagged with title,
artist, album, track number, genre and composer, with the cover embedded and saved next to it
as `cover.jpg`. Tracks already in the archive, as M4A (also protected M4P from old iTunes
purchases), FLAC, MP3, Opus, Ogg, AIFF or WAV, are skipped. The layout is the one
the Music app and iTunes use for their folders, so the archive can share a folder with a library
exported from them. Tracks that were skipped, seeked in or only partly heard are not kept;
pausing is fine. Off unless the option is given.

The directory must be writable by the service's user, `raumfeld-airplay`:

```bash
sudo install -d -o raumfeld-airplay -m 2775 /srv/music-archive
```

How it finds where tracks begin: AirPlay doesn't mark that in the audio, but the sender's
now-playing record says when the current track started and how long it is. Measured on real
speakers, that start fell into the silence between tracks every time. On gapless albums a cut
can be off by up to half a second.

The files hold exactly the audio that arrived, without a further loss. For a streaming service
that is its compressed stream, decoded, so they are not lossless copies of the original
recording. Keeping copies of tracks from a subscription service may be against its terms.

## Looking at it

```bash
curl http://127.0.0.1:8090/status
```

```bash
journalctl -u raumfeld-airplay -f
```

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
  that AirPlay 2 needs.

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
