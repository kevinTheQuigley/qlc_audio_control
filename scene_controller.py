"""Scene selection logic driven by audio analysis."""

from __future__ import annotations

import logging
import queue
import random
import threading
import time
from typing import Any, Dict, List, Optional

from qlc_client import QLCClient


LOGGER = logging.getLogger(__name__)


class SceneController:
    """Maps audio energy + beats to QLC+ scene triggers."""

    def __init__(self, qlc_client: QLCClient, config: Dict) -> None:
        self.qlc_client = qlc_client
        self.config = config
        self.current_scene: Optional[str] = None
        self._current_scene_id: Optional[int] = None
        self.last_change_time = 0.0
        self.last_result: Dict = {}
        self._last_bass_energy = 0.0
        self._pending_scene = "ambient"

        self.thresholds = config["thresholds"]

        # Parse scenes config: extract zero scene and build variant lists per type.
        scenes_cfg = config["scenes"]
        self._zero_scene_id: int = int(scenes_cfg.get("zero", 0))
        self.scenes: Dict[str, List[int]] = {
            name: ([int(x) for x in ids] if isinstance(ids, list) else [int(ids)])
            for name, ids in scenes_cfg.items()
            if name != "zero"
        }

        self.cooldown = float(config.get("scene_change_cooldown", 2.0))
        drop_flash_cfg = config.get("drop_flash", {})
        self._drop_flash_hold = float(drop_flash_cfg.get("hold_seconds", 0.1))

        self.phrase_cfg = config.get("phrase_sync", {})
        self.beats_per_bar = max(1, int(self.phrase_cfg.get("beats_per_bar", 4)))
        self.bars_per_phrase = max(1, int(self.phrase_cfg.get("bars_per_phrase", 16)))
        self.phrase_beats = self.beats_per_bar * self.bars_per_phrase
        self.big_change_delta = float(self.phrase_cfg.get("big_change_delta", 0.20))
        self.reanchor_lockout_beats = max(
            1, int(self.phrase_cfg.get("reanchor_lockout_beats", 64))
        )
        self.automatic_reanchor = bool(
            self.phrase_cfg.get("automatic_reanchor", True)
        )
        self.phrase_start_beat = 0
        self.next_allowed_automatic_reanchor_beat = 0
        self._last_logged_phrase_start = -1
        self._drop_flash_offset: float = 0.0  # seconds; negative = anticipate next beat
        self._current_bpm: float = 0.0

        self._scene_priority = {"ambient": 0, "build": 1, "drop": 2, "random": 3}
        self._phrase_scene_votes = {"ambient": 0, "build": 0, "drop": 0}
        self._viz_command_queue: queue.SimpleQueue[Dict[str, Any]] = queue.SimpleQueue()
        self._viz_snapshot: Dict[str, Any] = {}
        self._allow_phrase_votes = bool(self.automatic_reanchor)
        self._last_absolute_beat = 0
        self._viz_cmd_lock = threading.Lock()

    def on_analysis(self, result: Dict) -> None:
        self.last_result = result
        bass_energy = float(result["bands"]["bass"])
        now = time.time()
        absolute_beat_count = int(result.get("beat_count", 0))
        self._last_absolute_beat = absolute_beat_count
        is_beat = bool(result.get("is_beat", False))

        self._current_bpm = float(result.get("bpm", 0.0))

        self._drain_visualizer_commands(absolute_beat_count, now)

        pick_energy = self._scene_pick_energy(result)
        target_scene_name = self._pick_scene(pick_energy)
        if self._allow_phrase_votes:
            self._accumulate_phrase_votes(target_scene_name, is_beat)

        if is_beat:
            if self.automatic_reanchor:
                self._automatic_reanchor_phrase(absolute_beat_count, bass_energy)
            if self._is_phrase_boundary(absolute_beat_count):
                self._pending_scene = self._select_phrase_scene()
                LOGGER.info(
                    "Phrase boundary at beat %s. Pending scene=%s, current scene=%s",
                    absolute_beat_count,
                    self._pending_scene,
                    self.current_scene,
                )
                if now - self.last_change_time >= self.cooldown:
                    if self._pending_scene != self.current_scene:
                        self._switch_scene(self._pending_scene, now)
                self._pending_scene = self.current_scene or "ambient"
                self._reset_phrase_votes()

        phrase_beat = max(0, absolute_beat_count - self.phrase_start_beat)
        result["beat_count"] = phrase_beat

        self._maybe_flash_drop_on_beat(is_beat)
        self._last_bass_energy = bass_energy

        self._viz_snapshot = self._build_visualizer_snapshot(
            result, absolute_beat_count, phrase_beat, is_beat
        )

    def get_visualizer_snapshot(self) -> Dict[str, Any]:
        self._drain_visualizer_commands(self._last_absolute_beat, time.time())
        if self._viz_snapshot:
            out = dict(self._viz_snapshot)
        else:
            dummy = {"bands": {}, "bpm": 0.0, "is_beat": False}
            phrase_beat = max(0, self._last_absolute_beat - self.phrase_start_beat)
            out = self._build_visualizer_snapshot(
                dummy, self._last_absolute_beat, phrase_beat, False
            )
        out["current_scene"] = self.current_scene
        out["pending_scene"] = self._pending_scene
        return out

    def submit_visualizer_command(self, command: Dict[str, Any]) -> None:
        if command.get("type") == "reanchor":
            LOGGER.info(
                "Re-anchor (UI): queued scene=%r switch_scene=%s",
                command.get("scene"),
                command.get("switch_scene", True),
            )
        self._viz_command_queue.put(command)

    def _drain_visualizer_commands(self, absolute_beat: int, now: float) -> None:
        with self._viz_cmd_lock:
            batch: list[Dict[str, Any]] = []
            while True:
                try:
                    batch.append(self._viz_command_queue.get_nowait())
                except queue.Empty:
                    break
        for cmd in batch:
            typ = cmd.get("type")
            if typ == "drop_flash_offset":
                raw = float(cmd.get("offset", 0.0))
                self._drop_flash_offset = max(-0.6, min(0.6, raw))
                LOGGER.info("Drop flash offset set to %.2fs", self._drop_flash_offset)
            elif typ == "phrase_settings":
                self._apply_phrase_settings(cmd)
            elif typ == "reanchor":
                LOGGER.info(
                    "Re-anchor (UI): applying scene=%r switch_scene=%s "
                    "(absolute_beat=%s)",
                    cmd.get("scene"),
                    cmd.get("switch_scene", True),
                    absolute_beat,
                )
                self._manual_reanchor(
                    str(cmd.get("scene", "ambient")),
                    bool(cmd.get("switch_scene", True)),
                    absolute_beat,
                    now,
                )

    def _apply_phrase_settings(self, cmd: Dict[str, Any]) -> None:
        if "automatic_reanchor" in cmd:
            self.automatic_reanchor = bool(cmd["automatic_reanchor"])
            if self.automatic_reanchor:
                self._allow_phrase_votes = True
            elif self.phrase_start_beat == 0:
                self._allow_phrase_votes = False
            LOGGER.info("automatic_reanchor set to %s", self.automatic_reanchor)
        if "reanchor_lockout_beats" in cmd:
            self.reanchor_lockout_beats = max(1, int(cmd["reanchor_lockout_beats"]))
            LOGGER.info(
                "reanchor_lockout_beats set to %s", self.reanchor_lockout_beats
            )

    def _manual_reanchor(
        self,
        scene_name: str,
        switch_scene: bool,
        absolute_beat: int,
        now: float,
    ) -> None:
        """User-triggered phrase anchor: no lockout; does not affect automatic re-anchor timing."""
        if scene_name not in self.scenes:
            LOGGER.warning("Manual re-anchor: unknown scene %r", scene_name)
            return

        self._apply_manual_phrase_anchor(absolute_beat)

        if scene_name in self._scene_priority:
            self._pending_scene = scene_name

        if not switch_scene:
            LOGGER.info(
                "Manual re-anchor at beat %s (scene=%s, no switch).",
                absolute_beat,
                scene_name,
            )
            return

        if scene_name in self._scene_priority:
            self._switch_scene(scene_name, now)
            LOGGER.info(
                "Manual re-anchor at beat %s — phrase=1, scene %s.",
                absolute_beat,
                scene_name,
            )

    def _apply_manual_phrase_anchor(self, absolute_beat: int) -> None:
        """Reset phrase grid for manual control only (phrase beat 1 on this absolute beat)."""
        self._allow_phrase_votes = True
        self.phrase_start_beat = max(0, absolute_beat - 1)
        self._reset_phrase_votes()

    def _build_visualizer_snapshot(
        self,
        result: Dict,
        beat_absolute: int,
        phrase_beat: int,
        is_beat: bool,
    ) -> Dict[str, Any]:
        bands = result.get("bands") or {}
        if self.phrase_start_beat:
            phrase_mod = (beat_absolute - self.phrase_start_beat) % self.phrase_beats
        else:
            phrase_mod = 0
        return {
            "scenes": {name: ids for name, ids in self.scenes.items()},
            "phrase_scenes": list(self._scene_priority.keys()),
            "current_scene": self.current_scene,
            "current_scene_id": self._current_scene_id,
            "pending_scene": self._pending_scene,
            "bands": dict(bands),
            "bpm": float(result.get("bpm", 0.0)),
            "is_beat": is_beat,
            "beat_phrase": int(phrase_beat),
            "beat_absolute": int(beat_absolute),
            "phrase_beats": self.phrase_beats,
            "phrase_position": int(phrase_mod),
            "votes": dict(self._phrase_scene_votes),
            "thresholds": {
                "ambient": float(self.thresholds.get("ambient", 0.0)),
                "build": float(self.thresholds.get("build", 0.5)),
                "drop": float(self.thresholds.get("drop", 0.75)),
            },
            "automatic_reanchor": self.automatic_reanchor,
            "reanchor_lockout_beats": int(self.reanchor_lockout_beats),
            "bars_per_phrase": int(self.bars_per_phrase),
            "drop_flash_offset": self._drop_flash_offset,
        }

    def _maybe_flash_drop_on_beat(self, is_beat: bool) -> None:
        """On each beat during a drop scene, flash the chosen variant then return to zero.

        Positive offset adds a delay before the flash fires.
        Negative offset anticipates the *next* beat by scheduling the flash at
        (beat_period + offset) seconds from now — so the flash lands slightly
        before the next detected beat, compensating for system latency.
        """
        if self.current_scene != "drop" or not is_beat or self._current_scene_id is None:
            return

        scene_id = self._current_scene_id
        hold = self._drop_flash_hold
        offset = self._drop_flash_offset

        if offset >= 0:
            delay = offset
        else:
            # Negative offset: fire ahead of the next predicted beat.
            bpm = self._current_bpm
            if bpm > 0:
                beat_period = 60.0 / bpm
                delay = max(0.0, beat_period + offset)
            else:
                delay = 0.0  # BPM unknown; fire immediately

        def do_flash() -> None:
            if delay > 0:
                time.sleep(delay)
            LOGGER.debug("Drop flash: triggered scene %s (offset=%.2fs)", scene_id, offset)
            self.qlc_client.trigger_scene(scene_id)
            time.sleep(hold)
            self.qlc_client.stop_scene(scene_id)

        threading.Thread(target=do_flash, name="drop-flash", daemon=True).start()

    @staticmethod
    def _scene_pick_energy(result: Dict) -> float:
        """Low-frequency energy for scene thresholds (sub + bass, capped at 1)."""
        bands = result.get("bands") or {}
        sub = float(bands.get("sub_bass", 0.0))
        bass = float(bands.get("bass", 0.0))
        return min(1.0, sub + bass)

    def _pick_scene(self, band_energy: float) -> str:
        if band_energy >= float(self.thresholds["drop"]):
            return "drop"
        if band_energy >= float(self.thresholds["build"]):
            return "build"
        return "ambient"

    def _switch_scene(self, target_scene_name: str, now: float) -> None:
        variants = self.scenes.get(target_scene_name, [])
        if not variants:
            LOGGER.warning("No scene variants configured for %r", target_scene_name)
            return

        target_scene_id = random.choice(variants)

        # Stop all variants of the current scene type.
        if self.current_scene is not None:
            for sid in self.scenes.get(self.current_scene, []):
                self.qlc_client.stop_scene(sid)
            # If leaving drop, also stop the zero scene base.
            if self.current_scene == "drop":
                self.qlc_client.stop_scene(self._zero_scene_id)
                LOGGER.info("Stopped zero scene (leaving drop)")

        if target_scene_name == "drop":
            # For drop: run zero scene as the base; the drop variant flashes on beats.
            self.qlc_client.trigger_scene(self._zero_scene_id)
            self.current_scene = target_scene_name
            self._current_scene_id = target_scene_id
            self.last_change_time = now
            LOGGER.info(
                "Switched to drop scene: variant %s (zero base active, flashing on beats)",
                target_scene_id,
            )
            return

        # For all other scene types: trigger the chosen variant directly.
        if not self.qlc_client.trigger_scene(target_scene_id):
            LOGGER.warning(
                "QLC+ trigger_scene failed for %s (id=%s); scene not changed.",
                target_scene_name,
                target_scene_id,
            )
            return

        self.current_scene = target_scene_name
        self._current_scene_id = target_scene_id
        self.last_change_time = now
        LOGGER.info(
            "Switched to scene: %s variant %s", target_scene_name, target_scene_id
        )

    def _automatic_reanchor_phrase(self, beat_count: int, bass_energy: float) -> None:
        """Realign phrase on bass transients; gated by reanchor_lockout_beats only."""
        if beat_count < self.next_allowed_automatic_reanchor_beat:
            return
        delta = abs(bass_energy - self._last_bass_energy)
        if delta < self.big_change_delta:
            return
        self.phrase_start_beat = beat_count
        self.next_allowed_automatic_reanchor_beat = (
            beat_count + self.reanchor_lockout_beats
        )
        self._pending_scene = self.current_scene or self._pending_scene
        self._reset_phrase_votes()
        LOGGER.info(
            "Auto re-anchored %s-bar phrase at beat %s (delta=%.3f). "
            "Next automatic re-anchor after beat %s.",
            self.bars_per_phrase,
            beat_count,
            delta,
            self.next_allowed_automatic_reanchor_beat,
        )

    def _accumulate_phrase_votes(self, target_scene_name: str, is_beat: bool) -> None:
        """Collect phrase-level votes so scene can move back down from drop."""
        if is_beat and target_scene_name in self._phrase_scene_votes:
            self._phrase_scene_votes[target_scene_name] += 1

    def _select_phrase_scene(self) -> str:
        """Select scene with most votes; tie-break by scene priority."""
        max_votes = max(self._phrase_scene_votes.values())
        candidates = [
            scene
            for scene, votes in self._phrase_scene_votes.items()
            if votes == max_votes
        ]
        if len(candidates) == 1:
            return candidates[0]
        return max(candidates, key=lambda scene: self._scene_priority[scene])

    def _reset_phrase_votes(self) -> None:
        self._phrase_scene_votes = {"ambient": 0, "build": 0, "drop": 0}

    def _is_phrase_boundary(self, beat_count: int) -> bool:
        if self.phrase_start_beat == 0:
            if not self.automatic_reanchor:
                return False
            self.phrase_start_beat = beat_count
            self._log_phrase_start_if_needed()
            return True
        is_boundary = (beat_count - self.phrase_start_beat) % self.phrase_beats == 0
        if is_boundary:
            self._log_phrase_start_if_needed()
        return is_boundary

    def _log_phrase_start_if_needed(self) -> None:
        if self.phrase_start_beat == self._last_logged_phrase_start:
            return
        self._last_logged_phrase_start = self.phrase_start_beat
        LOGGER.info(
            "Phrase start detected at beat %s (%s-bar phrase).",
            self.phrase_start_beat,
            self.bars_per_phrase,
        )
