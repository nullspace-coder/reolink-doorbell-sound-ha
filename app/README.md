# Doorbell Sounds 2

Change the button sound of a **Reolink Video Doorbell WiFi (D340W)** running the **verified-audio 7106
firmware**, from the command line, a web page, Home Assistant (MQTT), or a seasonal schedule.

This is a Linux-first rewrite of the Windows app *DoorbellSounds 1.1.0*. The doorbell protocol, the audio
format and the safety checks were recovered from that app and kept byte-for-byte compatible. The
encoder, XML bodies, frames and capability checks were tested against the original's own functions.

> Unofficial. Not made, endorsed or supported by Reolink. Use at your own risk.

## Safety model (unchanged from the original)

* **Approved firmware only.** Before any change, the tool reads the slot back (command 410) and requires an
  authenticated `D340W-VERIFIED-AUDIO` v2 capability marker whose `build_id` is on the allowlist
  (`src/doorbellsounds/data/approved_v2_builds.json`, plus an optional local file). Stock firmware, or
  anything unexpected, is refused and nothing is uploaded.
* **Back up → upload → read back → compare SHA-256 → only then select.** If the bytes differ, the selection
  is never changed. After selecting, the configuration is read back and compared too.
* **No silent retries or rollbacks.** A failure stops the operation and keeps the backup and a protocol log
  (`responses.json`, no credentials or audio) for diagnosis.
* **Local only.** It talks only to the doorbell's private (RFC1918) address on TCP 9000. Public addresses are refused.
* One operation per doorbell at a time, enforced across processes (CLI and service can run together).

## Install

### Home Assistant add-on

