# -*- coding: utf-8 -*-
"""本地 GPU ASR 常驻推理进程的客户端（无任何网络请求）。

两款本地引擎使用完全相同的原 stdin/stdout JSON 协议：
  <python.exe> -X utf8 -u <engine.py>
  stdin : 每行一个原始 wav 绝对路径（UTF-8 + 换行）
  stdout: 每行一个 JSON：{"text":"..."} 或 {"error":"..."}

  "local"   -> Qwen3-ASR GPU：Python310 + voice_typer_work/gpu_v3/qwen/engine.py
  "whisper" -> Whisper Large V3 GPU 量化：
               voice_typer_work/gpu_v3/whisper/venv/Scripts/python.exe
               + voice_typer_work/gpu_v3/whisper/engine.py

本模块只负责进程的启动/复用/预热/切换/超时清理/关闭，
不记录任何音频路径、识别文字、stderr 原文或用户配置。
"""
import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import time

# 项目根目录：源码运行时是本文件所在目录；单文件 exe 运行时优先 exe 目录，
# 再向上一级查找（引擎/模型作为外部文件放在 dist 的父目录）。
# 可用 VOICE_TYPER_ROOT 覆盖；旧 VOICE_TYPER_PROJECT_ROOT 继续兼容。
# 这里不写入任何固定机器路径。
_ROOT_ENV = "VOICE_TYPER_ROOT"
_LEGACY_ROOT_ENV = "VOICE_TYPER_PROJECT_ROOT"
_GPU_REL = os.path.join("voice_typer_work", "gpu_v3")
_PUNCT_REL = os.path.join("voice_typer_work", "punct_v1", "engine", "engine.py")


def _runtime_root_candidates():
    candidates = []
    seen = set()

    def add(path):
        absolute = os.path.abspath(path)
        key = os.path.normcase(absolute)
        if key not in seen:
            seen.add(key)
            candidates.append(absolute)

    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    add(base)
    add(os.path.dirname(base))
    add(os.path.dirname(os.path.dirname(base)))
    return candidates


def voice_typer_root():
    """返回项目根：显式环境变量优先，其次源码/exe 目录及其 dist 父级。"""
    for name in (_ROOT_ENV, _LEGACY_ROOT_ENV):
        value = os.environ.get(name)
        if value:
            return os.path.abspath(value)
    candidates = _runtime_root_candidates()
    for root in candidates:
        if os.path.isdir(os.path.join(root, _GPU_REL)):
            return root
    for root in candidates:
        if os.path.isfile(os.path.join(root, _PUNCT_REL)):
            return root
    return candidates[0]


_ROOT = voice_typer_root()
_GPU = os.path.join(_ROOT, "voice_typer_work", "gpu_v3")

# Qwen 使用 Windows Python310 实际安装路径；Whisper 使用该引擎自带 venv。
# 两者都可用独立环境变量覆盖（只指定本地可执行文件路径，不接收任何用户数据）。
_DEFAULT_PYTHON = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "Programs", "Python", "Python310", "python.exe")
_DEFAULT_ENGINE = os.path.join(_GPU, "qwen", "engine.py")
_DEFAULT_WHISPER_PYTHON = os.path.join(
    _GPU, "whisper", "venv", "Scripts", "python.exe")
_DEFAULT_WHISPER_ENGINE = os.path.join(_GPU, "whisper", "engine.py")

LOCAL_PROVIDERS = ("local", "whisper")

# 两套引擎独立可覆盖；环境变量只用来指定本地文件路径，不接收任何用户数据。
_ENGINE_SPECS = {
    "local": {
        "python_env": "VOICE_TYPER_QWEN_PYTHON",
        "engine_env": "VOICE_TYPER_QWEN_ENGINE",
        "python": _DEFAULT_PYTHON,
        "engine": _DEFAULT_ENGINE,
    },
    "whisper": {
        "python_env": "VOICE_TYPER_WHISPER_PYTHON",
        "engine_env": "VOICE_TYPER_WHISPER_ENGINE",
        "python": _DEFAULT_WHISPER_PYTHON,
        "engine": _DEFAULT_WHISPER_ENGINE,
    },
}

REQUEST_TIMEOUT = 90.0        # 单条识别最长等待；超时即清理进程
START_TIMEOUT = 30.0          # 等待进程启动后立即响应就绪的宽限时间
LOCK_TIMEOUT = 5.0            # 防止并发写坏同一个 stdin


class LocalEngineError(Exception):
    """本地引擎错误。reason 用于界面提示，category 只用于隐私日志。"""

    def __init__(self, reason, category="local_error", detail=""):
        super().__init__(reason)
        self.reason = reason
        self.category = category
        self.detail = str(detail or "")


