# LiveOSCQuery

**Your whole Ableton Live set, on any OSCQuery controller.** No mapping, no template: tracks, clips, scenes and devices appear by themselves, and what moves in Live moves on your controller.

LiveOSCQuery is a Remote Script for Ableton Live, installed in the folder `OSCQueryRemote`. An OSCQuery client finds the set automatically, reads the tree as JSON, listens for changes over WebSocket (`LISTEN`), and writes via OSC/UDP.

Written from Live's object model, with nothing taken from AbletonOSC (it uses different ports, so both can run together).

## Installation

Copy the `OSCQueryRemote/` folder into `~/Music/Ableton/User Library/Remote Scripts/`, restart Live, and go to **Settings > Link, Tempo & MIDI > Control Surface > `OSCQueryRemote`**. Live's log file (`Log.txt`) reports the ports.

- **OSCQuery HTTP + WebSocket:** TCP 9101 (the OS picks another if busy; `HOST_INFO` reports it)
- **Incoming OSC:** UDP 9100
- **Bonjour announcement** (`_oscjson._tcp`) via `dns-sd` (macOS, Windows with Bonjour) or `avahi-publish-service` (Linux). Without them, a small responder built into the script answers instead. If discovery fails, enter the address manually.
- **Mixer page** (double-click a fader for 0 dB): open `http://<computer>:9101/?UI` in a browser, on a phone too (by IP address or `.local` name).

There is nothing else to install: the script only uses Python's standard library.

## Settings

Optional. Write `OSCQueryRemote.json` in `Remote Scripts/`, **beside** the `OSCQueryRemote` folder, and restart the script. Every key may be left out; a faulty one is reported in `Log.txt` and keeps its default. If the file, `network` or `password` cannot be read, only this computer has access.

| Key | Default | Meaning |
|---|---|---|
| `name` | `"Live <computer>"` | Announced name |
| `osc_port`, `http_port` | `9100`, `9101` | 1024 to 65535 |
| `network` | `"all"` | `"local"`: this computer only, not announced |
| `password` | `""` | Asked to the other computers (see Security) |
| `trusted_addresses` | `[]` | IPv4 addresses that do not need the password, e.g. `"192.168.1.20"` |
| `allowed_origins` | `[]` | Web pages of other machines that may connect, e.g. `"http://studio.lan:8080"` |
| `echo` | `true` | `false`: a WebSocket client does not get its own writes back |
| `object_model` | `true` | Serves `/lom` |
| `persistent_ids` | `false` | Stores the IDs of `/tracks_by_id/` in the Live set, so that they survive a restart. This modifies the set |

## Tree

| Path | Contents |
|---|---|
| `/transport/` | play, stop, continue, record, tempo, position, loop and its bounds, punch, nudge, metronome, signature, quantization, groove, swing, scale, tap_tempo, undo, redo, capture_midi, cue jumps, ... |
| `/set/` | create, duplicate and delete tracks, returns and scenes |
| `/tracks/N/` | name, color, volume, `volume_db`, pan, mute, solo, arm, monitoring, crossfade_assign, meters, stop, select, `sends/K`, `sends_db/K`, `routing/`, `devices/M/`, `clips/S/`, `arrangement/A/` |
| `/tracks_by_id/ID/` | Same controls as `/tracks/N/`, addressed by a track ID |
| `/returns/N/`, `/master/` | The same mixer and devices; cue_volume, crossfader and `volume_scale` (the raw volumes of a few dB marks, to draw a fader) on the master |
| `/scenes/S/` | name, color, tempo, signature, fire, select |
| `/cues/N/` | name, time, jump |
| `/view/` | selected_track, selected_return, selected_scene, follow_song, draw_mode, select_device, `selected_device/` |
| `/lom/` | Live's own object model, for everything else |

- `devices/M/` holds `parameters/K` (raw value), `normalized/K` (0 to 1), `texts/K` (as Live displays it), `items/K` (the names of the values of a list), `automation_state/K`, the variations of a rack, and `chains/C/` with their mixer and devices, at any depth.
- `clips/S/` holds fire, stop, record (length in beats), create_midi_clip and the state of the slot. `clips/S/clip/` holds everything there is to the clip: loop, markers, launch, warp, gain, pitch, quantize, crop, delete and its notes. `arrangement/A/` holds the same.
- What your version of Live does not have is left out.

**Read on demand.** `clip`, `arrangement`, `normalized`, `texts`, `items` and `/lom` appear empty in the tree around them, to keep it light. Ask for them by their own path: `GET /tracks/0/clips/0/clip`.