```bash
scripts/build_ha_addon.sh        # creates dist/doorbell_sounds
```
Copy `dist/doorbell_sounds` to `/addons/` on the HA host (Samba or SSH add-on). Then go to
**Settings → Add-ons → Add-on store → ⋮ → Check for updates** and install **Doorbell Sounds** from *Local add-ons*.
Enter the doorbell IP, username and password in **Configuration**, start it, and open it from the sidebar
(it uses ingress, so it's never exposed on the LAN). If the Mosquitto add-on is installed, MQTT discovery
is set up automatically.

### Any Linux host (venv)

```bash
python3 -m venv ~/.venvs/doorbell && ~/.venvs/doorbell/bin/pip install ./doorbell-sounds
~/.venvs/doorbell/bin/doorbell-sounds --help
```
FFmpeg comes bundled through `imageio-ffmpeg`, so no system FFmpeg is needed. For text to speech, install
`espeak-ng`, or Piper plus a voice model. `reolink_aio` is pinned to **0.21.18**, because the protocol needs
its private internals. Other versions are refused unless `allow_untested_reolink_aio: true`.

### Docker

```bash
cd deploy && docker compose up -d --build    # host networking; config in ./config, data in ./data
```
To run as a service without Docker, see `deploy/doorbell-sounds.service` (systemd).

## Quick start (CLI)

```bash
doorbell-sounds doorbell add front --host 192.168.1.50 --username admin --store-password
doorbell-sounds compat                      # "Verified-audio firmware found, build …"
doorbell-sounds check                       # what the button plays now (read-only)

doorbell-sounds send ~/sounds/wolf.mp3 --name "Wolf howl" --start 1.5 --normalize loudness --eq doorbell
doorbell-sounds send "Wolf howl" --dry-run  # connect + verify firmware, change nothing
doorbell-sounds builtin                     # back to the firmware chime (nothing uploaded)
doorbell-sounds undo                        # multi-step; `redo` goes forward again
doorbell-sounds history
doorbell-sounds backups list && doorbell-sounds backups restore 20261206T210157.123456Z
```
Add `--json` to any command for machine-readable output. Use `-d NAME` when several doorbells are configured.
Exit codes: 0 ok, 1 error, 2 blocked by the firmware/verification checks.

### Library, conversion and TTS

```bash
doorbell-sounds library add chime.flac --name "Westminster" --tags classic,christmas --fade-out 0.5
doorbell-sounds library list [--tag christmas]
doorbell-sounds library preview "Westminster" -o check.wav   # exactly what the doorbell will play
doorbell-sounds library reprocess "Westminster" --normalize peak --eq bright   # from the stored source
doorbell-sounds library export backup.zip   /   library import backup.zip
doorbell-sounds convert song.mp3 -o song.adpcm --preview song-doorbell.wav    # offline, no library
doorbell-sounds tts "Package for the Smiths" --name "Package" --send
```

**Sound shaping** (CLI flags, also in the web UI): `--start`, `--duration` (≤10 s), `--fade-in`,
`--fade-out` (default 0.2 s, as in the original), `--gain`, `--normalize peak|loudness`, `--target-peak`,
`--target-lufs`, `--eq doorbell|voice|bright`, `--highpass`, `--lowpass`, `--compress`, `--trim-silence`,
and `--filter` for extra FFmpeg audio filters (filters that read files or URLs are blocked). With the
defaults, the result matches the original app. The `doorbell` EQ cuts lows that a small speaker can't
reproduce, which gives a louder, cleaner chime.

Accepted inputs: MP3, WAV, FLAC, OGG/Opus, M4A/MP4/AAC, AIFF, WebM/MKA, WMA, AMR, and raw `.adpcm`. The container is forced by file extension, so playlist-style formats can't make FFmpeg read other files.

## Web UI

`doorbell-sounds serve` (or the add-on/container) serves http://127.0.0.1:8099/. The page has:

* the active sound with SHA-256, Check, Firmware check, Built-in chime, Undo/Redo (each showing what it would restore), and a dry-run switch;
* add a sound by drag and drop with the shaping controls, plus **Preview on doorbell audio**, which plays the ADPCM decoded back, not the source file;
* text to speech with preview;
* the library with waveforms, play, send, rename/tag, download `.adpcm`, delete, and export/import;
* a schedule editor with "what would change now?" and run-now;
* history, and backups with play and restore.

To reach it from other machines, set `web.host: 0.0.0.0` and a `web.token`, then open
`http://host:8099/?token=…` once (an HttpOnly cookie remembers it). State-changing requests need the
`X-Requested-With: doorbell-sounds` header, which the page sends.

## Home Assistant via MQTT

With `mqtt.enabled: true` (automatic in the add-on), each doorbell becomes a device with:

| Entity | What it does |
|---|---|
| `select` **Sound** | Library sounds plus "Built-in chime". Choosing one runs the full verified send |
| `sensor` **Active sound** | Last verified readback. Attributes include SHA-256, build ID and check time |
| `sensor` **Last result** | `ok` / `error` / `dry-run`, with details as attributes |
| `binary_sensor` **Busy** | On while an upload is in progress |
| `button` **Check / Undo / Redo** | |
| `switch` **Schedule**, `button` **Run schedule now** | Service-wide |

There is also a JSON command topic: `doorbell_sounds/<doorbell>/command`, for example
`{"action": "send", "sound": "Soft chime", "dry_run": false}`. Actions: `send`, `builtin`, `check`,
`undo`, `redo`, `compatibility`. See `examples/homeassistant-automations.yaml`.

## Schedule

Rules live in the config (`schedule:`) or in the web editor. See `examples/config.yaml`:

```yaml
schedule:
  default: null              # or "builtin" / a sound name when no rule matches
  rules:
    - {name: Halloween, dates: "10-15..11-01", tag: halloween, pick: daily, priority: 10}
    - {name: Quiet nights, time: "21:00..07:00", weekdays: [mon,tue,wed,thu,fri], sound: "Soft chime"}
```
Dates and times may wrap (e.g. `12-20..01-02`, `21:00..07:00`). `pick` is `daily` (a different sound
each day), `random` or `sequential`. The highest `priority` wins.

The scheduler acts only on **transitions**: when a rule starts or ends, or a daily rotation moves on. It
won't undo a manual change in between. Every scheduled change goes through the same verified flow and
shows up in the history, so it can be undone.

## Differences from the original

* **Passwords can be stored** (`password`, `password_file` or `password_env`) so a headless service can
  run. The original only accepted them interactively. Keep the config at `chmod 600`. The tool warns otherwise.
* Hostnames are accepted if they resolve to a private address.
* The original's manual "V1 operator-asserted" mode isn't included: uploads require the approved V2 marker.
* Undo is multi-step with redo, rather than one step. The original's "Undo pressed again = redo" is replaced by explicit Redo.

## Files

```
~/.config/doorbell-sounds/config.yaml
~/.local/share/doorbell-sounds/
  library/<id>/{sound.adpcm, meta.json, source.*}
  doorbells/<name>/backups/<UTC stamp>/{config.xml, slot.adpcm, slot.json, interface.json, responses.json, after-*.{json,xml}}
  doorbells/<name>/{history.json, state.json}
```

## Development

```bash
pip install -e ".[test]" && pytest
```
The tests include a frame-level simulation of the verified firmware (`tests/fake_doorbell.py`). It covers
the refusal paths (unapproved build, stock firmware, corrupted readback, command errors), undo/redo,
retention, the scheduler, the web API, MQTT handling and the CLI.

Protocol notes: commands 261 (import + 4 KiB `binaryData` chunks), 262 (save), 410 (export stream),
789/790 (get/set `DoorbellAudioCfg`). Frames use magic `0x0abcdef0`, class `0x6414` and a 24-byte header. Audio
is raw IMA ADPCM, 16 kHz mono, high nibble first, predictor/index starting at 0, at most 80,000 bytes (10 s).
