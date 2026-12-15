# -*- coding: utf-8 -*-
"""本机标点建议客户端。

只和本机常驻标点进程通信：隐藏启动，stdin 每行一个 JSON 请求
{"text": "原文"}，stdout 每行一个 JSON 应答 {"text": "建议"} 或
{"error": "..."}。不联网、不写文件、不记录任何文字；超时/崩溃/格式异常
一律回原文。线程安全复用同一个子进程。
"""
import atexit
import json
import os
import queue
import subprocess
import sys
import threading

from qwen_local_engine import voice_typer_root

FIRST_TIMEOUT = 6.0      # 新建进程后的第一次请求：允许模型加载
NEXT_TIMEOUT = 3.0       # 常驻进程复用请求
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_PY_REL = os.path.join("Programs", "Python", "Python310", "python.exe")
_ENGINE_REL = os.path.join("voice_typer_work", "punct_v1", "engine", "engine.py")


def default_python_path():
    """Windows Python310 实际安装路径；找不到就返回空串，调用方回原文。"""
    local = os.environ.get("LOCALAPPDATA") or ""
    if not local:
        return ""
    return os.path.abspath(os.path.join(local, _PY_REL))


def default_engine_path():
    """相对项目根的引擎路径；支持源码、exe 目录及 dist 父级。"""
    return os.path.join(voice_typer_root(), _ENGINE_REL)


def _child_env():
    """只传运行必需的最小环境，绝不把凭据/APPDATA/用户目录传给模型。"""
    env = {}
    for name in ("SystemRoot", "PATH", "PATHEXT"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class _Client:
    def __init__(self, python_path=None, engine_path=None):
        self._python_path = python_path
        self._engine_path = engine_path
        self._lock = threading.RLock()
        self._proc = None
        self._first = True

    def suggest(self, text):
        with self._lock:
            try:
                return self._ask_locked(text)
            except Exception:
                self._close_locked()
                return text

    def close(self):
        with self._lock:
            self._close_locked()

    def _spawn_locked(self):
        py = self._python_path or default_python_path()
        engine = self._engine_path or default_engine_path()
        if not py or not engine:
            return None
        if not os.path.isfile(py) or not os.path.isfile(engine):
            return None
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = 0
        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "env": _child_env(),
            "cwd": os.path.dirname(engine),
            "startupinfo": info,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = _NO_WINDOW
        try:
            proc = subprocess.Popen([py, "-X", "utf8", "-u", engine], **kwargs)
        except Exception:
            return None
        self._proc = proc
        self._first = True
        return proc

    def _close_locked(self):
        proc = self._proc
        self._proc = None
        self._first = True
        if proc is None:
            return
        try:
            alive = proc.poll() is None
        except Exception:
            alive = False
        if alive:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass
        # 进程先退出，read_one 的 readline 才会收到 EOF；此时再关流，避免互锁。
        for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def _ask_locked(self, text):
        proc = self._proc
        try:
            alive = proc is not None and proc.poll() is None
        except Exception:
            alive = False
        if not alive:
            self._close_locked()
            proc = self._spawn_locked()
            if proc is None:
                return text
        timeout = FIRST_TIMEOUT if self._first else NEXT_TIMEOUT
        self._first = False

        try:
            line_in = json.dumps({"text": text}, ensure_ascii=False) + "\n"
            proc.stdin.write(line_in)
            proc.stdin.flush()
        except Exception:
            self._close_locked()
            return text

        box = queue.Queue(maxsize=1)

        def read_one():
            try:
                line = proc.stdout.readline()
            except Exception:
                line = None
            try:
                box.put_nowait(line)
            except Exception:
                pass

        threading.Thread(target=read_one, daemon=True).start()
        try:
            line_out = box.get(timeout=timeout)
        except queue.Empty:
            self._close_locked()
            return text

        if not isinstance(line_out, str) or not line_out:
            self._close_locked()
            return text
        try:
            data = json.loads(line_out)
        except Exception:
            self._close_locked()
            return text
        if not isinstance(data, dict) or "error" in data or "text" not in data:
            self._close_locked()
            return text
        answer = data["text"]
        if not isinstance(answer, str) or not answer:
            self._close_locked()
            return text
        return answer


_CLIENT = _Client()


def suggest(text):
    """给 punctuate 的建议函数：任何本地故障都原样返回输入。"""
    if not isinstance(text, str) or not text:
        return text
    try:
        return _CLIENT.suggest(text)
    except Exception:
        try:
            _CLIENT.close()
        except Exception:
            pass
        return text


def close():
    """退出时清理本客户端启动的子进程。"""
    try:
        _CLIENT.close()
    except Exception:
        pass


atexit.register(close)
