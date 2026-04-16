"""Entry point for qlc-audio-control."""

from __future__ import annotations

import csv
import logging
import os
import sys
from pathlib import Path
from typing import Dict, List

import yaml

from audio_analysis import AudioAnalyser
from qlc_client import QLCClient
from scene_controller import SceneController


CONFIG_PATH = Path("config.yaml")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def warn_if_pythonpath() -> None:
    """PYTHONPATH can prepend another Python's site-packages and break venv imports."""
    raw = os.environ.get("PYTHONPATH")
    if not raw or not str(raw).strip():
        return
    logger = logging.getLogger(__name__)
    preview = str(raw).strip()
    if len(preview) > 120:
        preview = preview[:117] + "..."
    logger.warning(
        "PYTHONPATH is set (%s). That path is searched before your venv and can "
        "cause missing modules (e.g. multidict) or wrong package versions. "
        "For this project, unset it for the session: in PowerShell run "
        "$env:PYTHONPATH = $null",
        preview,
    )


def load_config(path: Path) -> Dict:
    with path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def save_config(path: Path, config: Dict) -> None:
    with path.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(config, handle, sort_keys=False)


def resolve_audio_device(config: Dict, analyser: AudioAnalyser) -> None:
    logger = logging.getLogger(__name__)
    audio_cfg = config["audio"]
    if audio_cfg.get("device") is not None:
        return

    devices = analyser.get_available_devices()
    if not devices:
        raise RuntimeError("No input audio devices found.")

    logger.info("No audio device configured. Available input devices:")
    for idx, name in devices:
        logger.info("  [%s] %s", idx, name)

    user_input = input("Select input device index or exact name: ").strip()
    if user_input == "":
        raise RuntimeError("No device selected.")

    if user_input.isdigit():
        selected = int(user_input)
    else:
        selected = user_input

    audio_cfg["device"] = selected
    save_config(CONFIG_PATH, config)
    logger.info("Saved audio.device=%r to %s", selected, CONFIG_PATH)


AUDIODUD_PATH = Path("audiodud.csv")


def load_dud_devices() -> List[str]:
    """Return lowercased device-name substrings that should never be selected."""
    if not AUDIODUD_PATH.is_file():
        return []
    duds: List[str] = []
    with AUDIODUD_PATH.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        for i, row in enumerate(reader):
            if i == 0:
                continue  # skip header row
            if row and row[0].strip():
                duds.append(row[0].strip().lower())
    return duds


def is_dud_device(dev_name: str, duds: List[str]) -> bool:
    """Return True if dev_name contains any dud substring (case-insensitive)."""
    lower = dev_name.lower()
    return any(dud in lower for dud in duds)


def _resolve_device_name(current_device: object, available: List[tuple]) -> str:
    """Return the string name for a device specified by index or name."""
    if isinstance(current_device, str):
        return current_device
    for idx, name in available:
        if idx == current_device:
            return name
    return ""


def find_active_audio_device(
    config: Dict, analyser: AudioAnalyser, probe_seconds: float = 1.5
) -> None:
    """Switch away from silent or dud devices to the first input device with signal."""
    logger = logging.getLogger(__name__)
    rms_threshold = 1e-4  # float32 audio; below this is treated as digital silence
    duds = load_dud_devices()
    if duds:
        logger.info("Dud device list: %s", duds)

    current_device = analyser.device
    available = analyser.get_available_devices()
    current_name = _resolve_device_name(current_device, available)

    # Check the dud list before spending time probing the device.
    if current_name and is_dud_device(current_name, duds):
        logger.warning(
            "Configured device %r (%r) is on the dud list. Scanning for alternative...",
            current_device,
            current_name,
        )
    else:
        rms = analyser.measure_rms(probe_seconds)
        logger.info("Audio device %r: RMS=%.6f", current_device, rms)
        if rms >= rms_threshold:
            return  # current device is live and not a dud
        logger.warning(
            "Audio device %r appears silent (RMS=%.6f). Scanning for an active device...",
            current_device,
            rms,
        )

    for dev_idx, dev_name in available:
        # Skip the device we already assessed.
        already_tried = (
            (isinstance(current_device, int) and dev_idx == current_device)
            or (isinstance(current_device, str) and dev_name == current_device)
        )
        if already_tried:
            continue

        if is_dud_device(dev_name, duds):
            logger.info("Skipping dud device [%s] %s", dev_idx, dev_name)
            continue

        logger.info("Probing device [%s] %s ...", dev_idx, dev_name)
        analyser.device = dev_idx
        rms = analyser.measure_rms(probe_seconds)
        logger.info("  RMS=%.6f", rms)

        if rms >= rms_threshold:
            logger.info(
                "Switched to active audio device: [%s] %s", dev_idx, dev_name
            )
            config["audio"]["device"] = dev_idx
            save_config(CONFIG_PATH, config)
            return

    # Nothing found — restore original and warn; the user may need to intervene.
    analyser.device = current_device
    logger.warning(
        "No audio device with signal found. Continuing with %r. "
        "Check that audio is playing and the correct device is connected.",
        current_device,
    )


