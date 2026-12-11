# -*- coding: utf-8 -*-
"""单独轻按左 Ctrl 开始/结束录音 -> Groq Whisper -> 文字直接粘贴到当前输入框。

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
import difflib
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
from groq import Groq
from pynput import keyboard

# ---------------- 配置 ----------------
# ---------------- 配置 ----------------
SELF_TEST = "--self-test" in sys.argv
TEST_FILE = ""
if "--test-file" in sys.argv:
    _i = sys.argv.index("--test-file")
    TEST_FILE = sys.argv[_i + 1] if _i + 1 < len(sys.argv) else ""


def config_dir():
    """配置文件目录：Windows 用 APPDATA，macOS 用 Application Support，其他用 ~/.voice_typer。"""
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "voice_typer")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/voice_typer")
    return os.path.expanduser("~/.voice_typer")


def _saved_api_key():
    try:
        with open(os.path.join(config_dir(), "config.json"), "r", encoding="utf-8") as f:
            key = json.load(f).get("api_key", "")
        return key.strip() if isinstance(key, str) else ""
    except Exception:
        return ""


def _ask_api_key():
    """没有环境变量也没有配置文件时，弹一个小输入框让用户粘贴 key。"""
    dialog = ctk.CTk()
    dialog.title("Groq API Key")
    dialog.geometry("460x160")
    dialog.resizable(False, False)
    dialog.attributes("-topmost", True)
    ctk.CTkLabel(dialog, text="请粘贴 Groq API key（只保存在本机配置文件）").pack(
        padx=16, pady=(16, 8), anchor="w")
    entry = ctk.CTkEntry(dialog, width=420, show="*")
    entry.pack(padx=16, pady=(0, 12))
    result = {"key": ""}

    def confirm():
        result["key"] = entry.get().strip()
        dialog.destroy()

    ctk.CTkButton(dialog, text="保存并启动", command=confirm).pack(pady=(0, 12))
    entry.focus()
    dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
    dialog.mainloop()
    key = result["key"]
    if key:
        try:
            cfg = config_dir()
            os.makedirs(cfg, exist_ok=True)
            with open(os.path.join(cfg, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"api_key": key}, f)
        except OSError:
            pass
    return key


def get_api_key(allow_prompt=True):
    """环境变量 -> 本机 config.json -> 用户粘贴；取消则退出。"""
    key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if key:
        return key
    key = _saved_api_key()
    if key:
        return key
    return _ask_api_key() if allow_prompt else ""


API_KEY = "" if PREVIEW else get_api_key(allow_prompt=not (SELF_TEST or TEST_FILE))
MODEL = "whisper-large-v3"
PUNCT_MODEL = "qwen/qwen3.8-27b"   # 给识别结果补标点
TAP_KEY = "ctrl_l"          # 单独轻按左 Ctrl：开始/结束录音
TAP_MAX_HOLD = 0.4          # 按下到松开不超过 0.4 秒、中间没按别的键才算轻按
MIN_RECORD_S = 0.5          # 比这还短的录音当成误触：不上传、不粘贴
HISTORY_HOTKEY = "<ctrl>+<alt>+h"   # 直接打开历史窗口
HISTORY_DAYS = 15           # 历史保留天数
# --------------------------------------

# 只允许一个实例，重复双击不会开两个热键监听；预览模式跳过
import ctypes
if not (PREVIEW or SELF_TEST or TEST_FILE):
    _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\VoiceTyperSingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:
        sys.exit(0)

client = None if (PREVIEW or SELF_TEST) else Groq(api_key=API_KEY, timeout=30, max_retries=1)
try:
    sr = int(sd.query_devices(kind="input")["default_samplerate"])
except Exception:
    sr = 16000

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


if SELF_TEST:
    """只验证 key 和 Groq 连通性：不建界面、不开麦克风、不注册热键。"""
    try:
        _test_client = Groq(api_key=API_KEY, timeout=30, max_retries=1)
        _test_client.models.list()
        log("self_test ok")
    except Exception as e:
        log("self_test_error %s" % type(e).__name__)
    sys.exit(0)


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

# ---------------- 底部提示框：单个实例，DPI 感知，Windows 原生圆角 ----------------
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")
root = ctk.CTk()
root.withdraw()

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


# 允许插入的标点。原文字一个不动，只收模型新加的这些符号。
_PUNCT_CHARS = set("，。！？；：、,.!?;:…—～（）()【】《》「」『』“”‘’")


def _punctuation_only(original, model_out):
    """对齐原文和模型输出：原文照搬，只取模型插入/替换里新增的标点，重复标点压成一个。"""
    if not model_out:
        return original
    matcher = difflib.SequenceMatcher(None, original, model_out, autojunk=False)
    out = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        # 原文字符全部保留，模型改掉的字词一律丢掉
        if tag in ("equal", "replace", "delete"):
            out.append(original[i1:i2])
        # 模型新增的标点（包括把错别字连同标点一起替换的情况）收进来
        if tag in ("replace", "insert"):
            for ch in model_out[j1:j2]:
                if ch in _PUNCT_CHARS:
                    out.append(ch)
    result = []
    for ch in "".join(out):
        if ch in _PUNCT_CHARS and result and result[-1] in _PUNCT_CHARS:
            continue
        result.append(ch)
    return "".join(result)


def _needs_punctuation(text):
    """长句子里标点太少才补；短句不浪费一次 API。"""
    if len(text) < 12:
        return False
    marks = sum(1 for ch in text if ch in _PUNCT_CHARS)
    if marks < max(1, len(text) // 40):
        return True
    # 空白不算标点也不打断计数；出现连续 >=25 个非标点字符时也要补
    run = 0
    for ch in text:
        if ch in _PUNCT_CHARS:
            run = 0
        elif ch.isspace():
            continue
        else:
            run += 1
            if run >= 25:
                return True
    return False


def _to_fullwidth_punct(text):
    """中文语境里的半角 , ? ! : ; ( ) 转全角；英文/数字之间和句号 . 不动。"""
    table = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；",
             "(": "（", ")": "）"}

    def is_cjk(ch):
        return bool(ch) and "一" <= ch <= "鿿"

    out = list(text)
    for i, ch in enumerate(out):
        if ch not in table:
            continue
        if is_cjk(text[i - 1] if i > 0 else "") or is_cjk(text[i + 1] if i + 1 < len(text) else ""):
            out[i] = table[ch]
    return "".join(out)


def add_punctuation(text):
    """只补标点。字词完全保持 Whisper 原文，模型顺手改的错别字也丢掉。"""
    if not _needs_punctuation(text):
        return text
    try:
        resp = client.with_options(timeout=6).chat.completions.create(
            model=PUNCT_MODEL,
            messages=[
                {"role": "system", "content":
                 "你是标点助手。只给文本补上合适的标点符号，不改写、不增删字词、不翻译、不解释，保持原语言。"},
                {"role": "user", "content": text},
            ],
            temperature=0,
            max_tokens=2048,
        )
        out = (resp.choices[0].message.content or "").strip().strip('"“”‘’「」『』`*\'')
        return _punctuation_only(text, out)
    except Exception as e:
        log("punct_error %s" % type(e).__name__)
        return text


def save_wav():
    path = os.path.join(tempfile.gettempdir(), "voice_typer.wav")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(actual_sr)
        wf.writeframes(b"".join(chunks))
    return path


def _error_reason(exc):
    return "网络超时" if "timeout" in type(exc).__name__.lower() else "连接失败"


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


# Whisper 对静音或极短录音的常见幻觉：整段只有这些时当成没听清
_HALLUCINATIONS_SHORT = {"thankyou", "thanks", "thankyouverymuch", "thankyousomuch",
                         "thanksforwatching", "thankyouforwatching", "bye", "you"}
_HALLUCINATIONS_ANY = {"字幕由amaraorg社区提供", "请不吝点赞订阅转发打赏支持明镜与点点栏目"}


def _is_hallucination(text, duration_s):
    key = re.sub(r"[\W_]+", "", text.lower())
    if key in _HALLUCINATIONS_ANY:
        return True
    return duration_s < 4.0 and key in _HALLUCINATIONS_SHORT


def transcribe_and_paste():
    """后台线程：上传 -> 识别 -> 粘贴；只记耗时和字节数，不记文字。"""
    global busy
    mic_done.wait(3)          # 等声卡线程把最后几帧收完
    path = save_wav()
    outcome = None            # "empty" / "pasted" / ("error", reason)
    reason = ""
    try:
        with open(path, "rb") as f:
            payload = f.read()
        log("upload bytes=%d" % len(payload))
        t0 = time.perf_counter()
        resp = client.audio.transcriptions.create(
            file=("audio.wav", payload),
            model=MODEL,
            response_format="json",
            temperature=0,
        )
        log("whisper ms=%d" % int((time.perf_counter() - t0) * 1000))
        text = (resp.text or "").strip()
        if text and _is_hallucination(text, last_duration_s):
            log("hallucination dropped")
            text = ""
        t2 = time.perf_counter()          # 从拿到文字开始计粘贴耗时
        if not text:                      # 只有空结果才算没听清
            outcome = "empty"
        else:
            if _needs_punctuation(text):  # 兜底逻辑不变：长句标点太少才补
                t1 = time.perf_counter()
                text = add_punctuation(text)
                log("punct ms=%d" % int((time.perf_counter() - t1) * 1000))
            else:
                log("punct=skipped")
            text = _to_fullwidth_punct(text)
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
    except Exception as e:
        reason = _error_reason(e)
        log("transcribe_error %s" % type(e).__name__)
        outcome = ("error", reason)
    finally:
        busy = False
        if outcome is None:
            outcome = ("error", reason or "连接失败")
        if outcome != "pasted":
            events.put(outcome)
        try:
            os.remove(path)
        except OSError:
            pass


def test_file_mode(path):
    """--test-file：WAV -> Whisper -> qwen 补标点 -> 全角标点；只打印控制台，不粘贴、不碰剪贴板、不写历史。"""
    if not os.path.isfile(path):
        print("test-file: 文件不存在: %s" % path)
        return 1
    with open(path, "rb") as f:
        payload = f.read()
    print("test-file: %s bytes=%d" % (os.path.basename(path), len(payload)))
    if client is None or not API_KEY:
        print("test-file: 没有可用的 API key")
        return 1
    t0 = time.perf_counter()
    try:
        resp = client.audio.transcriptions.create(
            file=("audio.wav", payload),
            model=MODEL,
            response_format="json",
            temperature=0,
        )
    except Exception as e:
        print("whisper_error %s" % type(e).__name__)
        return 1
    raw = (resp.text or "").strip()
    print("whisper ms=%d" % int((time.perf_counter() - t0) * 1000))
    print("WHISPER: %s" % raw)
    if not raw:
        print("RESULT: (empty)")
        return 0
    if _needs_punctuation(raw):
        t1 = time.perf_counter()
        punct = add_punctuation(raw)
        print("punct ms=%d" % int((time.perf_counter() - t1) * 1000))
    else:
        punct = raw
        print("punct=skipped")
    print("PUNCT: %s" % punct)
    final = _to_fullwidth_punct(punct)
    print("FULLWIDTH: %s" % final)
    print("FINAL: %s" % final)
    return 0


# 旧的 winsound-only 播放函数已由上面的常驻输出流版本取代。

def _warmup():
    """按下热键就预热 TLS：同一个 client 发一个轻量请求，松开前连好。"""
    t0 = time.perf_counter()
    try:
        client.models.list()
        log("warmup ms=%d" % int((time.perf_counter() - t0) * 1000))
    except Exception as e:
        log("warmup_error %s" % type(e).__name__)


def toggle():
    """按一次开始录，再按一次结束并识别；主线程只做即时反馈。"""
    global recording, busy, level, level_smooth, rec_start, last_duration_s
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
        recording = True
        rec_start = time.monotonic()
        set_state("recording")
        mic_cmds.put(("start",))    # 声卡开关交给后台线程
        threading.Thread(target=_warmup, daemon=True).start()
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
        threading.Thread(target=transcribe_and_paste, daemon=True).start()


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
        elif ev == 1:
            toggle()
    root.after(20, poll_events)


# ---------------- 历史查看窗口 ----------------
class HistoryWindow:
    def __init__(self):
        self.win = ctk.CTkToplevel(root)
        self.win.title("语音历史（最近 15 天）")
        self.win.geometry("840x580")
        self.selected = None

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


def setup_tray():
    """系统托盘：查看历史 / 退出。"""
    try:
        from pystray import Icon, Menu, MenuItem
    except Exception as e:
        print("托盘图标不可用:", e)
        return None

    def on_history(icon_ref, item):
        open_history()

    def on_quit(icon_ref, item):
        icon_ref.stop()
        root.after(0, root.quit)

    icon = Icon("voice_typer", make_tray_image(), "语音输入",
                menu=Menu(MenuItem("查看历史", on_history),
                          MenuItem("退出", on_quit)))
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


def run_preview():
    """不录音、不调 API，四个状态依次截图供验收。"""
    from PIL import ImageGrab

    preview_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "voice_typer_work", "preview")
    os.makedirs(preview_dir, exist_ok=True)
    states = [("recording", ""), ("recognizing", ""),
              ("unclear", ""), ("error", "网络超时")]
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


if TEST_FILE:
    sys.exit(test_file_mode(TEST_FILE))
elif PREVIEW:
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
    poll_events()
    root.mainloop()
