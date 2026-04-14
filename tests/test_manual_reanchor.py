"""Smoke tests for manual re-anchor (no audio device, mocked QLC+)."""

from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import yaml

from scene_controller import SceneController

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


def _config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


class TestManualReanchor(unittest.TestCase):
    def test_drain_reanchor_switches_scene_and_qlc(self) -> None:
        cfg = _config()
        qlc = MagicMock()
        qlc.trigger_scene.return_value = True
        qlc.stop_scene.return_value = True
        sc = SceneController(qlc, cfg)
        sc.submit_visualizer_command(
            {"type": "reanchor", "scene": "drop", "switch_scene": True}
        )
        sc._drain_visualizer_commands(42, time.time())
        self.assertEqual(sc.current_scene, "drop")
        drop_id = int(cfg["scenes"]["drop"])
        ids = [c.args[0] for c in qlc.trigger_scene.call_args_list]
        self.assertIn(drop_id, ids)

    def test_get_visualizer_snapshot_drains_without_prior_on_analysis(self) -> None:
        cfg = _config()
        qlc = MagicMock()
        qlc.trigger_scene.return_value = True
        qlc.stop_scene.return_value = True
        sc = SceneController(qlc, cfg)
        self.assertFalse(sc._viz_snapshot)
        sc.submit_visualizer_command(
            {"type": "reanchor", "scene": "build", "switch_scene": True}
        )
        snap = sc.get_visualizer_snapshot()
        self.assertEqual(snap.get("current_scene"), "build")
        self.assertTrue(snap.get("scenes"))
        self.assertIn("phrase_scenes", snap)
        self.assertEqual(sc.current_scene, "build")


if __name__ == "__main__":
    unittest.main()