def print_visual_input_banner(config: Dict) -> None:
    """Print which audio capture device is selected (shown as Visual Input)."""
    import sounddevice as sd

    dev = config["audio"].get("device")
    line: str
    if dev is None:
        line = "Visual Input = (not configured)"
    else:
        try:
            info = sd.query_devices(dev, "input")
        except Exception as exc:  # pylint: disable=broad-except
            line = f"Visual Input = {dev!r} (could not query: {exc})"
        else:
            name = str(info.get("name", "?"))
            if isinstance(dev, int):
                idx: object = dev
            else:
                idx = dev
                devices = sd.query_devices()
                for i, d in enumerate(devices):
                    if (
                        int(d.get("max_input_channels", 0)) > 0
                        and str(d.get("name", "")) == name
                    ):
                        idx = i
                        break
            line = f"Visual Input = {idx} [{name}]"

    print("=========================")
    print(line)
    print("=========================")


def print_functions(qlc_client: QLCClient) -> None:
    logger = logging.getLogger(__name__)
    # QLC+ may need a moment after socket connect before returning functions.
    functions = qlc_client.get_functions_with_retry(attempts=6, delay_seconds=0.8)
    if not functions:
        logger.warning("No functions returned from QLC+ API.")
        return
    logger.info("QLC+ functions (id, name):")
    for func_id, name in functions:
        logger.info("  %s - %s", func_id, name or "<unnamed>")


def main() -> int:
    setup_logging()
    logger = logging.getLogger(__name__)
    warn_if_pythonpath()

    try:
        config = load_config(CONFIG_PATH)
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Failed to load %s: %s", CONFIG_PATH, exc)
        return 1

    analyser = AudioAnalyser(config)
    try:
        resolve_audio_device(config, analyser)
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Audio device setup failed: %s", exc)
        return 1

    find_active_audio_device(config, analyser)
    print_visual_input_banner(config)

    qlc_cfg = config["qlc"]
    qlc_client = QLCClient(qlc_cfg["host"], int(qlc_cfg["port"]))
    connected = qlc_client.connect()
    if not connected:
        logger.warning(
            "Could not connect to QLC+ at ws://%s:%s/qlcplusWS. "
            "Check that QLC+ is running and Web API is enabled.",
            qlc_cfg["host"],
            qlc_cfg["port"],
        )
    else:
        print_functions(qlc_client)

    scene_controller = SceneController(qlc_client, config)

    viz_stop = None
    viz_cfg = config.get("visualizer") or {}
    if viz_cfg.get("enabled", True):
        _viz_host = str(viz_cfg.get("host", "127.0.0.1"))
        _viz_port = int(viz_cfg.get("port", 8765))
        try:
            from visualizer_server import start_visualizer_server_thread

            _, viz_stop = start_visualizer_server_thread(
                scene_controller.get_visualizer_snapshot,
                scene_controller.submit_visualizer_command,
                _viz_host,
                _viz_port,
            )
            logger.info(
                "Visualizer enabled at http://%s:%s/ (WebSocket /ws)",
                _viz_host,
                _viz_port,
            )
        except ImportError as exc:
            req = Path(__file__).resolve().parent / "requirements.txt"
            logger.warning(
                "Visualizer disabled (%s). Install deps for this interpreter: "
                "%s -m pip install -r %s",
                exc,
                sys.executable,
                req,
            )
        except OSError as exc:
            logger.warning(
                "Visualizer could not listen on %s:%s — %s",
                _viz_host,
                _viz_port,
                exc,
            )

    if config["thresholds"].get("auto_calibrate", True):
        try:
            baselines = analyser.calibrate(duration_seconds=8)
            for band_name, stats in baselines.items():
                logger.info(
                    "Baseline %-8s mean=%.6f std=%.6f",
                    band_name,
                    stats["mean"],
                    stats["std"],
                )
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Skipping calibration due to error: %s", exc)

    def on_analysis(result: Dict) -> None:
        scene_controller.on_analysis(result)
        current_scene = (scene_controller.current_scene or "none").upper()
        status_line = (
            f"\rBPM: {result['bpm']:.1f} | "
            f"Bass: {result['bands']['bass']:.2f} | "
            f"Scene: {current_scene} | "
            f"Beats: {result['beat_count']}"
        )
        print(status_line, end="", flush=True)

    try:
        analyser.start(on_analysis)
    except KeyboardInterrupt:
        logger.info("Interrupted by user, shutting down...")
    except Exception as exc:  # pylint: disable=broad-except
        logger.error("Fatal runtime error: %s", exc)
        return 1
    finally:
        analyser.stop()
        if viz_stop is not None:
            viz_stop.set()
        print()
        all_scene_ids: list[int] = []
        for v in config["scenes"].values():
            if isinstance(v, list):
                all_scene_ids.extend(int(x) for x in v)
            else:
                all_scene_ids.append(int(v))
        qlc_client.stop_all_scenes(all_scene_ids)
        qlc_client.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
