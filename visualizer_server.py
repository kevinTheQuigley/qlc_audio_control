"""Local HTTP + WebSocket server for the realtime visualizer dashboard."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

from aiohttp import WSMsgType, web

LOGGER = logging.getLogger(__name__)

VISUALIZER_ROOT = Path(__file__).resolve().parent / "web" / "visualizer"


def start_visualizer_server_thread(
    get_snapshot: Callable[[], Dict[str, Any]],
    submit_command: Callable[[Dict[str, Any]], None],
    host: str,
    port: int,
) -> Tuple[threading.Thread, threading.Event]:
    """Run aiohttp in a daemon thread. Signal stop with the returned Event."""

    stop = threading.Event()

    def runner() -> None:
        try:
            asyncio.run(
                _run_server_until_stopped(get_snapshot, submit_command, host, port, stop)
            )
        except OSError as exc:
            LOGGER.error("Visualizer server failed to bind %s:%s: %s", host, port, exc)

    thread = threading.Thread(target=runner, name="visualizer-server", daemon=True)
    thread.start()
    return thread, stop


def _make_app(
    get_snapshot: Callable[[], Dict[str, Any]],
    submit_command: Callable[[Dict[str, Any]], None],
    stop: threading.Event,
) -> web.Application:
    app = web.Application()
    app["get_snapshot"] = get_snapshot
    app["submit_command"] = submit_command
    app["stop"] = stop
    app["websockets"] = set()

    async def index(_request: web.Request) -> web.StreamResponse:
        path = VISUALIZER_ROOT / "index.html"
        if not path.is_file():
            return web.Response(
                status=500,
                text="Visualizer UI missing. Expected index.html under web/visualizer/.",
            )
        return web.FileResponse(path)

    async def websocket_handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        request.app["websockets"].add(ws)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        if isinstance(data, dict):
                            if data.get("type") == "reanchor":
                                LOGGER.info(
                                    "Visualizer WS: received re-anchor from browser %s",
                                    data,
                                )
                            request.app["submit_command"](data)
                    except json.JSONDecodeError:
                        pass
                elif msg.type == WSMsgType.BINARY:
                    try:
                        data = json.loads(msg.data.decode("utf-8"))
                        if isinstance(data, dict):
                            if data.get("type") == "reanchor":
                                LOGGER.info(
                                    "Visualizer WS: received re-anchor from browser %s",
                                    data,
                                )
                            request.app["submit_command"](data)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        pass
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
        finally:
            request.app["websockets"].discard(ws)
        return ws

    app.router.add_get("/", index)
    app.router.add_get("/ws", websocket_handler)
    if VISUALIZER_ROOT.is_dir():
        app.router.add_static("/static/", path=str(VISUALIZER_ROOT), name="static")

    return app


async def _broadcast_loop(app: web.Application) -> None:
    get_snapshot = app["get_snapshot"]
    stop: threading.Event = app["stop"]
    while not stop.is_set():
        snap = get_snapshot()
        try:
            payload = json.dumps(snap)
        except (TypeError, ValueError):
            payload = "{}"
        stale = []
        for ws in list(app["websockets"]):
            if ws.closed:
                stale.append(ws)
                continue
            try:
                await ws.send_str(payload)
            except (ConnectionResetError, ConnectionError, TypeError):
                stale.append(ws)
        for ws in stale:
            app["websockets"].discard(ws)
        await asyncio.sleep(0.05)


async def _run_server_until_stopped(
    get_snapshot: Callable[[], Dict[str, Any]],
    submit_command: Callable[[Dict[str, Any]], None],
    host: str,
    port: int,
    stop: threading.Event,
) -> None:
    app = _make_app(get_snapshot, submit_command, stop)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port, backlog=128)
    try:
        await site.start()
    except OSError:
        await runner.cleanup()
        raise
    LOGGER.info("Visualizer UI: http://%s:%s/", host, port)

    broadcast = asyncio.create_task(_broadcast_loop(app))
    try:
        while not stop.is_set():
            await asyncio.sleep(0.2)
    finally:
        broadcast.cancel()
        try:
            await broadcast
        except asyncio.CancelledError:
            pass
        await runner.cleanup()