def _classify_stderr(text):
    """只按固定关键词归类启动失败原因，绝不保存 stderr 原文。"""
    s = (text or "").lower()
    if any(k in s for k in ("cuda", "gpu", "torch", "cudnn")):
        return "本地引擎启动失败（GPU/推理环境异常）", "stderr_gpu"
    if any(k in s for k in ("model", "权重", "checkpoint", "download", "huggingface")):
        return "本地引擎启动失败（模型不可用）", "stderr_model"
    if any(k in s for k in ("module", "import", "dependency", "package", "numpy", "dll")):
        return "本地引擎启动失败（缺少依赖）", "stderr_dependency"
    if any(k in s for k in ("permission", "access", "denied")):
        return "本地引擎启动失败（权限不足）", "stderr_permission"
    return "本地引擎启动失败", "stderr_other"


def _classify_engine_error(text):
    """后端 error 字段 -> 简短提示；不把可能含内容的原文写进日志。"""
    s = (text or "").lower()
    if any(k in s for k in ("model", "权重", "checkpoint", "load")):
        return "本地模型加载失败", "engine_model"
    if any(k in s for k in ("cuda", "gpu", "memory", "显存", "out of memory", "oom")):
        return "本地推理资源不足", "engine_resource"
    if any(k in s for k in ("wav", "audio", "format", "decode", "采样率")):
        return "本地音频读取失败", "engine_audio"
    if any(k in s for k in ("dependency", "module", "import", "package")):
        return "本地引擎缺少依赖", "engine_dependency"
    if any(k in s for k in ("timeout", "超时")):
        return "本地识别超时", "engine_timeout"
    return "本地识别失败", "engine_error"


class QwenLocalEngine:
    """线程安全的常驻进程封装；进程异常后自动清理，下次调用重新启动。

    pid 只选择本地 Python/引擎路径；两款引擎的进程协议完全一致。
    """

    def __init__(self, python_exe=None, engine_path=None, timeout=REQUEST_TIMEOUT, pid=None):
        spec = _ENGINE_SPECS.get(pid) if pid in _ENGINE_SPECS else _ENGINE_SPECS["local"]
        self.pid = pid or "local"
        self.python_exe = (python_exe or os.environ.get(spec["python_env"])
                           or spec["python"])
        self.engine_path = (engine_path or os.environ.get(spec["engine_env"])
                            or spec["engine"])
        self.timeout = float(timeout)
        self._lock = threading.RLock()
        self._proc = None
        self._reader = None
        self._responses = queue.Queue()
        self._stderr_tail = []
        self._generation = 0
        self._closed = False

    # ---------- 进程生命周期 ----------
    def _spawn(self):
        if not os.path.isfile(self.python_exe):
            raise LocalEngineError("找不到本地 Python", "missing_python")
        if not os.path.isfile(self.engine_path):
            raise LocalEngineError("找不到本地识别引擎", "missing_engine")
        flags = 0
        startup = None
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = 0
        try:
            proc = subprocess.Popen(
                [self.python_exe, "-X", "utf8", "-u", self.engine_path],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=flags, startupinfo=startup, close_fds=True)
        except Exception:
            raise LocalEngineError("本地引擎无法启动", "spawn_failed")

        self._generation += 1
        self._proc = proc
        responses = queue.Queue()
        stderr_tail = []
        self._responses = responses
        self._stderr_tail = stderr_tail
        self._reader = threading.Thread(target=self._read_loop,
                                        args=(proc, responses, self._generation), daemon=True)
        self._reader.start()
        threading.Thread(target=self._drain_stderr,
                         args=(proc, stderr_tail), daemon=True).start()

    def _read_loop(self, proc, responses, generation):
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    responses.put((generation, line))
        except Exception:
            pass
        finally:
            responses.put((generation, None))   # EOF：让等待方立即失败，不必等满超时

    def _drain_stderr(self, proc, stderr_tail):
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    stderr_tail.append(line[:200])
                    del stderr_tail[:-3]
        except Exception:
            pass

    def _is_alive(self):
        return self._proc is not None and self._proc.poll() is None

    def _ensure_started(self):
        if self._closed:
            raise LocalEngineError("本地引擎已关闭", "closed")
        if self._is_alive():
            return
        self._kill_locked()
        self._spawn()

    def _kill_locked(self):
        """只清理本对象自己启动的子进程，不碰其他进程。"""
        proc, self._proc = self._proc, None
        self._generation += 1
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except Exception:
                pass

    # ---------- 对外接口 ----------
    def warmup(self):
        """提前启动/确认常驻进程；不发送任何数据、不发网络请求。"""
        with self._lock:
            t0 = time.perf_counter()
            self._ensure_started()
            time.sleep(0.02)     # 给进程一个极短窗口暴露启动失败
            if not self._is_alive():
                reason, category = _classify_stderr(" ".join(self._stderr_tail))
                self._kill_locked()
                raise LocalEngineError(reason, category)
            return int((time.perf_counter() - t0) * 1000)

    def transcribe(self, wav_path):
        """传入绝对路径，返回识别文字；超时/异常时清理进程并准确报错。"""
        if not wav_path or not os.path.isabs(wav_path) or not os.path.isfile(wav_path):
            raise LocalEngineError("录音文件不可用", "bad_wav_path")
        if not self._lock.acquire(timeout=LOCK_TIMEOUT):
            raise LocalEngineError("本地引擎忙", "busy")
        try:
            self._ensure_started()
            proc = self._proc
            generation = self._generation
            line = wav_path.replace("\r", " ").replace("\n", " ") + "\n"
            try:
                proc.stdin.write(line.encode("utf-8"))
                proc.stdin.flush()
            except Exception:
                reason, category = _classify_stderr(" ".join(self._stderr_tail))
                self._kill_locked()
                raise LocalEngineError(reason, category)

            try:
                gen, payload = self._responses.get(timeout=self.timeout)
            except queue.Empty:
                self._kill_locked()
                raise LocalEngineError("本地识别超时", "timeout")

            if gen != generation:      # 超时重启后的旧响应，直接丢弃
                raise LocalEngineError("本地引擎已重启，请重试", "stale_response")
            if payload is None or proc.poll() is not None:
                self._kill_locked()
                time.sleep(0.02)       # 给 stderr 归类留极短窗口
                reason, category = _classify_stderr(" ".join(self._stderr_tail))
                raise LocalEngineError(reason, category)

            try:
                data = json.loads(payload)
            except Exception:
                raise LocalEngineError("本地引擎返回格式错误", "bad_response")
            if not isinstance(data, dict):
                raise LocalEngineError("本地引擎返回格式错误", "bad_response")
            if "error" in data:
                text = str(data.get("error") or "").strip()
                reason, category = _classify_engine_error(text)
                raise LocalEngineError(reason, category, detail=text[:200])
            if "text" not in data or not isinstance(data["text"], str):
                raise LocalEngineError("本地引擎返回格式错误", "bad_response")
            text = data["text"]
            return text if text.strip() else ""
        finally:
            self._lock.release()

    def health_check(self):
        """本地自测：只启动一次进程并确认存活，不读配置、不录音、不联网。"""
        with self._lock:
            try:
                self._ensure_started()
                time.sleep(0.1)
                if not self._is_alive():
                    reason, _ = _classify_stderr(" ".join(self._stderr_tail))
                    self._kill_locked()
                    return False, reason
                return True, "本地引擎可启动"
            except LocalEngineError as e:
                return False, e.reason

    def close(self):
        """关闭常驻进程、释放显存；可重复调用。"""
        with self._lock:
            self._closed = True
            self._kill_locked()


