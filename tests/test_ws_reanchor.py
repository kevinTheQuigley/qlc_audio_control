"""Integration: WebSocket re-anchor reaches SceneController (mock QLC+)."""

from __future__ import annotations

import json
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import yaml

from scene_controller import SceneController
from visualizer_server import start_visualizer_server_thread

try:
    import websocket as ws_client
except ImportError:  # pragma: no cover
    ws_client = None

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


@unittest.skipIf(ws_client is None, "websocket-client not installed")
class TestWsReanchor(unittest.TestCase):
    def test_ws_reanchor_drains_to_scene_switch(self) -> None:
        with CONFIG_PATH.open(encoding="utf-8") as handle:
            cfg = yaml.safe_load(handle)
        qlc = MagicMock()
        qlc.trigger_scene.return_value = True
        qlc.stop_scene.return_value = True
        sc = SceneController(qlc, cfg)

        host, port = "127.0.0.1", 18776
        _, stop_evt = start_visualizer_server_thread(
            sc.get_visualizer_snapshot,
            sc.submit_visualizer_command,
            host,
            port,
        )
        try:
            deadline = time.monotonic() + 5.0
            conn = None
            while time.monotonic() < deadline:
                try:
                    conn = ws_client.create_connection(
                        f"ws://{host}:{port}/ws", timeout=2
                    )
                    break
                except OSError:
                    time.sleep(0.05)
            self.assertIsNotNone(conn, "could not connect to visualizer WS")
            assert conn is not None
            conn.send(
                json.dumps(
                    {
                        "type": "reanchor",
                        "scene": "drop",
                        "switch_scene": True,
                    }
                )
            )
            time.sleep(0.3)
            conn.close(timeout=1)
            self.assertEqual(sc.current_scene, "drop")
        finally:
            stop_evt.set()


if __name__ == "__main__":
    unittest.main()
