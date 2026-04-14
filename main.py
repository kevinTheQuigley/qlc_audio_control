"""Entry point for qlc-audio-control."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Dict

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
        print()
        qlc_client.stop_all_scenes([int(v) for v in config["scenes"].values()])
        qlc_client.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
