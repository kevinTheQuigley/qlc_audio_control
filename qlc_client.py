"""QLC+ WebSocket client with automatic reconnection."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import List, Optional, Tuple

import websocket


LOGGER = logging.getLogger(__name__)


class QLCClient:
    """Communicates with QLC+ Web API through its WebSocket endpoint."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.url = f"ws://{host}:{port}/qlcplusWS"
        self._ws: Optional[websocket.WebSocket] = None
        self._connected = False
        self._lock = threading.Lock()
        self._closing = False
        self._reconnect_thread: Optional[threading.Thread] = None

    def connect(self) -> bool:
        """Ensure a WebSocket connection exists and start reconnect loop."""
        self._closing = False
        connected = self._connect_once()
        if self._reconnect_thread is None or not self._reconnect_thread.is_alive():
            self._reconnect_thread = threading.Thread(
                target=self._reconnect_loop,
                name="qlc-reconnect",
                daemon=True,
            )
            self._reconnect_thread.start()
        return connected

    def _connect_once(self) -> bool:
        with self._lock:
            if self._connected and self._ws is not None:
                return True
            try:
                ws = websocket.create_connection(self.url, timeout=3)
                self._ws = ws
                self._connected = True
                LOGGER.info("Connected to QLC+ WebSocket at %s", self.url)
                return True
            except Exception as exc:  # pylint: disable=broad-except
                self._ws = None
                self._connected = False
                LOGGER.warning("QLC+ connection failed: %s", exc)
                return False

    def _reconnect_loop(self) -> None:
        while not self._closing:
            if not self.is_connected():
                self._connect_once()
            time.sleep(5)

    def is_connected(self) -> bool:
        return self._connected and self._ws is not None

    def _send(self, message: str) -> bool:
        with self._lock:
            if not self.is_connected():
                return False
            try:
                assert self._ws is not None
                self._ws.send(message)
                return True
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Failed to send to QLC+ (%s): %s", message, exc)
                self._connected = False
                try:
                    self._ws.close()
                except Exception:  # pylint: disable=broad-except
                    pass
                self._ws = None
                return False

    def trigger_scene(self, scene_id: int) -> bool:
        return self._send(f"QLC+API|setFunctionStatus|{scene_id}|1")

    def stop_scene(self, scene_id: int) -> bool:
        return self._send(f"QLC+API|setFunctionStatus|{scene_id}|0")

    def stop_all_scenes(self, scene_ids: List[int]) -> None:
        for scene_id in scene_ids:
            self.stop_scene(scene_id)

    def get_functions(self) -> List[Tuple[int, str]]:
        """Fetch available QLC+ functions for scene-id discovery."""
        # QLC4 uses getFunctionsList. Keep getFunctions fallback for compatibility.
        payloads = ("QLC+API|getFunctionsList", "QLC+API|getFunctions")
        for payload in payloads:
            functions = self._request_functions(payload)
            if functions:
                return functions
        return []

    def _request_functions(self, payload: str) -> List[Tuple[int, str]]:
        with self._lock:
            if not self.is_connected():
                LOGGER.warning("Cannot fetch functions, QLC+ is disconnected.")
                return []
            assert self._ws is not None
            try:
                self._ws.send(payload)
                self._ws.settimeout(0.75)
                responses: List[str] = []
                started = time.time()
                while time.time() - started < 2.5:
                    try:
                        frame = str(self._ws.recv())
                        responses.append(frame)
                        # Temporary debug: inspect raw QLC+ getFunctions payloads.
                        LOGGER.info("Raw %s frame: %s", payload, frame[:1000])
                    except websocket.WebSocketTimeoutException:
                        # Short timeout means no more frames available for this request.
                        break
            except Exception as exc:  # pylint: disable=broad-except
                LOGGER.warning("Failed to fetch QLC+ functions via %s: %s", payload, exc)
                self._connected = False
                return []
            finally:
                try:
                    self._ws.settimeout(3)
                except Exception:  # pylint: disable=broad-except
                    pass
        if not responses:
            LOGGER.info("Raw %s frame: <none>", payload)
            return []
        return self._parse_functions_response("\n".join(responses))

    def get_functions_with_retry(
        self, attempts: int = 5, delay_seconds: float = 0.7
    ) -> List[Tuple[int, str]]:
        """Retry getFunctions to tolerate QLC+ startup timing."""
        for attempt in range(1, attempts + 1):
            functions = self.get_functions()
            if functions:
                if attempt > 1:
                    LOGGER.info("getFunctions succeeded on retry %s/%s", attempt, attempts)
                return functions
            LOGGER.debug("getFunctions returned no data on attempt %s/%s", attempt, attempts)
            time.sleep(delay_seconds)
        return []

    @staticmethod
    def _parse_functions_response(payload: str) -> List[Tuple[int, str]]:
        """Parse broad QLC+ getFunctions response variants into id/name tuples."""
        items: List[Tuple[int, str]] = []

        # XML-ish formats seen in some QLC+ builds.
        xml_matches = re.findall(
            r'<Function[^>]*\bid="(\d+)"[^>]*(?:name="([^"]*)")?[^>]*>',
            payload,
            flags=re.IGNORECASE,
        )
        for func_id, func_name in xml_matches:
            items.append((int(func_id), func_name or ""))

        chunks = [chunk for chunk in payload.split("|") if chunk]
        for idx, token in enumerate(chunks):
            if token.isdigit():
                name = ""
                if idx + 1 < len(chunks) and not chunks[idx + 1].isdigit():
                    name = chunks[idx + 1].strip()
                items.append((int(token), name))
        # Remove duplicates while preserving order.
        seen = set()
        unique = []
        for item in items:
            if item[0] in seen:
                continue
            seen.add(item[0])
            unique.append(item)
        return unique

    def close(self) -> None:
        self._closing = True
        with self._lock:
            if self._ws is not None:
                try:
                    self._ws.close()
                except Exception:  # pylint: disable=broad-except
                    pass
            self._ws = None
            self._connected = False
