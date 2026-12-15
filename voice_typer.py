# -*- coding: utf-8 -*-
"""单独轻按左 Ctrl 开始/结束录音 -> 所选识别模型 -> 文字直接粘贴到当前输入框。

可选模型：Cloudflare · Whisper Turbo / Groq · Whisper V3 /
本地 · Qwen3-ASR GPU / 本地 · Whisper Large V3 GPU 量化。
选本地时识别在本机 GPU 常驻推理进程中完成；选云端时音频上传到对应平台。
每次识别的文字会存进本地 SQLite，保留 15 天，可点托盘图标查看/复制。

运行前:  pip install -r voice_typer_requirements.txt
运行:    python voice_typer.py
"""
import os
import re
import math
import time
import wave
import tempfile
import threading
import queue
import sys
import sqlite3
import datetime
import atexit
import json
import traceback
from ctypes import wintypes

PREVIEW = "--preview-overlay" in sys.argv

# pythonw 启动时没有控制台，出错写进日志文件方便排查
_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_typer_error.log")
def _excepthook(t, v, tb):
    with open(_LOG, "w", encoding="utf-8") as f:
        f.write("".join(traceback.format_exception(t, v, tb)))
sys.excepthook = _excepthook

import numpy as np
import sounddevice as sd
import pyautogui
pyautogui.PAUSE = 0          # 去掉默认 0.1 秒停顿，粘贴不走 pyautogui 也用不到
import pyperclip
import tkinter as tk
import customtkinter as ctk
from pynput import keyboard
from qwen_local_engine import LOCAL_PROVIDERS, LocalEngineError, shared_engine
from voice_cloud import transcribe as cloud_transcribe, cloud_ready

# ---------------- 配置 ----------------
SELF_TEST = "--self-test" in sys.argv
SELF_TEST_LOCAL = "--self-test-local" in sys.argv
TEST_FILE = ""
if "--test-file" in sys.argv:
    _i = sys.argv.index("--test-file")
    TEST_FILE = sys.argv[_i + 1] if _i + 1 < len(sys.argv) else ""


def config_dir():
    """日志/历史目录：Windows 用 APPDATA，macOS 用 Application Support，其他用 ~/.voice_typer。"""
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "voice_typer")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/voice_typer")
    return os.path.expanduser("~/.voice_typer")


