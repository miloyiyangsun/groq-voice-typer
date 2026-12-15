# -*- coding: utf-8 -*-
"""Local faster-whisper Large-v3 (non-turbo) CUDA stdin/stdout engine.

Protocol (same as voice_typer_work/qwen_local/engine.py):
  python.exe -X utf8 -u engine.py
  stdin : one absolute WAV path per UTF-8 line
  stdout: one JSON object per line: {"text":"..."} or {"error":"code"}

No cloud calls, no user text written to logs, no CPU fallback.
"""
from __future__ import annotations

import array
import audioop
import contextlib
import ctypes
import gc
import json
import os
import subprocess
import sys
import threading
import wave
from pathlib import Path
from typing import Any, Iterator

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

ROOT = Path(__file__).resolve().parent
MODEL_DIR = ROOT / "models" / "Systran--faster-whisper-large-v3"
REQUIRED = ("config.json", "model.bin", "preprocessor_config.json", "tokenizer.json", "vocabulary.json")
MAX_SECONDS = 300
DEVICE = "cuda"
COMPUTE_TYPE = "int8_float16"


def _enable_cuda_dlls() -> None:
    """Preload the CUDA runtime DLL copies isolated inside this venv."""
    base = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    dirs = [base / rel for rel in ("cuda_runtime/bin", "cuda_nvrtc/bin", "cublas/bin", "cudnn/bin")]
    for d in dirs:
        if d.is_dir():
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(str(d))
            os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
    if not hasattr(os, "add_dll_directory"):
        return
    import ctypes
    ordered = ["cudart64_12.dll", "nvrtc64_120_0.dll", "nvrtc-builtins64_129.dll",
               "cublasLt64_12.dll", "cublas64_12.dll", "nvblas64_12.dll"]
    seen: set[str] = set()
    for name in ordered + [p.name for d in dirs if d.is_dir() for p in sorted(d.glob("*.dll"))]:
        if name in seen:
            continue
        found = next((p for d in dirs if d.is_dir() for p in d.glob(name)), None)
        if found is None:
            continue
        seen.add(name)
        try:
            ctypes.WinDLL(str(found))
        except OSError:
            pass


@contextlib.contextmanager
def _quiet_native() -> Iterator[None]:
    """Keep C-level chatter off stdout/stderr; stdout stays JSON-only."""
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
        self._load_error: BaseException | None = None
        self._warm_thread = threading.Thread(target=self._load, name="whisper-cuda-warmup", daemon=True)
        self._warm_thread.start()

    def _load(self) -> None:
        try:
            if not all((MODEL_DIR / name).is_file() for name in REQUIRED):
                raise RuntimeError("model_missing")
            _enable_cuda_dlls()
            import ctranslate2
            if ctranslate2.get_cuda_device_count() < 1:
                raise RuntimeError("cuda_unavailable")
            from faster_whisper import WhisperModel
            with _quiet_native():
                self._model = WhisperModel(
                    str(MODEL_DIR), device=DEVICE, compute_type=COMPUTE_TYPE,
                    cpu_threads=4, num_workers=1)
        except BaseException as exc:
            self._load_error = exc

    def warmup(self) -> None:
        """Join the background CUDA/model warmup; used only by local tests."""
        self._warm_thread.join()

    def unload_model(self) -> None:
        """Release native model resources before interpreter shutdown.

        This build has no public CTranslate2 unload API, so drop all references
        (including the native Whisper wrapper) and collect while stdio is alive.
        """
        with _quiet_native():
            model = self._model
            self._model = None
            self._load_error = None
            if model is not None:
                unload = getattr(model, "unload_model", None)
                if callable(unload):
                    unload()
                if hasattr(model, "model"):
                    del model.model
                del model
        gc.collect()

    @staticmethod
    def _load_pcm(path: Path) -> Any:
        import numpy as np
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
            mono = array.array("h", [sum(samples[i * channels:(i + 1) * channels]) // channels for i in range(count)])
            frames = mono.tobytes()
        if rate != 16000:
            frames, _ = audioop.ratecv(frames, 2, 1, rate, 16000, None)
        pcm = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        return pcm.copy()

    @staticmethod
    def _error_code(exc: BaseException) -> str:
        allowed = {"bad_path", "bad_wav", "audio_too_long", "engine_missing",
                   "model_missing", "cuda_unavailable", "dependency_missing"}
        if isinstance(exc, RuntimeError) and str(exc) in allowed:
            return str(exc)
        return "infer_error"

    def transcribe(self, raw_line: str) -> dict[str, str]:
        line = raw_line.strip().lstrip("﻿").strip()
        try:
            if not line:
                raise RuntimeError("bad_path")
            path = Path(line)
            if not path.is_absolute():
                raise RuntimeError("bad_path")
            pcm = self._load_pcm(path)
            self._warm_thread.join()
            if self._load_error is not None:
                return {"error": self._error_code(self._load_error)}
            with _quiet_native():
                segments, _info = self._model.transcribe(
                    pcm,
                    language="zh",
                    task="transcribe",
                    # Language-only hint: no post-processing rewrites model output.
                    initial_prompt="简体中文。",
                    beam_size=5,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    vad_filter=False,
                    compression_ratio_threshold=2.4,
                    log_prob_threshold=-1.0,
                    no_speech_threshold=0.6,
                )
                text = "".join(segment.text for segment in segments)
            return {"text": "" if text is None else str(text)}
        except BaseException as exc:
            return {"error": self._error_code(exc)}


def _hard_exit(code: int) -> None:
    """EOF-only hard exit: Windows os._exit still runs crashing DLL detaches."""
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            kernel32.TerminateProcess(kernel32.GetCurrentProcess(), int(code) & 0xFFFFFFFF)
        except BaseException:
            pass
    os._exit(code)


def _final_flush_child() -> None:
    """Stateless EOF helper: no model and no native libraries are loaded here."""
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def _run_final_flush() -> bool:
    """Have a stateless child do the final flush; wait for its exit status."""
    hide = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    child = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-u", str(Path(__file__).resolve()), "--final-flush"],
        stdin=subprocess.DEVNULL,
        creationflags=hide,
        timeout=60,
    )
    return child.returncode == 0


def main() -> None:
    if "--final-flush" in sys.argv[1:]:
        _final_flush_child()
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    engine = Engine()
    engine.warmup()
    for line in sys.stdin:
        response = engine.transcribe(line)
        sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    code = 0
    try:
        engine.unload_model()
    except BaseException:
        sys.stderr.write("CLEANUP_ERROR\n")
        code = 3
    sys.stdout.flush()
    sys.stderr.flush()
    # EOF-only fallback: native teardown crashes in this build. A stateless
    # child confirms the final flush; this process then skips native
    # destructors. Per-line inference errors are still reported, never hidden.
    try:
        if not _run_final_flush():
            raise RuntimeError("flush_child_failed")
    except BaseException:
        sys.stderr.write("FLUSH_CHILD_ERROR\n")
        if code == 0:
            code = 4
    _hard_exit(code)


if __name__ == "__main__":
    main()