class LocalEngineManager:
    """本地模型切换：切走释放旧引擎显存，切回按需重建，预热异步且不回退云端。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._engines = {}
        self._all_engines = []       # 记录所有创建过的引擎，退出时兜底清理
        self._desired = None
        self._generation = 0
        self._closed = False
        atexit.register(self.close)

    def _engine_locked(self, pid):
        eng = self._engines.get(pid)
        if eng is None:
            eng = QwenLocalEngine(pid=pid)
            self._engines[pid] = eng
            self._all_engines.append(eng)
        return eng

    @staticmethod
    def _close_engine(eng):
        try:
            eng.close()
        except Exception:
            pass

    def _warmup_async(self, pid, eng, token):
        with self._lock:
            if self._closed or self._desired != pid or self._generation != token:
                return                      # 已切走：绝不复活旧引擎
        try:
            eng.warmup()
        except Exception:
            pass                            # 失败只在真正识别时报，不回退云端

    def set_active(self, pid):
        """设置当前本地模型；云端传 None。先释放旧引擎再异步预热新引擎。"""
        if pid not in _ENGINE_SPECS:
            pid = None
        with self._lock:
            if self._closed:
                return False
            if pid == self._desired:
                eng = self._engines.get(pid)
                token = self._generation
                olds = []
            else:
                self._generation += 1
                token = self._generation
                self._desired = pid
                olds = [e for p, e in self._engines.items() if p != pid]
                eng = self._engine_locked(pid) if pid else None
                self._engines = {pid: eng} if pid else {}
        if olds or eng is not None:
            def release_then_warm():
                for old in olds:            # 先释放显存，避免两款模型同时占卡
                    self._close_engine(old)
                if eng is not None:
                    self._warmup_async(pid, eng, token)
            threading.Thread(target=release_then_warm, daemon=True).start()
        return True

    def _pick(self, pid=None):
        with self._lock:
            if pid is None:
                pid = self._desired or "local"   # 兼容旧调用方式
            if pid not in _ENGINE_SPECS:
                raise LocalEngineError("识别模型不可用", "bad_provider")
            if self._closed:
                raise LocalEngineError("本地引擎已关闭", "closed")
            return self._engine_locked(pid)

    def transcribe(self, wav_path, pid=None):
        return self._pick(pid).transcribe(wav_path)

    def warmup(self, pid=None):
        eng = self._pick(pid)
        try:
            return eng.warmup()
        except LocalEngineError:
            raise

    def health_check(self, pid=None):
        return self._pick(pid).health_check()

    def close(self):
        """程序退出时关闭全部本地进程；可重复调用。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._generation += 1
            engines = list(self._all_engines)
            self._engines.clear()
        for eng in engines:
            self._close_engine(eng)


_MANAGER = None
_MANAGER_LOCK = threading.Lock()


def shared_engine():
    """全局本地引擎管理器（供 UI 调用）；不读取任何用户配置。"""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = LocalEngineManager()
        return _MANAGER