# ---------------- Groq 首次密钥设置：环境变量 -> 本机 config.json -> 输入框 ----------------
# 沿用旧版首次运行输入方式；不把 key 传给日志/界面提示/网络以外的任何组件。
def _save_groq_key(key):
    """只保存 key 到本机 config.json，保留已有字段；原子替换，不写日志。"""
    directory = config_dir()
    path = os.path.join(directory, "config.json")
    data = {}
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    data["api_key"] = key
    tmp = path + ".tmp"
    try:
        os.makedirs(directory, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def ensure_groq_key():
    """选中 Groq 且无凭据时弹本机输入框；取消/留空不改配置，不回退其他模型。"""
    if PREVIEW or SELF_TEST or SELF_TEST_LOCAL or TEST_FILE:
        return False
    try:
        if cloud_ready("groq"):
            return True
    except Exception:
        return False

    result = [False]
    dialog = ctk.CTkToplevel(root)
    dialog.title("首次运行：填写 Groq API key")
    dialog.resizable(False, False)
    # 主窗在托盘模式下已 withdraw；隐藏父窗的 transient 会让对话框不显示或 grab 失效。
    try:
        if root.winfo_viewable():
            dialog.transient(root)
    except Exception:
        pass
    dialog.withdraw()   # 先构造，映射完成后再显示并抢焦点

    frame = ctk.CTkFrame(dialog, corner_radius=12)
    frame.grid(row=0, column=0, padx=18, pady=18, sticky="nsew")
    frame.columnconfigure(1, weight=1)
    ctk.CTkLabel(
        frame, text="请粘贴 Groq API key（只保存在本机配置文件）",
        justify="left",
    ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(4, 10))
    entry = ctk.CTkEntry(frame, show="*", width=320)
    entry.grid(row=1, column=0, columnspan=2, sticky="ew")
    entry.focus_set()

    def confirm():
        value = entry.get().strip()
        if value:
            result[0] = _save_groq_key(value)
        dialog.destroy()

    def cancel():
        dialog.destroy()

    ctk.CTkButton(
        frame, text="保存", command=confirm, width=100,
    ).grid(row=2, column=0, padx=(0, 6), pady=(14, 2))
    ctk.CTkButton(
        frame, text="取消", command=cancel, width=100, fg_color="transparent",
    ).grid(row=2, column=1, padx=(6, 0), pady=(14, 2))
    entry.bind("<Return>", lambda _event: confirm())
    dialog.bind("<Escape>", lambda _event: cancel())
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    def activate():
        """等窗口真正映射后再置顶、聚焦、grab，避免抢不到模态焦点。"""
        try:
            if not dialog.winfo_exists():
                return
            dialog.attributes("-topmost", True)
            dialog.deiconify()
            dialog.update_idletasks()
            dialog.lift()
            dialog.focus_force()
            entry.focus_force()
            dialog.grab_set()
        except Exception:
            pass

    dialog.after(50, activate)
    try:
        dialog.wait_window()
    except Exception:
        pass
    return result[0]


# ---------------- 识别模型选择（独立文件，不碰任何现有配置） ----------------
# 四项：两个云端 + 两个本地 GPU；默认仍是 cloudflare，配置文件内容格式不变。
PROVIDER_ORDER = ("cloudflare", "groq", "local", "whisper")
PROVIDER_LABELS = {
    "cloudflare": "Cloudflare · Turbo",
    "groq": "Groq · V3",
    "local": "本地 · Qwen3 GPU",
    "whisper": "本地 · Whisper GPU",
}
PROVIDER_HINTS = {
    "cloudflare": "上传至 Cloudflare · Whisper Turbo",
    "groq": "上传至 Groq · Whisper V3",
    "local": "本地 GPU · Qwen3-ASR · 音频不离开本机",
    "whisper": "本地 GPU · Whisper Large V3 量化 · 音频不离开本机",
}
PROVIDER_SHORT = {
    "cloudflare": "Cloudflare", "groq": "Groq",
    "local": "本地 Qwen3", "whisper": "本地 Whisper",
}
PROVIDER_COLORS = {
    "cloudflare": "#e8873a", "groq": "#7c6cff",
    "local": "#2f9e63", "whisper": "#1f9aa8",
}
PROVIDER_HOVER = {
    "cloudflare": "#cf7330", "groq": "#6a58e8",
    "local": "#278653", "whisper": "#187f8b",
}
DEFAULT_PROVIDER = "cloudflare"


def provider_path():
    return os.path.join(config_dir(), "asr_provider.txt")


def read_provider():
    """只读纯英文 ID；文件缺失/损坏一律回默认值，不写任何其他配置。"""
    try:
        with open(provider_path(), "r", encoding="utf-8-sig") as f:
            value = f.read().strip()
        if value in PROVIDER_ORDER:
            return value
    except (OSError, ValueError):
        pass
    return DEFAULT_PROVIDER


def write_provider(pid):
    """同目录临时文件 + os.replace 原子写；UTF-8 无 BOM，内容只有英文 ID。"""
    if pid not in PROVIDER_ORDER:
        return False
    path = provider_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(pid)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


# 自测模式只查代码与合成样例：不读取真实配置，不创建/预热任何本地引擎。
asr_provider = DEFAULT_PROVIDER
active_provider = asr_provider      # 录音开始时捕获，处理全程不变
_provider_notice = [""]
_hint_token = 0
# ---------------------------------------------------------------

ENGINE = None
if not (SELF_TEST or SELF_TEST_LOCAL):
    # 正常模式（含 --test-file）读取 provider；只有普通启动才提前预热。
    asr_provider = read_provider()
    active_provider = asr_provider
    ENGINE = shared_engine()
    atexit.register(ENGINE.close)
    if not TEST_FILE and asr_provider in LOCAL_PROVIDERS:
        ENGINE.set_active(asr_provider)

TAP_KEY = "ctrl_l"          # 单独轻按左 Ctrl：开始/结束录音
TAP_MAX_HOLD = 0.4          # 按下到松开不超过 0.4 秒、中间没按别的键才算轻按
MIN_RECORD_S = 0.5          # 比这还短的录音当成误触：不上传、不粘贴
HISTORY_HOTKEY = "<ctrl>+<alt>+h"   # 直接打开历史窗口
HISTORY_DAYS = 15           # 历史保留天数
# --------------------------------------

# 只允许一个实例，重复双击不会开两个热键监听；预览模式跳过
import ctypes
if not (PREVIEW or SELF_TEST or SELF_TEST_LOCAL or TEST_FILE):
    _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\VoiceTyperSingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:
        sys.exit(0)

sr = 16000
if not (SELF_TEST or SELF_TEST_LOCAL or TEST_FILE):
    try:
        sr = int(sd.query_devices(kind="input")["default_samplerate"])
    except Exception:
        sr = 16000

if SELF_TEST or SELF_TEST_LOCAL:
    APP_DIR = ""
    RUN_LOG = ""
else:
    APP_DIR = config_dir()
    os.makedirs(APP_DIR, exist_ok=True)
    RUN_LOG = os.path.join(APP_DIR, "run.log")
_LOG_LOCK = threading.Lock()


def log(msg):
    """只写时间和数字，绝不写识别文字或 API key。"""
    if TEST_FILE:
        return   # --test-file 的每一步只打印到控制台，不进 run.log
    try:
        line = (time.strftime("%Y-%m-%d %H:%M:%S")
                + ".%03d | " % (int(time.time() * 1000) % 1000) + str(msg) + "\n")
        with _LOG_LOCK:
            try:
                if os.path.getsize(RUN_LOG) > 1024 * 1024:
                    with open(RUN_LOG, "rb") as f:
                        f.seek(-204800, os.SEEK_END)
                        tail = f.read()
                    with open(RUN_LOG, "wb") as f:
                        f.write(tail)
            except OSError:
                pass
            with open(RUN_LOG, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


_PUNCT_MARKS = "，。！？；：、,.!?;:"
_SELF_TEST_PUNCT = "，。！？、；："   # voice_punct 允许新增的标点
_PUNCT_FUNCS = None


def _punct_funcs():
    """延迟导入本地补标点模块，缺模块也不影响识别主链。"""
    global _PUNCT_FUNCS
    if _PUNCT_FUNCS is None:
        from voice_punct import punctuate
        from voice_punct_client import suggest
        _PUNCT_FUNCS = (punctuate, suggest)
    return _PUNCT_FUNCS


def _punct_count(text):
    return sum(text.count(mark) for mark in _PUNCT_MARKS)


def normalize_transcript(text):
    """只调用本机补标点；任何异常或超时都回原文，日志只记耗时和新增标点数。"""
    if not isinstance(text, str) or not text.strip():
        return text
    t0 = time.perf_counter()
    try:
        punctuate, suggest = _punct_funcs()
        result = punctuate(text, suggest)
        if not isinstance(result, str):
            raise TypeError("punctuation result is not text")
        added = max(0, _punct_count(result) - _punct_count(text))
        log("punct ms=%d added=%d" % (int((time.perf_counter() - t0) * 1000), added))
        return result
    except Exception:
        log("punct_error")
        return text


def transcribe_audio(pid, path):
    """唯一识别入口：两款本地模型走各自的 GPU 常驻进程，云端只用对应 provider，绝不互相回退。"""
    if pid in LOCAL_PROVIDERS:
        return ENGINE.transcribe(path, pid)
    if pid not in ("cloudflare", "groq"):
        raise LocalEngineError("识别模型不可用", "bad_provider")
    try:
        ready = bool(cloud_ready(pid))
    except Exception:
        ready = False
    if not ready:
        raise LocalEngineError(
            "缺少%s凭据，已保留所选模型（不回退）" % PROVIDER_SHORT[pid],
            "missing_credentials")
    return cloud_transcribe(pid, path)


def run_test_file(path):
    """--test-file：文件 -> 当前所选模型（与录音处理同一条链）-> 控制台；不写日志/历史/剪贴板。"""
    if not os.path.isfile(path):
        print("test-file: 文件不存在")
        return 1
    abs_path = os.path.abspath(path)
    try:
        size = os.path.getsize(abs_path)
    except OSError:
        size = 0
    pid = asr_provider
    print("test-file: provider=%s bytes=%d" % (pid, size))
    t0 = time.perf_counter()
    try:
        raw = transcribe_audio(pid, abs_path)
    except LocalEngineError as e:
        print("test-file: error=%s" % e.category)
        return 1
    except Exception:
        print("test-file: 识别异常")
        return 1
    print("asr ms=%d" % int((time.perf_counter() - t0) * 1000))
    final = normalize_transcript(raw)
    print("FINAL: %s" % final)
    return 0


def _punctuation_only_added(original, result):
    """结果必须完整保留原文，新增字符只能是允许的中文标点。"""
    if not isinstance(result, str):
        return False
    pos = 0
    extra = []
    for ch in result:
        if pos < len(original) and ch == original[pos]:
            pos += 1
        else:
            extra.append(ch)
    return pos == len(original) and all(ch in _SELF_TEST_PUNCT for ch in extra)


_SELF_TEST_SAMPLES = (
    ("今天天气不错我们出去走走", "今天天气不错，我们出去走走。"),
    ("明天下午三点开会请准时", "明天下午三点，开会请准时。"),
    ("先开会，再吃饭", "先开会，再吃饭。"),
)


def run_offline_self_test():
    """CI 自测：四项模型定义、模块导入、合成标点样例；无配置/密钥/音频/GPU。"""
    expected_ids = ("cloudflare", "groq", "local", "whisper")
    if (tuple(PROVIDER_ORDER) != expected_ids
            or any(pid not in PROVIDER_LABELS or pid not in PROVIDER_HINTS
                   or pid not in PROVIDER_SHORT or pid not in PROVIDER_COLORS
                   or pid not in PROVIDER_HOVER for pid in expected_ids)
            or DEFAULT_PROVIDER not in PROVIDER_ORDER
            or set(LOCAL_PROVIDERS) - set(PROVIDER_ORDER)):
        print("self-test: provider check failed")
        return 1

    try:
        punctuate, suggest = _punct_funcs()
    except Exception:
        print("self-test: import check failed")
        return 1
    if not callable(punctuate) or not callable(suggest):
        print("self-test: import check failed")
        return 1
    print("self-test: four providers and imports ok")

    for original, expected in _SELF_TEST_SAMPLES:
        try:
            result = punctuate(original, lambda _text, _out=expected: _out)
        except Exception:
            print("self-test: punctuation case error")
            return 1
        if result != expected or not _punctuation_only_added(original, result):
            print("self-test: punctuation-only check failed")
            return 1

    fallback_text = _SELF_TEST_SAMPLES[0][0]
    def _raise_suggestion(_text):
        raise RuntimeError("synthetic test error")

    bad_suggestions = (
        _raise_suggestion,
        lambda _text: None,
        lambda _text: "今天天气不错我们出去吃面。",
    )
    for bad in bad_suggestions:
        try:
            result = punctuate(fallback_text, bad)
        except Exception:
            print("self-test: fallback error")
            return 1
        if result != fallback_text:
            print("self-test: fallback check failed")
            return 1

    print("self-test: punctuation-only and fallback checks ok")
    print("self-test: OK (offline)")
    return 0


def run_local_engine_self_test():
    """可选：显式检查两款本地引擎是否可启动；需要 GPU、模型与本机引擎文件。"""
    engine = shared_engine()
    all_ok = True
    try:
        for pid in LOCAL_PROVIDERS:
            engine.set_active(pid)
            ok, reason = engine.health_check(pid)
            all_ok = all_ok and ok
            print("self-test-local %s: %s" % (pid, reason))
    finally:
        engine.set_active(None)
        engine.close()
    return 0 if all_ok else 1


if TEST_FILE:
    sys.exit(run_test_file(TEST_FILE))
if SELF_TEST_LOCAL:
    sys.exit(run_local_engine_self_test())
if SELF_TEST:
    sys.exit(run_offline_self_test())


# ---------------- 提示音：常驻静音输出流 + 内存波形 ----------------
def bundled_sound_path():
    """打包后的提示音在 sys._MEIPASS 下，源码运行时在脚本同目录的 assets/sounds。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = sys._MEIPASS
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "assets", "sounds", "start.wav")


SOUND_PATH = bundled_sound_path()
if not os.path.isfile(SOUND_PATH):
    SOUND_PATH = os.path.join(APP_DIR, "voice_start.wav")
_RAW = None          # 原始 wav，float32 (frames, channels)
_RAW_SR = 0
_OUT = None          # 常驻输出流
_OUT_SR = 0
_OUT_CH = 1
_SOUND = None        # 重采样后待播的样本
_SOUND_POS = 0
_SOUND_LOCK = threading.Lock()
_SOUND_METHOD = "winsound"


def _load_start_sound():
    global _RAW, _RAW_SR
    try:
        with wave.open(SOUND_PATH, "rb") as wf:
            rate, ch, width, n = (wf.getframerate(), wf.getnchannels(),
                                  wf.getsampwidth(), wf.getnframes())
            raw = wf.readframes(n)
        if width == 2:
            arr = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif width == 4:
            arr = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
        else:
            raise ValueError("unsupported sample width")
        arr = arr.reshape(-1, ch)
        _RAW, _RAW_SR = arr, rate
        log("sound_loaded sr=%d ch=%d frames=%d" % (rate, ch, len(arr)))
        return True
    except Exception as e:
        log("sound_load_error %s" % type(e).__name__)
        return False


def _prepare_sound(out_sr, out_ch):
    if _RAW is None:
        return None
    arr = _RAW
    if _RAW_SR != out_sr:
        count = int(round(len(arr) * out_sr / _RAW_SR))
        src = np.arange(len(arr), dtype=np.float64)
        dst = np.linspace(0, len(arr) - 1, count)
        arr = np.stack([np.interp(dst, src, arr[:, c]) for c in range(arr.shape[1])], axis=1)
    if arr.shape[1] < out_ch:
        arr = np.repeat(arr[:, :1], out_ch, axis=1)
    else:
        arr = arr[:, :out_ch]
    return np.ascontiguousarray((arr * 0.9).astype(np.float32))


def _out_cb(outdata, frames, time_info, status):
    global _SOUND_POS
    outdata[:] = 0.0
    try:
        with _SOUND_LOCK:
            sound, pos = _SOUND, _SOUND_POS
        if sound is None or pos >= len(sound):
            return
        n = min(frames, len(sound) - pos)
        outdata[:n] = sound[pos:pos + n]
        with _SOUND_LOCK:
            _SOUND_POS = pos + n
    except Exception:
        pass


def _open_output():
    """常驻输出流：优先 WASAPI 低延迟（约 3ms），失败退 MME，再退 winsound。"""
    global _OUT, _OUT_SR, _OUT_CH, _SOUND, _SOUND_METHOD
    if _RAW is None:
        _SOUND_METHOD = "winsound"
        return False

    def open_stream(dev_idx, blocksize):
        dev = sd.query_devices(dev_idx)
        out_sr = int(dev["default_samplerate"])
        out_ch = max(1, min(int(dev["max_output_channels"]), 8))
        sound = _prepare_sound(out_sr, out_ch)
        kw = dict(device=dev_idx, samplerate=out_sr, channels=out_ch,
                  dtype="float32", latency="low", callback=_out_cb)
        if blocksize:
            kw["blocksize"] = blocksize
        stream = None
        try:
            stream = sd.OutputStream(**kw)
            stream.start()
        except Exception:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            raise
        return stream, dev, out_sr, out_ch, sound

    def commit(stream, dev, out_sr, out_ch, sound, api_name, blocksize):
        global _OUT, _OUT_SR, _OUT_CH, _SOUND, _SOUND_METHOD
        _OUT, _OUT_SR, _OUT_CH, _SOUND = stream, out_sr, out_ch, sound
        _SOUND_METHOD = "sounddevice"
        latency = float(getattr(stream, "latency", 0.0) or 0.0)
        log("sound_output_open hostapi=%s device=%s sr=%d ch=%d latency=%.3f blocksize=%d"
            % (api_name, dev["name"], out_sr, out_ch, latency, blocksize or 0))
        return True

    # 1) Windows WASAPI 默认输出：MME 的默认延迟约 90~180ms，声音会明显晚于提示框
    try:
        hostapis = sd.query_hostapis()
        api_idx = next((i for i, a in enumerate(hostapis)
                        if "WASAPI" in str(a.get("name", "")).upper()), None)
        if api_idx is not None:
            dev_idx = hostapis[api_idx].get("default_output_device", -1)
            if dev_idx is not None and int(dev_idx) >= 0:
                api_name = hostapis[api_idx]["name"]
                for blocksize in (256, 0):   # 256 打不开就让系统决定
                    try:
                        result = open_stream(int(dev_idx), blocksize)
                    except Exception:
                        continue
                    return commit(result[0], result[1], result[2],
                                  result[3], result[4], api_name, blocksize)
    except Exception:
        pass

    # 2) 退回原来的默认输出设备，但同样要求低延迟
    try:
        dev = sd.query_devices(kind="output")
        result = open_stream(int(dev["index"]), 0)
        api_name = sd.query_hostapis()[dev["hostapi"]]["name"]
        return commit(result[0], result[1], result[2],
                      result[3], result[4], api_name, 0)
    except Exception as e:
        log("sound_output_open_error %s" % type(e).__name__)
        _SOUND_METHOD = "winsound"
        return False


def play_start_sound():
    """开麦之前调用：常驻流混音播放；流失效时重开一次，再退回 winsound。"""
    global _SOUND_POS, _OUT, _SOUND_METHOD
    t0 = time.perf_counter()
    method = "winsound"
    try:
        if _OUT is not None and not getattr(_OUT, "active", False):
            log("sound_output_restart")
            try:
                _OUT.stop()
                _OUT.close()
            except Exception:
                pass
            _OUT = None
            _open_output()
        if _OUT is not None and getattr(_OUT, "active", False) and _SOUND is not None:
            with _SOUND_LOCK:
                _SOUND_POS = 0
            method = "sounddevice"
        else:
            import winsound
            winsound.PlaySound(SOUND_PATH,
                               winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
    except Exception as e:
        log("sound_error %s" % type(e).__name__)
        try:
            import winsound
            winsound.PlaySound(SOUND_PATH,
                               winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        except Exception:
            pass
    _SOUND_METHOD = method
    log("sound method=%s ms=%d" % (method, int((time.perf_counter() - t0) * 1000)))


# ---------------- 本地历史（SQLite，保留 15 天） ----------------
def history_path():
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "voice_typer", "history.db")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/voice_typer/history.db")
    return os.path.expanduser("~/.voice_typer/history.db")


def init_db():
    path = history_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS transcripts ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "created_at TEXT NOT NULL, text TEXT NOT NULL)")
    cutoff = (datetime.datetime.now() - datetime.timedelta(days=HISTORY_DAYS)).isoformat()
    conn.execute("DELETE FROM transcripts WHERE created_at < ?", (cutoff,))
    conn.commit()
    conn.close()


def insert_transcript(text):
    try:
        conn = sqlite3.connect(history_path(), timeout=5)
        conn.execute("INSERT INTO transcripts (created_at, text) VALUES (?, ?)",
                     (datetime.datetime.now().isoformat(timespec="seconds"), text))
        conn.commit()
        conn.close()
    except Exception as e:
        print("历史写入失败:", e)


def fetch_transcripts(query=""):
    conn = sqlite3.connect(history_path())
    if query:
        rows = conn.execute(
            "SELECT id, created_at, text FROM transcripts WHERE text LIKE ? ORDER BY id DESC",
            (f"%{query}%",)).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, created_at, text FROM transcripts ORDER BY id DESC").fetchall()
    conn.close()
    return rows
# ----------------------------------------------------------------

recording = False
busy = False
chunks = []
level = 0.0
stream = None
events = queue.Queue()
_tray_icon = None


def _refresh_provider_hint():
    hw = globals().get("_history_window")
    if hw is not None:
        hw.refresh_hint()


def _clear_provider_notice(token):
    if token == _hint_token:
        _provider_notice[0] = ""
        _refresh_provider_hint()


def _set_provider_notice(msg):
    """模型栏的短暂提示；只显示固定提示语，不显示任何识别内容。"""
    global _hint_token
    _hint_token += 1
    token = _hint_token
    _provider_notice[0] = msg
    _refresh_provider_hint()
    if msg:
        root.after(2800, lambda: _clear_provider_notice(token))


def sync_provider_ui():
    """模型栏与托盘勾选状态保持一致；只在主线程调用。"""
    hw = globals().get("_history_window")
    if hw is not None:
        hw.sync_provider()
    try:
        if _tray_icon is not None:
            _tray_icon.update_menu()
    except Exception:
        pass


def set_provider(pid, source="ui"):
    """切换模型：录音/处理中直接拒绝；凭据缺失只提示，设置原样保留。"""
    global asr_provider
    if pid not in PROVIDER_ORDER:
        return False
    if recording or busy:
        log("provider_switch blocked=1 source=%s" % source)
        _set_provider_notice("录音或识别中，暂不能切换模型")
        return False
    if not write_provider(pid):
        log("provider_switch write_failed=1")
        _set_provider_notice("模型设置保存失败，保持原设置")
        return False
    changed = int(pid != asr_provider)
    asr_provider = pid
    log("provider_switch ok=1 changed=%d" % changed)
    if pid in LOCAL_PROVIDERS:
        # 切到本地：先释放旧显存，再异步预热目标引擎；不碰云端凭据。
        ENGINE.set_active(pid)
        _set_provider_notice("已切换：" + PROVIDER_HINTS[pid])
    else:
        # 切到云端：释放本地引擎显存，不启动任何本地推理进程。
        ENGINE.set_active(None)
        if pid == "groq":
            ensure_groq_key()
        try:
            ready = bool(cloud_ready(pid))
        except Exception:
            ready = False
        if ready:
            _set_provider_notice("已切换：" + PROVIDER_HINTS[pid])
        else:
            _set_provider_notice("缺少%s凭据，已保留所选模型（不回退）"
                                 % PROVIDER_SHORT[pid])
    sync_provider_ui()
    return True


# ---------------- 底部提示框：单个实例，DPI 感知，Windows 原生圆角 ----------------
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")
root = ctk.CTk()
root.withdraw()
if asr_provider == "groq":
    # 旧版首次运行输入框的等效方式：仅当前确实选中 Groq 时才提醒填 key。
    root.after(200, ensure_groq_key)

LW, LH = 280, 72                       # 逻辑尺寸，两端半圆的面包胶囊
S = float(root.winfo_fpixels("1i")) / 96.0
if S <= 0:
    S = 1.0
W, H = int(round(LW * S)), int(round(LH * S))

BAR_COUNT = 44
PAD_L = 30.0                            # 左右内边距，避开半圆端头
BAR_STEP = (LW - 2 * PAD_L) / BAR_COUNT
CY_STATUS, CY_WAVE = 24.0, 50.0
BG = "#1f2026"
WAVE_REC = "#ff6b6b"


def px(v):
    return int(round(float(v) * S))


class _RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


def _work_area():
    rc = _RECT()
    if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
        return rc.left, rc.top, rc.right, rc.bottom
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


_wa = _work_area()
_x = _wa[0] + (_wa[2] - _wa[0] - W) // 2
_y = _wa[3] - px(24) - H
overlay = tk.Toplevel(root)
overlay.overrideredirect(True)
overlay.attributes("-topmost", True)
overlay.attributes("-alpha", 0.0)
overlay.geometry(f"{W}x{H}+{_x}+{_y}")
canvas = tk.Canvas(overlay, width=W, height=H, bg=BG, highlightthickness=0, bd=0)
canvas.pack(fill="both", expand=True)

halo = canvas.create_oval(0, 0, 0, 0, fill="#5a1f22", outline="")
dot = canvas.create_oval(0, 0, 0, 0, fill="#ff4d4f", outline="")
# Tk 在点距感知进程里会自动按 DPI 放大点数字号，这里保持逻辑字号
FONT_MAIN = ("Microsoft YaHei UI", 10, "bold")
FONT_SMALL = ("Segoe UI", 9)
main_text = canvas.create_text(0, px(CY_STATUS), text="正在录音", anchor="w",
                               font=FONT_MAIN, fill="#f2f3f5")
time_text = canvas.create_text(0, px(CY_STATUS), text="0:00", anchor="w",
                               font=FONT_SMALL, fill="#8b909a")
bars = []
for i in range(BAR_COUNT):
    bx = px(PAD_L + (i + 0.5) * BAR_STEP)
    bars.append(canvas.create_line(bx, px(CY_WAVE), bx, px(CY_WAVE),
                                   fill=WAVE_REC, width=max(1, px(2.5)),
                                   capstyle=tk.ROUND))

overlay_state = "idle"
overlay_visible = False
ani_running = False
level_smooth = 0.0
wave_vals = [0.0] * BAR_COUNT           # 右进左出，44 个时间点
bar_heights = [3.0] * BAR_COUNT
settle_t0 = 0.0
dot_cx, dot_cy = px(34), px(CY_STATUS)
rec_start = time.monotonic()
last_duration_s = 0.0
ui_token = 0
fade_token = 0
hide_token = 0

# 64 位句柄必须声明参数类型，否则 ctypes 默认 c_int 会截断
_LONG_PTR = ctypes.c_ssize_t
_U = ctypes.windll.user32
_G = ctypes.windll.gdi32
_U.GetParent.argtypes = [wintypes.HWND]
_U.GetParent.restype = _LONG_PTR   # 不要返回 None，未创建窗口时是 0
_U.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
_U.GetWindowLongPtrW.restype = _LONG_PTR
_U.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, _LONG_PTR]
_U.SetWindowLongPtrW.restype = _LONG_PTR
_U.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
_U.SetWindowRgn.restype = ctypes.c_int
_G.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
_G.CreateRoundRectRgn.restype = wintypes.HRGN
_U.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ulong,
                           ctypes.c_void_p]


def _top_hwnd():
    child = int(overlay.winfo_id() or 0)
    return int(_U.GetParent(child) or 0) or child


# 真正的顶层句柄：Tk 的 winfo_id() 可能只是子窗口
def apply_overlay_style(report=False):
    try:
        hwnd = _top_hwnd()
        GWL_EXSTYLE = -20
        style = _U.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        _U.SetWindowLongPtrW(hwnd, GWL_EXSTYLE,
                             style | 0x08000000 | 0x00000080 | 0x00000020)
        if report:
            log("overlay_style hwnd_set scale=%.3f" % S)
    except Exception as e:
        if report:
            log("overlay_style_error %s" % type(e).__name__)


_capsule_logged = [False]


def apply_capsule_region():
    """两端完整半圆（体育场形）；每次 deiconify 之后都要再设一次。"""
    try:
        hrgn = _G.CreateRoundRectRgn(0, 0, W + 1, H + 1, H, H)
        if hrgn:
            hwnd = _top_hwnd()
            ok = _U.SetWindowRgn(hwnd, hrgn, True)  # 成功后由系统接管 hrgn
            if not _capsule_logged[0]:
                log("capsule_region hwnd=%d ok=%s" % (hwnd, bool(ok)))
                _capsule_logged[0] = True
    except Exception as e:
        if not _capsule_logged[0]:
            log("capsule_region_error %s" % type(e).__name__)
            _capsule_logged[0] = True


apply_overlay_style(True)
overlay.withdraw()


def _fade(target, steps=8, delay=0.019):
    global fade_token
    fade_token += 1
    token = fade_token
    try:
        start = float(overlay.attributes("-alpha"))
    except Exception:
        start = 0.0

    def step(i):
        if token != fade_token:
            return
        try:
            overlay.attributes("-alpha", start + (target - start) * (i + 1) / steps)
        except Exception:
            pass
        if i + 1 < steps:
            overlay.after(int(delay * 1000), lambda: step(i + 1))

    step(0)


def show_overlay():
    global overlay_visible, ani_running, hide_token
    hide_token += 1                   # 作废上一种状态遗留的定时淡出
    if not overlay_visible:
        overlay_visible = True
        overlay.deiconify()
        apply_overlay_style()
        apply_capsule_region()
        _fade(1.0)
        if not ani_running:
            ani_running = True
            animate()


def hide_overlay(delay_ms=0, fast=False):
    """fast=True：粘贴上屏那一刻立刻收起，不做 1.5/2 秒停留。"""
    global overlay_visible, hide_token
    hide_token += 1
    token = hide_token

    def do_hide():
        global overlay_visible
        if token != hide_token:
            return
        overlay_visible = False            # 动画循环下一帧就停
        _fade(0.0, steps=2 if fast else 8, delay=0.01 if fast else 0.019)

        def finish():
            if token == hide_token:
                try:
                    overlay.withdraw()
                except Exception:
                    pass

        overlay.after(35 if fast else 170, finish)

    if delay_ms:
        overlay.after(delay_ms, do_hide)
    else:
        do_hide()


def _draw_dot(color, halo_color, breathing):
    """状态点固定 8 逻辑像素；光晕 8~14 循环缩放，结束态不呼吸。"""
    if breathing:
        phase = 0.5 + 0.5 * math.sin(time.monotonic() * 2 * math.pi / 1.1)
        outer = 8 + 6 * phase
    else:
        outer = 10
    r = outer * S / 2
    canvas.coords(halo, dot_cx - r, dot_cy - r, dot_cx + r, dot_cy + r)
    canvas.itemconfig(halo, fill=halo_color)
    canvas.itemconfig(dot, fill=color)


def fmt_time(sec):
    sec = max(0, int(sec))
    return "%d:%02d" % (sec // 60, sec % 60)


def _layout_status():
    """状态点 + 主文字 + 计时整体居中，内容离两端半圆至少 30 逻辑像素。"""
    global dot_cx, dot_cy
    mb, tb = canvas.bbox(main_text), canvas.bbox(time_text)
    mw = (mb[2] - mb[0]) if mb else 0
    tw = (tb[2] - tb[0]) if tb else 0
    gap, d = px(8), px(8)
    total = d + gap + mw + (gap + tw if tw else 0)
    left = max(px(30), (W - total) / 2)
    dot_cx, dot_cy = left + d / 2, px(CY_STATUS)
    canvas.coords(dot, dot_cx - d / 2, dot_cy - d / 2,
                  dot_cx + d / 2, dot_cy + d / 2)
    mx = left + d + gap
    canvas.coords(main_text, mx, dot_cy)
    canvas.coords(time_text, mx + mw + gap, dot_cy)


def set_state(state, reason=""):
    """只在主 Tk 线程里调用；保持同一个窗口实例。"""
    global overlay_state, ui_token, settle_t0
    ui_token += 1
    overlay_state = state
    styles = {
        "recording": ("#ff4d4f", "#5a1f22", "正在录音", "0:00", WAVE_REC),
        "recognizing": ("#fbbf24", "#4a3510", "正在识别",
                        fmt_time(last_duration_s), "#fbbf24"),
        "unclear": ("#fbbf24", "#4a3510", "没听清", "", "#3a3d45"),
        "error": ("#ff4d4f", "#5a1f22", "识别失败", reason or "连接失败",
                  "#3a3d45"),
    }
    dot_color, halo_color, label, sub, wave_color = styles[state]
    canvas.itemconfig(dot, fill=dot_color)
    canvas.itemconfig(halo, fill=halo_color)
    canvas.itemconfig(main_text, text=label, fill="#f2f3f5")
    canvas.itemconfig(time_text, text=sub, fill="#8b909a")
    for bar in bars:
        canvas.itemconfig(bar, fill=wave_color)
    if state in ("unclear", "error"):
        settle_t0 = time.monotonic()
    _layout_status()
    show_overlay()
    auto_hide = {"unclear": 1500, "error": 2000}.get(state)
    if not PREVIEW and auto_hide:
        hide_overlay(auto_hide)


def busy_hint():
    """处理中再按热键：短暂提示约 1 秒，然后恢复。"""
    global ui_token
    if overlay_state != "recognizing":
        return
    token = ui_token + 1
    ui_token = token
    canvas.itemconfig(main_text, text="还在识别上一段…")

    def restore():
        if token == ui_token and overlay_state == "recognizing":
            canvas.itemconfig(main_text, text="正在识别")

    overlay.after(1000, restore)


def audio_cb(indata, frames, time_info, status):
    """录音回调：只在 recording=True 时收集音频，并更新音量用于波形动画。"""
    global level
    if recording:
        data = indata.tobytes()
        chunks.append(data)
        arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        level = float(np.sqrt((arr * arr).mean())) if arr.size else 0.0


# 声卡开关很慢，放到单独线程；主线程只更新提示框和播提示音
mic_cmds = queue.Queue()
mic_done = threading.Event()
actual_sr = sr


def mic_worker():
    global stream, actual_sr
    while True:
        cmd = mic_cmds.get()
        if cmd[0] == "quit":
            return
        if cmd[0] == "start":
            t0 = time.perf_counter()
            try:
                stream = sd.InputStream(samplerate=16000, channels=1,
                                        dtype="int16", callback=audio_cb)
                stream.start()
                mode = "16k"
            except Exception:
                try:
                    stream = sd.InputStream(channels=1, dtype="int16", callback=audio_cb)
                    stream.start()
                    mode = "default"
                except Exception as e:
                    log("mic_open_error %s" % type(e).__name__)
                    continue
            actual_sr = int(stream.samplerate)
            log("mic_open mode=%s sr=%d ms=%d" % (
                mode, actual_sr, int((time.perf_counter() - t0) * 1000)))
        elif cmd[0] == "stop":
            t0 = time.perf_counter()
            try:
                if stream is not None:
                    stream.stop()
                    stream.close()
            except Exception as e:
                log("mic_close_error %s" % type(e).__name__)
            finally:
                stream = None
                log("mic_close ms=%d" % int((time.perf_counter() - t0) * 1000))
                cmd[1].set()


def _mix(c1, c2, t):
    """颜色插值：t=0 -> c1，t=1 -> c2。"""
    t = max(0.0, min(1.0, t))
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(x + (y - x) * t) for x, y in zip(a, b))


def _set_bar(i, h_logical):
    x = px(PAD_L + (i + 0.5) * BAR_STEP)
    half = h_logical * S / 2
    canvas.coords(bars[i], x, px(CY_WAVE) - half, x, px(CY_WAVE) + half)


def animate():
    """约 33ms 一帧：录音滚动音量，识别流动正弦，结束态收成灰点。"""
    global ani_running, level_smooth, wave_vals, bar_heights
    if not overlay_visible:
        ani_running = False
        return
    now = time.monotonic()
    if overlay_state == "recording":
        _draw_dot("#ff4d4f", "#5a1f22", True)
        canvas.itemconfig(time_text, text=fmt_time(now - rec_start))
        _layout_status()
        if PREVIEW:
            # 多段起伏，避免整条波浪中间胖胖的单一大鼓包
            env = 0.5 + 0.5 * math.sin(now * 2 * math.pi / 0.42)
            detail = 0.5 + 0.5 * math.sin(now * 2 * math.pi / 0.29 + 1.2)
            target = min(1.0, 0.22 + 0.62 * env + 0.16 * detail)
        else:
            target = min(1.0, math.sqrt(level / 2200.0))  # 小声也有起伏
        level_smooth += (target - level_smooth) * (0.55 if target > level_smooth else 0.12)
        wave_vals.pop(0)
        wave_vals.append(level_smooth)
        for i, v in enumerate(wave_vals):
            h = 3.0 + v * 24.0   # 最高 27px：y=50 上下各 13.5px，不碰文字和胶囊底
            bar_heights[i] = h
            _set_bar(i, h)
            col = WAVE_REC if i >= 6 else _mix(BG, WAVE_REC, (i + 1) / 7.0)
            canvas.itemconfig(bars[i], fill=col)
    elif overlay_state == "recognizing":
        _draw_dot("#fbbf24", "#4a3510", True)
        _layout_status()
        for i, bar in enumerate(bars):
            h = 4.0 + 12.0 * (0.5 + 0.5 * math.sin(now * 5.0 - i * 0.35))
            bar_heights[i] = h
            _set_bar(i, h)
            canvas.itemconfig(bar, fill="#fbbf24")
    else:
        is_err = overlay_state == "error"
        _draw_dot("#ff4d4f" if is_err else "#fbbf24",
                  "#5a1f22" if is_err else "#4a3510", False)
        p = min(1.0, (now - settle_t0) / 0.2)
        for i, bar in enumerate(bars):
            h = 3.0 + (bar_heights[i] - 3.0) * (1.0 - p)
            bar_heights[i] = h
            _set_bar(i, h)
            canvas.itemconfig(bar, fill="#3a3d45")
    overlay.after(33, animate)


def save_wav():
    path = os.path.join(tempfile.gettempdir(), "voice_typer.wav")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(actual_sr)
        wf.writeframes(b"".join(chunks))
    return path


def _send_ctrl_v():
    """ctypes 直接发按键，绕开 pyautogui 的默认停顿和 hotkey 间隔。"""
    u = ctypes.windll.user32
    u.keybd_event(0x11, 0, 0, 0)        # Ctrl down
    u.keybd_event(0x56, 0, 0, 0)        # V down
    time.sleep(0.008)
    u.keybd_event(0x56, 0, 0x0002, 0)   # V up
    u.keybd_event(0x11, 0, 0x0002, 0)   # Ctrl up


def _restore_clipboard(old):
    try:
        if old:
            pyperclip.copy(old)
    except Exception:
        pass


def transcribe_and_paste(pid):
    """后台线程：按录音开始时锁定的模型识别 -> 粘贴；日志不记路径/文字。"""
    global busy
    mic_done.wait(3)          # 等声卡线程把最后几帧收完
    path = save_wav()
    outcome = None            # "empty" / "pasted" / ("error", reason)
    reason = "本地识别失败"
    try:
        t0 = time.perf_counter()
        raw = transcribe_audio(pid, path)
        log("asr ms=%d" % int((time.perf_counter() - t0) * 1000))
        text = normalize_transcript(raw)
        t2 = time.perf_counter()          # 从拿到文字开始计粘贴耗时
        if not text:                      # 只有空结果才算没听清
            outcome = "empty"
        else:
            insert_transcript(text)       # 先存历史，粘贴失败也不丢
            old = pyperclip.paste()
            pyperclip.copy(text)
            _send_ctrl_v()
            log("paste ms=%d" % int((time.perf_counter() - t2) * 1000))
            timer = threading.Timer(0.5, _restore_clipboard, args=(old,))
            timer.daemon = True
            timer.start()
            busy = False                  # 发出 Ctrl+V 就放行下一次热键
            events.put("pasted")          # 主线程立刻收起提示框，不显示已输入
            outcome = "pasted"
    except LocalEngineError as e:
        reason = e.reason
        log("asr_error %s" % e.category)
        outcome = ("error", reason)
    except Exception:
        log("asr_error unexpected")
        outcome = ("error", reason)
    finally:
        busy = False
        if outcome is None:
            outcome = ("error", reason)
        if outcome != "pasted":
            events.put(outcome)
        try:
            os.remove(path)
        except OSError:
            pass


# 旧的 winsound-only 播放函数已由上面的常驻输出流版本取代。

def _warmup(pid):
    """两款本地模型都可在录音开始时补预热；云端不启动本地引擎、不发音频。"""
    if pid not in LOCAL_PROVIDERS:
        return
    try:
        ms = ENGINE.warmup(pid)
        log("warmup %s ms=%d" % (pid, ms))
    except LocalEngineError as e:
        log("warmup_error %s" % e.category)
    except Exception:
        log("warmup_error unexpected")


def toggle():
    """按一次开始录，再按一次结束并识别；主线程只做即时反馈。"""
    global recording, busy, level, level_smooth, rec_start, last_duration_s, active_provider
    if busy:
        log("hotkey busy")
        busy_hint()
        return
    if not recording:
        log("hotkey start")
        play_start_sound()          # 必须在打开麦克风之前
        chunks.clear()
        level = 0.0
        level_smooth = 0.0
        active_provider = asr_provider   # 本次录音锁定：中途切换不影响这段
        recording = True
        rec_start = time.monotonic()
        set_state("recording")
        mic_cmds.put(("start",))    # 声卡开关交给后台线程
        if active_provider in LOCAL_PROVIDERS:
            threading.Thread(target=_warmup, args=(active_provider,), daemon=True).start()
    else:
        log("hotkey stop")
        recording = False
        last_duration_s = time.monotonic() - rec_start
        log("record sec=%.2f" % last_duration_s)
        mic_done.clear()
        mic_cmds.put(("stop", mic_done))
        set_state("recognizing")
        if not chunks or last_duration_s < MIN_RECORD_S:
            if chunks:
                log("too_short skipped")
            events.put("empty")
            return
        busy = True
        threading.Thread(target=transcribe_and_paste,
                         args=(active_provider,), daemon=True).start()


# ---------------- 热键：左 Ctrl 轻按 ----------------
_tap_candidate = None       # [按下时间, 期间没按过别的键]


_GetAsyncKeyState = ctypes.windll.user32.GetAsyncKeyState
_TAP_WATCH_VKS = tuple(vk for vk in range(1, 0xFF) if vk not in (0x11, 0xA2))   # 除了 Ctrl 本身的所有键和鼠标键


def _other_input_seen(first=False):
    """直接问系统：除 Ctrl 外有没有键或鼠标键按着、或上次查过之后按过。first=True 只清掉旧的“按过”记号。"""
    for vk in _TAP_WATCH_VKS:
        s = _GetAsyncKeyState(vk)
        if s & 0x8000 or (not first and s & 1):
            return True
    return False


def _tap_watch(cand):
    """左 Ctrl 按住期间一直查：键盘钩子偶尔漏掉的 Ctrl+A、Ctrl+点击也认得出来，不当成轻按。"""
    end = time.monotonic() + TAP_MAX_HOLD + 0.1
    first = True
    while _tap_candidate is cand and time.monotonic() < end:
        if _other_input_seen(first):
            cand[1] = False
            return
        first = False
        time.sleep(0.005)


def _is_tap_key(key):
    return getattr(key, "name", None) == TAP_KEY


def _on_tap_press(key):
    global _tap_candidate
    if _is_tap_key(key):
        if _tap_candidate is None:     # 按住时的自动重复不重新计时
            _tap_candidate = [time.monotonic(), True]
            threading.Thread(target=_tap_watch, args=(_tap_candidate,), daemon=True).start()
        return
    if _tap_candidate is not None:     # Ctrl 和别的键一起按（比如 Ctrl+C）不算
        _tap_candidate[1] = False


def _on_tap_release(key):
    global _tap_candidate
    if _is_tap_key(key) and _tap_candidate is not None:
        t0, valid = _tap_candidate
        _tap_candidate = None
        if valid and (time.monotonic() - t0) <= TAP_MAX_HOLD and not _other_input_seen():
            events.put(1)
    elif _tap_candidate is not None:
        _tap_candidate[1] = False


def poll_events():
    """热键和后台线程的事件统一回到主 Tk 线程执行，避免线程不安全。"""
    while not events.empty():
        ev = events.get()
        if ev == "history":
            open_history()
        elif ev == "pasted":
            hide_overlay(fast=True)   # 文字已上屏：立刻收起，不停留
        elif ev == "empty":
            set_state("unclear")
        elif isinstance(ev, tuple) and ev[0] == "error":
            set_state("error", ev[1])
        elif isinstance(ev, tuple) and ev[0] == "provider":
            set_provider(ev[1], source="tray")   # 托盘回调统一回主线程切换
        elif ev == 1:
            toggle()
    root.after(20, poll_events)


# ---------------- 历史查看窗口 ----------------
class HistoryWindow:
    def __init__(self):
        self.win = ctk.CTkToplevel(root)
        self.win.title("语音历史（最近 15 天）")
        self.win.geometry("840x620")
        self.selected = None

        # 历史上方的四选一模型栏：当前项高亮，旁边说明本地/上传去向
        model_bar = ctk.CTkFrame(self.win, corner_radius=14, border_width=1,
                                 fg_color=("#252731", "#1b1d24"),
                                 border_color=("#3b3e4b", "#2f323c"))
        model_bar.pack(fill="x", padx=12, pady=(12, 4))
        head = ctk.CTkFrame(model_bar, fg_color="transparent")
        head.pack(fill="x", padx=14, pady=(10, 0))
        ctk.CTkLabel(head, text="识别模型",
                     font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        self.model_hint = ctk.CTkLabel(head, text="",
                                       font=("Microsoft YaHei UI", 10),
                                       text_color=("#a3adbd", "#8c96a6"))
        self.model_hint.pack(side="right")

        choices = ctk.CTkFrame(model_bar, fg_color="transparent")
        choices.pack(fill="x", padx=10, pady=(8, 10))
        self.model_buttons = {}
        for pid in PROVIDER_ORDER:
            # 四项并排：短标签 + 窄字号，避免中文换行/挤压；完整说明在上方提示栏。
            btn = ctk.CTkButton(
                choices, text=PROVIDER_LABELS[pid], width=180, height=38,
                corner_radius=10, border_width=1,
                font=("Microsoft YaHei UI", 11),
                command=lambda p=pid: set_provider(p, source="ui"))
            btn.pack(side="left", fill="x", expand=True, padx=3)
            self.model_buttons[pid] = btn
        self.sync_provider()

        top = ctk.CTkFrame(self.win)
        top.pack(fill="x", padx=12, pady=(12, 6))
        self.search = ctk.CTkEntry(top, placeholder_text="搜索历史文字…")
        self.search.pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=4)
        self.search.bind("<KeyRelease>", lambda e: self.refresh())
        ctk.CTkButton(top, text="刷新", width=60, command=self.refresh).pack(side="left")
        ctk.CTkButton(top, text="关闭", width=60, fg_color="gray40",
                      command=self.close).pack(side="left", padx=(8, 0))

        self.list_frame = ctk.CTkScrollableFrame(self.win, label_text="记录（最新在上）")
        self.list_frame.pack(fill="both", expand=True, padx=12, pady=6)

        self.detail = ctk.CTkTextbox(self.win, height=120, font=("Microsoft YaHei", 13))
        self.detail.pack(fill="x", padx=12, pady=(0, 6))
        self.detail.configure(state="disabled")

        bar = ctk.CTkFrame(self.win)
        bar.pack(fill="x", padx=12, pady=(0, 12))
        self.count_label = ctk.CTkLabel(bar, text="")
        self.count_label.pack(side="left")
        ctk.CTkButton(bar, text="复制这条", command=self.copy_selected).pack(side="right", padx=4)
        ctk.CTkButton(bar, text="删除这条", fg_color="#b91c1c", hover_color="#7f1d1d",
                      command=self.delete_selected).pack(side="right", padx=4)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    def refresh_hint(self):
        self.model_hint.configure(
            text=_provider_notice[0] or PROVIDER_HINTS[asr_provider])

    def sync_provider(self):
        """按当前设置刷新高亮和提示；托盘切换时也会调到这里。"""
        for pid, btn in self.model_buttons.items():
            on = (pid == asr_provider)
            btn.configure(
                fg_color=PROVIDER_COLORS[pid] if on else ("gray78", "gray25"),
                hover_color=PROVIDER_HOVER[pid] if on else ("gray68", "gray32"),
                border_color=PROVIDER_COLORS[pid] if on else ("gray55", "gray38"),
                text_color="#ffffff" if on else ("gray10", "#d6d9e0"))
        self.refresh_hint()

    def close(self):
        self.win.withdraw()

    def show(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()
        self.refresh()

    def refresh(self):
        for w in self.list_frame.winfo_children():
            w.destroy()
        q = self.search.get().strip()
        rows = fetch_transcripts(q)
        for rec_id, created, text in rows:
            preview = text.replace("\n", " ")[:60]
            label = f"{created[5:19].replace('T', ' ')}   {preview}"
            btn = ctk.CTkButton(
                self.list_frame, text=label, anchor="w", height=32,
                fg_color="transparent", hover_color=("gray85", "gray25"),
                command=lambda i=rec_id, t=text: self.select(i, t))
            btn.pack(fill="x", padx=4, pady=2)
        self.count_label.configure(text=f"共 {len(rows)} 条")

    def select(self, rec_id, text):
        self.selected = (rec_id, text)
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def copy_selected(self):
        if not self.selected:
            return
        pyperclip.copy(self.selected[1])

    def delete_selected(self):
        if not self.selected:
            return
        conn = sqlite3.connect(history_path())
        conn.execute("DELETE FROM transcripts WHERE id=?", (self.selected[0],))
        conn.commit()
        conn.close()
        self.selected = None
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.configure(state="disabled")
        self.refresh()


_history_window = None


def open_history():
    """托盘回调可能在子线程里，转回主 Tk 线程创建/显示窗口。"""
    root.after(0, _open_history_main)


def _open_history_main():
    global _history_window
    if _history_window is None:
        _history_window = HistoryWindow()
    else:
        _history_window.show()


def make_tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (32, 34, 38, 255))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((14, 8, 50, 38), radius=12, fill=(74, 222, 128, 255))
    d.line((32, 38, 32, 50), fill=(74, 222, 128, 255), width=5)
    d.line((22, 50, 42, 50), fill=(74, 222, 128, 255), width=5)
    return img


def shutdown():
    """退出时关闭本地常驻推理进程（atexit 还会兜底一次）。"""
    try:
        ENGINE.close()
    except Exception:
        pass


def setup_tray():
    """系统托盘：查看历史 / 识别模型（子菜单带勾选） / 退出。"""
    global _tray_icon
    try:
        from pystray import Icon, Menu, MenuItem
    except Exception as e:
        print("托盘图标不可用:", e)
        return None

    def on_history(icon_ref, item):
        open_history()

    def on_quit(icon_ref, item):
        shutdown()
        icon_ref.stop()
        root.after(0, root.quit)

    def choose(pid):
        def on_choose(icon_ref, item):
            events.put(("provider", pid))   # 托盘线程不碰 Tk，交回主线程切换
        return on_choose

    def checked(pid):
        def state(item):
            return asr_provider == pid
        return state

    model_menu = Menu(*[
        MenuItem(PROVIDER_LABELS[pid], choose(pid), checked=checked(pid))
        for pid in PROVIDER_ORDER
    ])
    icon = Icon("voice_typer", make_tray_image(), "语音输入",
                menu=Menu(MenuItem("查看历史", on_history),
                          MenuItem("识别模型", model_menu),
                          MenuItem("退出", on_quit)))
    _tray_icon = icon
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


def run_preview():
    """不录音、不调 API，四个状态依次截图供验收。"""
    from PIL import ImageGrab

    preview_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "voice_typer_work", "preview")
    os.makedirs(preview_dir, exist_ok=True)
    states = [("recording", ""), ("recognizing", ""),
              ("unclear", ""), ("error", "本地引擎超时")]
    names = ["01_recording.png", "02_recognizing.png",
             "04_unclear.png", "05_error.png"]
    idx = [0]

    def capture(state, name):
        bbox = (_x - px(20), _y - px(20), _x + W + px(20), _y + H + px(20))
        try:
            ImageGrab.grab(bbox=bbox).save(os.path.join(preview_dir, name))
            log("preview saved state=%s" % state)
        except Exception as e:
            log("preview_error %s" % type(e).__name__)

    def step():
        global rec_start, last_duration_s
        i = idx[0]
        if i >= len(states):
            hide_overlay()
            root.after(400, root.quit)
            return
        state, reason = states[i]
        if state == "recording":
            rec_start = time.monotonic() - 7
            wave_vals[:] = [0.0] * BAR_COUNT   # 从矮点开始铺满
        if state == "recognizing":
            last_duration_s = 7
        set_state(state, reason)
        dwell = 2700 if state == "recording" else 1600
        root.after(dwell - 450, lambda: capture(state, names[i]))
        idx[0] += 1
        root.after(dwell, step)

    root.after(250, step)


if PREVIEW:
    log("preview start scale=%.3f screen=%dx%d" % (S, root.winfo_screenwidth(),
                                                   root.winfo_screenheight()))
    run_preview()
    root.mainloop()
else:
    _load_start_sound()
    _open_output()
    threading.Thread(target=mic_worker, daemon=True).start()
    tap_listener = keyboard.Listener(on_press=_on_tap_press, on_release=_on_tap_release)
    threading.Thread(target=tap_listener.run, daemon=True).start()
    listener = keyboard.GlobalHotKeys({
        HISTORY_HOTKEY: lambda: events.put("history"),
    })
    threading.Thread(target=listener.run, daemon=True).start()
    init_db()
    setup_tray()
    root.protocol("WM_DELETE_WINDOW", shutdown)
    poll_events()
    root.mainloop()
