"""Realtime audio capture + BPM/frequency-band analysis."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, List, Tuple

import numpy as np
import sounddevice as sd

try:
    import aubio
except ImportError:  # pragma: no cover - environment-specific fallback
    aubio = None


LOGGER = logging.getLogger(__name__)


class AudioAnalyser:
    """Captures input audio, estimates tempo, and calculates band energies."""

    def __init__(self, config: Dict) -> None:
        audio_cfg = config["audio"]
        self.device = audio_cfg.get("device")
        self.samplerate = int(audio_cfg.get("samplerate", 44100))
        self.hop_size = int(audio_cfg.get("hop_size", 512))
        self.channels = int(audio_cfg.get("channels", 1))
        self.bands = config["bands"]

        win_size = self.hop_size * 4
        self._use_aubio = aubio is not None
        self._tempo = (
            aubio.tempo("default", win_size, self.hop_size, self.samplerate)
            if self._use_aubio
            else None
        )
        self._beat_count = 0
        self._latest_bpm = 0.0
        self._last_beat_time = 0.0
        self._last_fallback_is_beat = False
        self._bpm_history: List[float] = []
        self._stop_event = threading.Event()
        self.baselines: Dict[str, Dict[str, float]] = {}
        self._freqs = np.fft.rfftfreq(self.hop_size, d=1.0 / self.samplerate)

        if self._use_aubio:
            LOGGER.info("Using aubio tempo detector.")
        else:
            LOGGER.warning(
                "aubio is not installed. Falling back to energy-based beat detector. "
                "For best beat tracking, use Python 3.11 and install aubio."
            )

    @staticmethod
    def get_available_devices() -> List[Tuple[int, str]]:
        devices = sd.query_devices()
        result = []
        for index, device in enumerate(devices):
            if int(device.get("max_input_channels", 0)) > 0:
                result.append((index, str(device["name"])))
        return result

    def measure_rms(self, duration_seconds: float = 1.5) -> float:
        """Capture audio briefly and return mean RMS amplitude. Returns 0.0 on error or silence."""
        rms_values: List[float] = []

        def collect(indata: np.ndarray, frames: int, time_info, status) -> None:  # type: ignore[no-untyped-def]
            if frames > 0:
                mono = self._to_mono(indata).astype(np.float32)
                rms_values.append(float(np.sqrt(np.mean(mono ** 2))))

        try:
            with self._open_input_stream(collect):
                sd.sleep(int(duration_seconds * 1000))
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.debug("measure_rms failed for device %r: %s", self.device, exc)
            return 0.0

        if not rms_values:
            return 0.0
        return float(np.mean(rms_values))

    def calibrate(self, duration_seconds: int) -> Dict[str, Dict[str, float]]:
        LOGGER.info("Calibrating audio baselines for %ss...", duration_seconds)
        captured: List[Dict[str, float]] = []

        def collect(indata: np.ndarray, frames: int, time_info, status) -> None:  # type: ignore[no-untyped-def]
            if status:
                LOGGER.debug("Audio status during calibration: %s", status)
            if frames <= 0:
                return
            mono = self._to_mono(indata)
            if len(mono) != self.hop_size:
                mono = self._resize_chunk(mono)
            captured.append(self._compute_raw_band_energy(mono))

        try:
            with self._open_input_stream(collect):
                sd.sleep(int(duration_seconds * 1000))
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.error("Calibration failed due to audio device error: %s", exc)
            raise

        if not captured:
            raise RuntimeError("No audio captured during calibration.")

        per_band: Dict[str, List[float]] = {name: [] for name in self.bands}
        for row in captured:
            for band_name, value in row.items():
                per_band[band_name].append(value)

        self.baselines = {}
        for band_name, values in per_band.items():
            arr = np.array(values, dtype=np.float32)
            self.baselines[band_name] = {
                "mean": float(np.mean(arr)),
                "std": float(max(np.std(arr), 1e-6)),
            }
        LOGGER.info("Calibration complete: %s", self.baselines)
        return self.baselines

    def analyse_chunk(self, samples: np.ndarray) -> Dict:
        chunk = self._resize_chunk(samples.astype(np.float32, copy=False))
        if self._use_aubio and self._tempo is not None:
            is_beat = bool(self._tempo(chunk)[0] > 0)
        else:
            is_beat = self._fallback_detect_beat(chunk)

        if is_beat:
            self._beat_count += 1
            if self._use_aubio and self._tempo is not None:
                try:
                    self._latest_bpm = float(self._tempo.get_bpm())
                except Exception:  # pylint: disable=broad-except
                    pass

        raw_bands = self._compute_raw_band_energy(chunk)
        bands = {name: self._normalise_band(name, val) for name, val in raw_bands.items()}

        return {
            "bpm": self._latest_bpm,
            "is_beat": is_beat,
            "beat_count": self._beat_count,
            "bands": bands,
        }

    def _compute_raw_band_energy(self, chunk: np.ndarray) -> Dict[str, float]:
        # Apply Hann window to reduce spectral leakage before FFT.
        window = np.hanning(len(chunk)).astype(np.float32)
        windowed = chunk * window
        spectrum = np.fft.rfft(windowed)
        power = np.abs(spectrum) ** 2

        energies: Dict[str, float] = {}
        # Sum FFT power in configured frequency ranges.
        for band_name, (low_hz, high_hz) in self.bands.items():
            mask = (self._freqs >= low_hz) & (self._freqs < high_hz)
            energies[band_name] = float(np.mean(power[mask])) if np.any(mask) else 0.0
        return energies

    def _normalise_band(self, band_name: str, raw_value: float) -> float:
        if band_name not in self.baselines:
            return float(np.clip(raw_value, 0.0, 1.0))
        mean = self.baselines[band_name]["mean"]
        std = self.baselines[band_name]["std"]
        floor = mean - std
        ceiling = mean + (std * 3.0)
        denom = max(ceiling - floor, 1e-6)
        normalised = (raw_value - floor) / denom
        return float(np.clip(normalised, 0.0, 1.0))

    def _fallback_detect_beat(self, chunk: np.ndarray) -> bool:
        """Simple energy-transient beat detector used when aubio is unavailable."""
        raw_bands = self._compute_raw_band_energy(chunk)
        bass_energy = raw_bands.get("bass", 0.0) + raw_bands.get("sub_bass", 0.0)
        baseline = self.baselines.get("bass", {"mean": 0.0, "std": 1.0})
        threshold = baseline["mean"] + (baseline["std"] * 1.5)
        now = time.time()
        min_interval = 0.2  # 300 BPM upper bound guard

        is_transient = bass_energy >= threshold
        is_beat = (
            is_transient
            and not self._last_fallback_is_beat
            and (now - self._last_beat_time) >= min_interval
        )
        self._last_fallback_is_beat = is_transient

        if is_beat:
            if self._last_beat_time > 0:
                dt = now - self._last_beat_time
                if dt > 1e-6:
                    bpm = 60.0 / dt
                    if 40.0 <= bpm <= 220.0:
                        self._bpm_history.append(bpm)
                        self._bpm_history = self._bpm_history[-8:]
                        self._latest_bpm = float(np.mean(self._bpm_history))
            self._last_beat_time = now
        return is_beat

    @staticmethod
    def _to_mono(indata: np.ndarray) -> np.ndarray:
        if indata.ndim == 1:
            return indata
        return np.mean(indata, axis=1, dtype=np.float32)

    def _resize_chunk(self, samples: np.ndarray) -> np.ndarray:
        if len(samples) == self.hop_size:
            return samples
        if len(samples) > self.hop_size:
            return samples[: self.hop_size]
        padded = np.zeros(self.hop_size, dtype=np.float32)
        padded[: len(samples)] = samples
        return padded

    def start(self, callback: Callable[[Dict], None]) -> None:
        LOGGER.info("Starting realtime audio analysis...")
        self._stop_event.clear()

        def on_audio(indata: np.ndarray, frames: int, time_info, status) -> None:  # type: ignore[no-untyped-def]
            if status:
                LOGGER.debug("Audio stream status: %s", status)
            if frames <= 0:
                return
            mono = self._to_mono(indata)
            result = self.analyse_chunk(mono)
            callback(result)

        try:
            with self._open_input_stream(on_audio):
                while not self._stop_event.wait(0.1):
                    pass
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.error("Audio input stream error: %s", exc)
            raise

    def stop(self) -> None:
        self._stop_event.set()

    def _clamp_stream_channels(
        self, stream_kwargs: Dict[str, Any], max_in: int | None
    ) -> None:
        requested = int(stream_kwargs["channels"])
        if max_in is None:
            return
        clamped = max(1, min(requested, max_in))
        if clamped != requested:
            LOGGER.warning(
                "Channels %s exceeds device max_input_channels %s; using %s.",
                requested,
                max_in,
                clamped,
            )
        stream_kwargs["channels"] = clamped

    @contextmanager
    def _open_input_stream(self, callback: Callable) -> Iterator[sd.InputStream]:
        """Open input stream; clamp channels, retry on channel errors, fallback sample rate."""
        stream_kwargs: Dict[str, Any] = {
            "samplerate": self.samplerate,
            "blocksize": self.hop_size,
            "device": self.device,
            "channels": self.channels,
            "dtype": "float32",
            "callback": callback,
        }
        max_in = self._get_device_max_input_channels()
        self._clamp_stream_channels(stream_kwargs, max_in)

        try:
            with sd.InputStream(**stream_kwargs) as stream:
                self.channels = int(stream_kwargs["channels"])
                yield stream
        except Exception as exc:  # pylint: disable=broad-except
            if self._is_invalid_channel_count_error(exc) and max_in is not None:
                alt = max_in
                if int(stream_kwargs["channels"]) != alt:
                    LOGGER.warning(
                        "Input rejected channels=%s; retrying with channels=%s (%s)",
                        stream_kwargs["channels"],
                        alt,
                        exc,
                    )
                    stream_kwargs["channels"] = alt
                    with sd.InputStream(**stream_kwargs) as stream:
                        self.channels = alt
                        yield stream
                    return
            error_text = str(exc).lower()
            if "invalid sample rate" not in error_text:
                raise
            default_rate = self._get_device_default_samplerate()
            if default_rate is None:
                raise
            LOGGER.warning(
                "Configured sample rate %s invalid for device %r. Retrying with device default %s.",
                self.samplerate,
                self.device,
                default_rate,
            )
            self.samplerate = int(default_rate)
            self._freqs = np.fft.rfftfreq(self.hop_size, d=1.0 / self.samplerate)
            if self._use_aubio and aubio is not None:
                win_size = self.hop_size * 4
                self._tempo = aubio.tempo(
                    "default", win_size, self.hop_size, self.samplerate
                )
            stream_kwargs["samplerate"] = self.samplerate
            try:
                with sd.InputStream(**stream_kwargs) as stream:
                    self.channels = int(stream_kwargs["channels"])
                    yield stream
            except Exception as exc2:  # pylint: disable=broad-except
                if self._is_invalid_channel_count_error(exc2) and max_in is not None:
                    alt = max_in
                    if int(stream_kwargs["channels"]) != alt:
                        LOGGER.warning(
                            "After sample-rate fix, retrying with channels=%s (%s)",
                            alt,
                            exc2,
                        )
                        stream_kwargs["channels"] = alt
                        with sd.InputStream(**stream_kwargs) as stream:
                            self.channels = alt
                            yield stream
                        return
                raise

    def _get_device_default_samplerate(self) -> float | None:
        try:
            info = sd.query_devices(self.device, "input")
            value = info.get("default_samplerate")
            if value:
                return float(value)
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Could not query device default sample rate: %s", exc)
        return None

    def _get_device_max_input_channels(self) -> int | None:
        try:
            info = sd.query_devices(self.device, "input")
            m = int(info.get("max_input_channels", 0))
            return m if m > 0 else None
        except Exception as exc:  # pylint: disable=broad-except
            LOGGER.warning("Could not query device max_input_channels: %s", exc)
            return None

    @staticmethod
    def _is_invalid_channel_count_error(exc: BaseException) -> bool:
        text = str(exc).lower()
        return (
            "-9998" in text
            or "invalid number of channels" in text
            or "invalid channel" in text
        )
