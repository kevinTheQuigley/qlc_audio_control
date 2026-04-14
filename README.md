# qlc-audio-control

`qlc-audio-control` listens to live audio input, detects tempo and band energy, and maps those signals to QLC+ scenes through the QLC+ WebSocket API.

## What it does

- Captures realtime audio using `sounddevice`
- Estimates BPM and beat events using `aubio`
- Computes normalised energy in sub-bass, bass, mids, and highs via FFT
- Switches between ambient/build/drop scenes based on bass intensity
- Triggers a strobe scene every N beats during drops
- Keeps running if QLC+ disconnects, and retries connection automatically

## Prerequisites

- Python 3.10+
- QLC+ running with Web API enabled:
  - Open QLC+
  - Go to **Settings -> Web API**
  - Enable Web API and set port to `9999`
- Scenes created in your QLC+ workspace

### Python version notes (Windows)

- Use Python 3.11 for best `aubio` compatibility on Windows.
- `aubio` needs Visual Studio C++ Build Tools and must be installed from a VS developer shell (`VsDevCmd`).
- The app still has an energy-based fallback beat detector if `aubio` is unavailable.

## Audio loopback setup

### macOS (BlackHole + rekordbox)

1. Install [BlackHole](https://existential.audio/blackhole/).
2. In macOS Audio MIDI Setup, create a Multi-Output Device if needed.
3. Set rekordbox master output to BlackHole device.
4. In `config.yaml`, set `audio.device` to the BlackHole input name or index.

### Windows (Stereo Mix)

1. Open Sound Control Panel -> Recording tab.
2. Enable **Stereo Mix** (if available).
3. Set it as input for this app (`audio.device` in `config.yaml`).
4. If Stereo Mix is unavailable, install a loopback device (for example VB-CABLE).

## Scene IDs in QLC+

- Open [http://localhost:9999](http://localhost:9999) while QLC+ is running.
- Locate your functions/scenes and note their IDs.
- Put those values in `config.yaml` under `scenes`.
- On startup, the app also requests `getFunctions` and prints available functions.

## Install and run

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

Windows users (recommended for `aubio`):

```powershell
.\scripts\setup_windows_aubio.ps1
```

This script creates `.venv311` (if needed), initializes MSVC via `VsDevCmd`, installs requirements, and verifies `aubio`.

## Calibration and thresholds

- With `thresholds.auto_calibrate: true`, startup listens for 8 seconds.
- The app stores per-band baseline mean/std in memory and normalises energies to `0.0-1.0`.
- Tune these values in `config.yaml`:
  - `thresholds.drop` (higher = harder to enter drop)
  - `thresholds.build` (mid-level energy)
  - `scene_change_cooldown` (longer = less flicker)

Tip: start with defaults, run music through your system, then raise/lower thresholds until switching feels musical.

## Config reference

`config.yaml` contains:

- `qlc.host`, `qlc.port`: QLC+ Web API endpoint
- `audio.device`: `null` to prompt/select on startup, or device index/name
- `audio.samplerate`, `audio.hop_size`, `audio.channels`: input stream settings
- `bands`: frequency band ranges in Hz
- `thresholds`: normalised energy thresholds and auto-calibration toggle
- `scene_change_cooldown`: minimum seconds between scene changes
- `phrase_sync.beats_per_bar`: meter for phrase locking (usually `4`)
- `phrase_sync.bars_per_phrase`: scene changes quantized to phrase length (for example `16`)
- `phrase_sync.big_change_delta`: bass jump required to re-anchor phrase start
- `phrase_sync.reanchor_lockout_beats`: lockout window before another phrase re-anchor
- `scenes`: QLC+ scene IDs for `ambient`, `build`, `drop`, `strobe`
- `strobe.enabled`, `strobe.every_n_beats`: beat-synced strobe behavior

## Notes

- If QLC+ is unavailable, audio analysis still runs and reconnection is attempted every 5s.
- Press `Ctrl+C` to stop; the app will stop known scenes and close the WebSocket cleanly.
