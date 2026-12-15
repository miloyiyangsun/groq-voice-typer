"""Local Qwen3-ASR GGUF GPU (Vulkan-first) stdin/stdout engine.

Protocol is identical to qwen_local/engine.py: read one absolute WAV path per
UTF-8 line from stdin, write one JSON object per line: {"text": "..."} or
{"error": "code"}. No cloud calls, no files written, no GUI.

The model is loaded eagerly in a daemon thread at process start and stays
resident. A GPU backend is required: there is deliberately no CPU fallback.
"""

from __future__ import annotations

import array
import audioop
import contextlib
import json
import os
import sys
import threading
import wave
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent
SOURCE_ROOT = ROOT.parents[1] / "qwen_local"
NATIVE_DLL = (SOURCE_ROOT / "engine-0.4.0"
              / "transcribe-native-windows-x86_64-cpu-vulkan" / "transcribe.dll")
BINDINGS = SOURCE_ROOT / "py"
MODEL_DIR = (Path.home() / ".cache" / "huggingface" / "hub"
             / "models--handy-computer--Qwen3-ASR-0.6B-gguf" / "snapshots")
MODEL_NAME = "Qwen3-ASR-0.6B-Q8_0.gguf"
MAX_SECONDS = 300
GPU_BACKENDS = ("vulkan", "cuda", "rocm")
ERROR_CODES = {
    "bad_path", "bad_wav", "audio_too_long", "engine_missing", "model_missing",
    "gpu_backend_unavailable", "gpu_verify_failed", "gpu_init_error",
}
_IO_LOCK = threading.Lock()


@contextlib.contextmanager
def _quiet_native() -> Iterator[None]:
    """Silence C-level stdout/stderr emitted by the native library.

    The fd swap is process-wide, so callers writing to stdout hold _IO_LOCK.
    """
    with _IO_LOCK:
        sys.stdout.flush()
        sys.stderr.flush()
        saved_out = os.dup(1)
        saved_err = os.dup(2)
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, 1)
            os.dup2(devnull, 2)
            yield
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved_out, 1)
            os.dup2(saved_err, 2)
            os.close(saved_out)
            os.close(saved_err)
            os.close(devnull)


class Engine:
    def __init__(self) -> None:
        self._model: Any = None
        self._backend: str = ""
        self._diag: str = ""
        self._error: str | None = None
        self._ready = threading.Event()
        self._warmup: threading.Thread | None = None

    def start_warmup(self) -> None:
        """Begin resident model loading now; never blocks the caller."""
        if self._warmup is None:
            self._warmup = threading.Thread(
                target=self._warm, name="qwen-gpu-warmup", daemon=True)
            self._warmup.start()

    def _warm(self) -> None:
        try:
            self._ensure_model()
        except RuntimeError as exc:
            self._error = str(exc) if str(exc) in ERROR_CODES else "gpu_init_error"
        except Exception:
            self._error = "gpu_init_error"
        finally:
            self._ready.set()
            if os.environ.get("QWEN_GPU_DIAG") == "1":
                with _IO_LOCK:
                    sys.stderr.write(self._diag or "QWEN_GPU_DIAG status=unavailable\n")
                    sys.stderr.flush()

    def _wait_model(self) -> Any:
        self.start_warmup()
        self._ready.wait()
        if self._error is not None:
            raise RuntimeError(self._error)
        if self._model is None:
            raise RuntimeError("gpu_init_error")
        return self._model

    def _ensure_model(self) -> Any:
        if self._model is not None:
            return self._model
        if not NATIVE_DLL.is_file():
            raise RuntimeError("engine_missing")
        models = sorted(MODEL_DIR.glob("*/" + MODEL_NAME))
        if not models:
            raise RuntimeError("model_missing")
        if str(BINDINGS) not in sys.path:
            sys.path.insert(0, str(BINDINGS))
        os.environ["TRANSCRIBE_LIBRARY"] = str(NATIVE_DLL)
        with _quiet_native():
            import transcribe_cpp
            chosen = ""
            for name in GPU_BACKENDS:
                try:
                    if transcribe_cpp.backend_available(name):
                        chosen = name
                        break
                except Exception:
                    continue
            if not chosen:
                raise RuntimeError("gpu_backend_unavailable")
            model = transcribe_cpp.Model(str(models[-1]), backend=chosen)
            try:
                native_backend = model.backend
                device = model.device
                # native_backend is the resolved device name (e.g. "Vulkan0"),
                # not the backend enum; device.kind is the authoritative check.
                if (device.kind.lower() != chosen
                        or device.device_type not in ("gpu", "igpu")):
                    raise RuntimeError("gpu_verify_failed")
            except RuntimeError:
                model.close()
                raise
            except Exception:
                model.close()
                raise RuntimeError("gpu_verify_failed")
            self._model = model
            self._backend = native_backend
            self._diag = (
                "QWEN_GPU_DIAG backend=" + chosen
                + " resolved=" + native_backend
                + " device_type=" + device.device_type
                + " device_name=" + device.name
                + " memory_total=" + str(device.memory_total)
                + " memory_free_after_load=" + str(device.memory_free)
            )
        return self._model

    @staticmethod
    def _load_pcm(path: Path) -> list[float]:
        if not path.is_file():
            raise RuntimeError("bad_path")
        with wave.open(str(path), "rb") as wav:
            sampwidth = wav.getsampwidth()
            channels = wav.getnchannels()
            rate = wav.getframerate()
            frames = wav.readframes(wav.getnframes())
        if sampwidth not in (1, 2, 4) or channels < 1 or rate < 1:
            raise RuntimeError("bad_wav")
        if len(frames) // (sampwidth * channels) > MAX_SECONDS * rate:
            raise RuntimeError("audio_too_long")
        if sampwidth != 2:
            frames = audioop.lin2lin(frames, sampwidth, 2)
        if channels > 1:
            samples = array.array("h")
            samples.frombytes(frames)
            count = len(samples) // channels
            mono = array.array("h", [sum(samples[i * channels:(i + 1) * channels]) // channels
                                     for i in range(count)])
            frames = mono.tobytes()
        if rate != 16000:
            frames, _ = audioop.ratecv(frames, 2, 1, rate, 16000, None)
        samples = array.array("h")
        samples.frombytes(frames)
        return [v / 32768.0 for v in samples]

    def transcribe(self, raw_line: str) -> dict[str, str]:
        line = raw_line.strip().lstrip("﻿").strip()
        try:
            if not line:
                raise RuntimeError("bad_path")
            path = Path(line)
            if not path.is_absolute():
                raise RuntimeError("bad_path")
            pcm = self._load_pcm(path)
            model = self._wait_model()
            with _quiet_native():
                with model.session(n_threads=4) as session:
                    result = session.run(pcm)
            text = result.text if result is not None else ""
            return {"text": "" if text is None else str(text)}
        except Exception as exc:
            code = str(exc) if isinstance(exc, RuntimeError) else "infer_error"
            return {"error": code if code in ERROR_CODES else "infer_error"}


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    engine = Engine()
    engine.start_warmup()
    for line in sys.stdin:
        response = engine.transcribe(line)
        with _IO_LOCK:
            sys.stdout.write(json.dumps(response, ensure_ascii=True,
                                        separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
