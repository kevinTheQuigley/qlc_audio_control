"""Scene selection logic driven by audio analysis."""

from __future__ import annotations

import logging
import threading
import time
from typing import Dict

from qlc_client import QLCClient


LOGGER = logging.getLogger(__name__)


class SceneController:
    """Maps audio energy + beats to QLC+ scene triggers."""

    def __init__(self, qlc_client: QLCClient, config: Dict) -> None:
        self.qlc_client = qlc_client
        self.config = config
        self.current_scene = None
        self.last_change_time = 0.0
        self.last_result: Dict = {}
        self._last_strobe_beat = -1
        self._last_bass_energy = 0.0
        self._pending_scene = "ambient"

        self.thresholds = config["thresholds"]
        self.scenes = config["scenes"]
        self.cooldown = float(config.get("scene_change_cooldown", 2.0))
        self.strobe_cfg = config.get("strobe", {"enabled": False, "every_n_beats": 8})
        self.phrase_cfg = config.get("phrase_sync", {})
        self.beats_per_bar = max(1, int(self.phrase_cfg.get("beats_per_bar", 4)))
        self.bars_per_phrase = max(1, int(self.phrase_cfg.get("bars_per_phrase", 16)))
        self.phrase_beats = self.beats_per_bar * self.bars_per_phrase
        self.big_change_delta = float(self.phrase_cfg.get("big_change_delta", 0.20))
        self.reanchor_lockout_beats = max(
            1, int(self.phrase_cfg.get("reanchor_lockout_beats", 64))
        )
        self.phrase_start_beat = 0
        self.next_allowed_reanchor_beat = 0
        self._last_logged_phrase_start = -1
        self._scene_priority = {"ambient": 0, "build": 1, "drop": 2}
        self._phrase_scene_votes = {"ambient": 0, "build": 0, "drop": 0}

    def on_analysis(self, result: Dict) -> None:
        self.last_result = result
        bass_energy = float(result["bands"]["bass"])
        now = time.time()
        absolute_beat_count = int(result.get("beat_count", 0))
        is_beat = bool(result.get("is_beat", False))

        target_scene_name = self._pick_scene(bass_energy)
        self._accumulate_phrase_votes(target_scene_name, is_beat)

        if is_beat:
            self._maybe_reanchor_phrase(absolute_beat_count, bass_energy)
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
                # Start a new phrase decision window from the current scene.
                self._pending_scene = self.current_scene or "ambient"
                self._reset_phrase_votes()

        # Expose a phrase-relative beat counter (resets every phrase start)
        # so the status line can reflect phrase progress instead of absolute beats.
        phrase_beat = max(0, absolute_beat_count - self.phrase_start_beat)
        result["beat_count"] = phrase_beat

        self._maybe_trigger_strobe(absolute_beat_count, is_beat, bass_energy)
        self._last_bass_energy = bass_energy

    def _pick_scene(self, bass_energy: float) -> str:
        if bass_energy >= float(self.thresholds["drop"]):
            return "drop"
        if bass_energy >= float(self.thresholds["build"]):
            return "build"
        return "ambient"

    def _switch_scene(self, target_scene_name: str, now: float) -> None:
        target_scene_id = int(self.scenes[target_scene_name])
        if self.current_scene is not None:
            current_scene_id = int(self.scenes[self.current_scene])
            self.qlc_client.stop_scene(current_scene_id)
            LOGGER.info("Stopped scene: %s (%s)", self.current_scene, current_scene_id)
        self.qlc_client.trigger_scene(target_scene_id)
        self.current_scene = target_scene_name
        self.last_change_time = now
        LOGGER.info("Switched to scene: %s (%s)", target_scene_name, target_scene_id)

    def _maybe_reanchor_phrase(self, beat_count: int, bass_energy: float) -> None:
        """Realign phrase start on large transients, then lockout re-anchors."""
        if beat_count < self.next_allowed_reanchor_beat:
            return
        delta = abs(bass_energy - self._last_bass_energy)
        if delta < self.big_change_delta:
            return
        self.phrase_start_beat = beat_count
        self.next_allowed_reanchor_beat = beat_count + self.reanchor_lockout_beats
        # Start a fresh vote window from current scene at the new phrase anchor.
        self._pending_scene = self.current_scene or self._pending_scene
        self._reset_phrase_votes()
        LOGGER.info(
            "Re-anchored %s-bar phrase at beat %s (delta=%.3f). Next re-anchor after beat %s.",
            self.bars_per_phrase,
            beat_count,
            delta,
            self.next_allowed_reanchor_beat,
        )

    def _accumulate_phrase_votes(self, target_scene_name: str, is_beat: bool) -> None:
        """Collect phrase-level votes so scene can move back down from drop."""
        if is_beat:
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

    def _maybe_trigger_strobe(
        self, absolute_beat_count: int, is_beat: bool, bass_energy: float
    ) -> None:
        if not self.strobe_cfg.get("enabled", False):
            return
        if self.current_scene != "drop":
            return
        if bass_energy < float(self.thresholds["drop"]):
            return
        if not is_beat:
            return

        interval = max(1, int(self.strobe_cfg.get("every_n_beats", 8)))
        if (
            absolute_beat_count == self._last_strobe_beat
            or absolute_beat_count % interval != 0
        ):
            return

        self._last_strobe_beat = absolute_beat_count
        strobe_id = int(self.scenes["strobe"])
        self.qlc_client.trigger_scene(strobe_id)
        LOGGER.info("Triggered strobe on beat %s", absolute_beat_count)

        def stop_soon() -> None:
            time.sleep(0.5)
            self.qlc_client.stop_scene(strobe_id)

        threading.Thread(target=stop_soon, name="strobe-stop", daemon=True).start()