**Notes.** `clip/notes` is a JSON string, `{"notes": [{"pitch": 60, "start_time": 0, "duration": 1, "velocity": 100, "mute": false, "probability": 1, "velocity_deviation": 0, "release_velocity": 64}]}`. Only the first three are required. Writing replaces every note in one undo step, or changes nothing if a note is wrong. `clip/add_note` takes pitch, start, duration, and optionally velocity and mute. Send large clips over the WebSocket: a UDP packet is too small.

**`/lom`.** `/lom/song` and `/lom/application` are browsed one level per request, from what Live's Python classes declare. A reference to another object is its address (`/lom/song/view/selected_track` reads `/lom/song/tracks/2`), and an address is what a function that takes an object expects.

Types: `f` float, `i` integer, `T` boolean, `s` string, `r` RGBA color, `N` momentary action (the server accepts a message with zero arguments, `N` or `I`). `RANGE` comes from the parameter's `min`/`max` (volume 0..1, pan -1..1, tempo 20..999). Device parameters use their raw value.

- Audio outputs expose `output_meter_left` and `output_meter_right`. Compatible tracks, returns and the master also expose `output_meter`, a peak held for one second.
- Group tracks expose a writable `folded` switch. Each child track reports its parent's session-local ID in `group_id`.
- In `/tracks_by_id/`, tracks keep their IDs until the Remote Script is restarted (see `persistent_ids`). Their paths survive renames, moves and deletion of other tracks. The `/tracks/` namespace and scene, clip and device indices follow their order in Live.
- `color` is advertised as OSC `r` and represented in JSON as `#RRGGBBAA`. Live stores RGB, so reads return alpha `FF` and writes apply only RGB. The `color_rgb` node exposes the RGB integer.
- `volume_db` goes from -70, which stands for silence, to Live's maximum.
- On MIDI tracks, write a positive length in beats to an empty slot's `create_midi_clip` node. `is_midi_clip` identifies MIDI clips.
- `devices/M/automation_state/K` reports the automation state of parameter K (0 absent, 1 active, 2 overridden). Where Live exposes it, `/transport/re_enable_automation` re-enables automation.

## OSC without WebSocket

- **Subscribe:** send `/subscribe <path> [port]` to the OSC port. The current value then each change are sent to your IP address, on that port or the one you sent from. Send it again within 60 s to keep it; `/unsubscribe <path> [port]` ends it.
- **Patterns:** OSC address patterns work for writing, e.g. `/tracks/*/mute` or `/tracks/{0,3}/arm`.

## How It Works

- **Single thread:** Everything runs on Live's main thread, the only one that may use its API, from a 15 ms timer. If the timer is unavailable, from `update_display()` every 100 ms.
- **Short ticks:** Large answers and large `LISTEN` commands are cut into slices. Following a hundred thousand values at once still causes pauses of some tenths of a second, spent in Python's garbage collector: listen to what you need.
- **Live's listeners** are added for what clients follow, and removed after the last client leaves. Properties without a listener are polled.
- **Dynamic tree updates:** Only what changed is rebuilt. Clients receive `PATH_ADDED`, `PATH_REMOVED`, and `PATH_CHANGED` when an address leads to another object (a moved track).

## Security

- **Web pages:** On HTTP and WebSocket, a request is answered if its `Origin` is absent (a native client), this computer, or in `allowed_origins`; and if its `Host` is an IP address, a name of this computer, or the host of an allowed origin. Anything else gets a 403, with a line in `Log.txt`. A client that reaches Live by another DNS name needs `"http://<that name>"` in `allowed_origins`.
- **Without a password**, any program on the network can control the set, and delete tracks. Set one, use a trusted network, or `"network": "local"`.
- **With a password**, this computer and `trusted_addresses` connect as before. Others must send it as HTTP Basic, with any user name: a browser asks for it. Ten wrong ones block an address for a minute.
- **OSC over UDP cannot carry a password.** It is accepted from this computer, from `trusted_addresses`, and from a computer that has a WebSocket open with the password. An OSCQuery client that does not know about passwords needs its address in `trusted_addresses`.
- **Limits:** nothing is encrypted, and a UDP sender can forge its address. The password keeps people out on a shared network, not someone who listens to it.

## Tests

```bash
python3 -I tests/test_all.py
python3 -I tests/test_features.py
```

Both use a mock Live and real sockets.

With the pxs-core checkout beside this repository, the shared wire-format and OSCQuery compatibility tests run with Python alone.

```sh
python3 -I tests/test_compatibility.py ../pxs-core/test/golden/vectors.tsv
```

## Remaining validation

The tests run against a mock. To be checked in Live 11 and Live 12:

- The timer, the listeners, the notes, the dB conversion, the rack chains, the routings and `/lom`.
- The built-in mDNS responder on Windows without Bonjour.

Automation envelope editing and raw MIDI remain to be implemented.
