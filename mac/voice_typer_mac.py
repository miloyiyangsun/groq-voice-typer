# -*- coding: utf-8 -*-
"""macOS 轻量语音输入：轻按右 Option 开始/结束录音 -> Groq Whisper -> 粘贴到当前输入框。

识别结果存进本地 SQLite（15 天），Ctrl+Option+H 打开历史窗口。
源码运行：cd mac && bash run_from_source.sh
打包运行：bash build_mac.sh，生成 dist/语音输入.app
"""
import os
import sys

if sys.platform != "darwin":
    print("这个程序只支持 macOS，请在 Mac 上运行。")
    sys.exit(0)

PREVIEW = "--preview-overlay" in sys.argv
SELF_TEST = "--self-test" in sys.argv
TEST_FILE = ""
if "--test-file" in sys.argv:
    _i = sys.argv.index("--test-file")
    TEST_FILE = sys.argv[_i + 1] if _i + 1 < len(sys.argv) else ""

# ---------------- 配置：热键在这里改 ----------------
TAP_KEY = "alt_r"                    # 单独轻按右 Option：开始/结束录音
TAP_MAX_HOLD = 0.4                   # 按下到松开不超过 0.4 秒才算轻按
HISTORY_HOTKEY = "<ctrl>+<alt>+h"    # 打开历史窗口（Control+Option+H）
MODEL = "whisper-large-v3"
PUNCT_MODEL = "qwen/qwen3.8-27b"
HISTORY_DAYS = 15
# --------------------------------------------------

import datetime
import difflib
import fcntl
import json
import math
import queue
import sqlite3
import subprocess
import tempfile
import threading
import time
import traceback
import wave

import customtkinter as ctk
import numpy as np
import pyperclip
import sounddevice as sd
import tkinter as tk
from groq import Groq
from pynput import keyboard

# pynput 的监听线程启动时会在后台线程查询输入法（TSMGetInputSourceProperty），
# 新版 macOS 要求必须在主线程调用，否则直接 trace trap 崩溃。
# 这里趁还在主线程先查好键盘布局，让 pynput 之后一律复用这份结果。
_PYNPUT_PATCH_ERROR = ""
try:
    import contextlib
    import pynput._util.darwin as _pynput_util
    import pynput.keyboard._darwin as _pynput_kb
    with _pynput_util.keycode_context() as _ctx:
        _KEYCODE_CTX = _ctx

    @contextlib.contextmanager
    def _cached_keycode_context():
        yield _KEYCODE_CTX

    _pynput_util.keycode_context = _cached_keycode_context   # get_unicode_to_keycode_map 用
    _pynput_kb.keycode_context = _cached_keycode_context     # Listener._run 用
    # 不监听"系统定义事件"（媒体键用的 NSSystemDefined）：按大写锁定切中英文时，
    # pynput 会在监听线程里把它转成 NSEvent，触发同样的主线程断言崩溃。我们用不到媒体键。
    import Quartz as _Quartz
    _pynput_kb.Listener._EVENTS = (
        _Quartz.CGEventMaskBit(_Quartz.kCGEventKeyDown)
        | _Quartz.CGEventMaskBit(_Quartz.kCGEventKeyUp)
        | _Quartz.CGEventMaskBit(_Quartz.kCGEventFlagsChanged))
    # pyobjc 的函数是懒加载，两个监听线程同时首次取用会撞车（KeyError），主线程先取好
    import HIServices
    import Quartz
    HIServices.AXIsProcessTrusted
    for _name in ("CGEventTapCreate", "CGEventMaskBit", "CFMachPortCreateRunLoopSource",
                  "CFRunLoopGetCurrent", "CFRunLoopAddSource", "CGEventTapEnable",
                  "CFRunLoopRunInMode", "CFRunLoopStop", "CGEventGetIntegerValueField",
                  "CGEventGetFlags", "CGEventKeyboardGetUnicodeString"):
        getattr(Quartz, _name, None)
except Exception as _e:
    _PYNPUT_PATCH_ERROR = type(_e).__name__

# ---------------- 焦点管理（参考 Handy：提示框不激活，粘贴前确认目标 App） ----------------
try:
    from AppKit import NSApplication, NSWorkspace, NSApplicationActivationPolicyAccessory
except Exception:                      # pyobjc 随 pynput 一起装；万一没有就退回旧行为
    NSApplication = None
_ACTIVATE_IGNORING_OTHERS = 2          # NSApplicationActivateIgnoringOtherApps
_MY_PID = os.getpid()
_target_app = None                     # 开始录音时用户正在用的 App


def frontmost_app():
    """当前在最前面、接收键盘的 App。"""
    if NSApplication is None:
        return None
    try:
        return NSWorkspace.sharedWorkspace().frontmostApplication()
    except Exception:
        return None


def _is_me(app):
    return app is not None and app.processIdentifier() == _MY_PID


def remember_target_app():
    """按下热键时记住用户正在用的 App（不是我们自己）。"""
    global _target_app
    app = frontmost_app()
    _target_app = None if (app is None or _is_me(app)) else app


def give_focus_back(app, timeout=0.5):
    """焦点被我们自己抢走时，还给 app；用户主动切到别的 App 就不打扰。"""
    if app is None or not _is_me(frontmost_app()):
        return
    try:
        try:
            NSApplication.sharedApplication().yieldActivationToApplication_(app)  # macOS 14+
        except Exception:
            pass
        app.activateWithOptions_(_ACTIVATE_IGNORING_OTHERS)
    except Exception as e:
        log("refocus_error %s" % type(e).__name__)
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        front = frontmost_app()
        if front is not None and front.processIdentifier() == app.processIdentifier():
            time.sleep(0.05)               # 等对方窗口真正接上键盘
            return
        time.sleep(0.02)
    log("refocus_timeout")

APP_DIR = os.path.expanduser("~/Library/Application Support/voice_typer")
LOG_DIR = os.path.expanduser("~/Library/Logs/voice_typer")
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
LOCK_PATH = os.path.join(APP_DIR, "instance.lock")
RUN_LOG = os.path.join(LOG_DIR, "run.log")
for _dir in (APP_DIR, LOG_DIR):
    try:
        os.makedirs(_dir, exist_ok=True)
    except OSError:
        pass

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


# ---------------- API key：环境变量 -> 配置文件 -> 首次运行输入框 ----------------
def _read_config_key():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return str((json.load(f) or {}).get("api_key") or "").strip()
    except Exception:
        return ""


def _save_config_key(key):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"api_key": key}, f, ensure_ascii=False)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def _ask_api_key():
    """小输入框：粘贴并保存到 config.json；取消或留空返回空串。"""
    base = ctk.CTk()
    base.withdraw()
    dialog = ctk.CTkToplevel(base)
    dialog.title("首次运行：填写 Groq API key")
    dialog.geometry("500x190")
    dialog.resizable(False, False)
    dialog.attributes("-topmost", True)
    result = []

    def confirm():
        value = entry.get().strip()
        if not value:
            return
        try:
            _save_config_key(value)
        except Exception as e:
            log("config_save_error %s" % type(e).__name__)
        result.append(value)
        dialog.destroy()

    def cancel():
        dialog.destroy()

    def focus_dialog():
        try:
            dialog.lift()
            dialog.focus_force()
            entry.focus_set()
        except Exception:
            pass

    ctk.CTkLabel(dialog, text="请粘贴 Groq API key（只保存在本机 config.json）",
                 font=("PingFang SC", 13)).pack(padx=20, pady=(22, 10), anchor="w")
    entry = ctk.CTkEntry(dialog, width=440, show="•")
    entry.pack(padx=20)
    entry.bind("<Return>", lambda e: confirm())
    row = ctk.CTkFrame(dialog, fg_color="transparent")
    row.pack(padx=20, pady=18, fill="x")
    ctk.CTkButton(row, text="保存并启动", width=120, command=confirm).pack(side="right")
    ctk.CTkButton(row, text="取消", width=80, fg_color="gray40",
                  command=cancel).pack(side="right", padx=(0, 8))
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    dialog.after(150, focus_dialog)
    dialog.wait_window()
    try:
        base.destroy()
    except Exception:
        pass
    return result[0] if result else ""


def load_api_key(allow_prompt=True):
    key = os.environ.get("GROQ_API_KEY", "").strip() or _read_config_key()
    if key:
        return key
    return _ask_api_key() if allow_prompt else ""


# --self-test：不建窗口、不加锁、不弹输入框；无 key 时只验证 import 后退出 --
if SELF_TEST:
    _probe_key = load_api_key(allow_prompt=False)
    if not _probe_key:
        print("self-test: imports ok, no key")
        sys.exit(0)
    try:
        _probe = Groq(api_key=_probe_key, timeout=10, max_retries=0)
        _probe.models.list()
        print("self-test: imports ok, client ok")
    except Exception as e:
        print("self-test: client check failed (%s)" % type(e).__name__)
        sys.exit(1)
    sys.exit(0)


if not SELF_TEST:
    _ERROR_LOG = os.path.join(LOG_DIR, "error.log")

    def _excepthook(t, v, tb):
        try:
            with open(_ERROR_LOG, "w", encoding="utf-8") as f:
                f.write("".join(traceback.format_exception(t, v, tb)))
        finally:
            sys.__excepthook__(t, v, tb)

    sys.excepthook = _excepthook

# 单实例：flock 锁文件，重复启动直接退出；预览模式跳过
_LOCK_FD = None
if not (PREVIEW or TEST_FILE):
    try:
        _LOCK_FD = open(LOCK_PATH, "a+")
        fcntl.flock(_LOCK_FD, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("语音输入已经在运行")
        sys.exit(0)

API_KEY = "" if PREVIEW else load_api_key(allow_prompt=not TEST_FILE)
if not PREVIEW and not API_KEY:
    print("没有填写 API key，已退出。")
    sys.exit(0)
client = None if PREVIEW else Groq(api_key=API_KEY, timeout=30, max_retries=1)


# ---------------- 提示音：常驻输出流 + 内存混音，失败退 afplay ----------------
def _find_sound_path():
    """打包后从 bundle 里取；源码运行时取仓库 assets/sounds/start.wav。"""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.extend([
            os.path.join(bundle, "start.wav"),
            os.path.join(bundle, "assets", "sounds", "start.wav"),
            os.path.join(bundle, "..", "Resources", "start.wav"),
            os.path.join(bundle, "..", "Resources", "assets", "sounds", "start.wav"),
        ])
    source = os.path.normpath(os.path.join(here, "..", "assets", "sounds", "start.wav"))
    candidates.append(source)
    for path in candidates:
        if os.path.isfile(path):
            return path
    return source


SOUND_PATH = _find_sound_path()
_RAW = None          # 原始 wav，float32 (frames, channels)
_RAW_SR = 0
_SOUND_CACHE = {}    # {(采样率, 声道数): 重采样后的样本}，换输出设备时重新算
_SOUND_METHOD = "afplay"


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


def _afplay():
    try:
        subprocess.Popen(["afplay", SOUND_PATH],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def play_start_sound():
    """参考 Handy：每次新开一条输出流（系统默认缓冲）播放，放完自动关闭；失败退回 afplay。

    以前是启动时就开一条常驻的 8ms 低延迟输出流，软件启动后的第一下提示音会沙哑。
    """
    global _SOUND_METHOD
    t0 = time.perf_counter()
    method = "afplay"
    try:
        dev = sd.query_devices(kind="output")        # 每次查一次，跟随当前默认输出设备
        out_sr = int(dev.get("default_samplerate") or 48000)
        out_ch = max(1, min(int(dev.get("max_output_channels") or 2), 2))
        key = (out_sr, out_ch)
        if key not in _SOUND_CACHE:
            _SOUND_CACHE[key] = _prepare_sound(out_sr, out_ch)
        data = _SOUND_CACHE[key]
        if data is None:
            raise RuntimeError("sound not loaded")
        sd.play(data, samplerate=out_sr)             # 新开一条默认缓冲的流，不阻塞
        method = "sounddevice"
    except Exception as e:
        log("sound_error %s" % type(e).__name__)
        _afplay()
    _SOUND_METHOD = method
    log("sound method=%s ms=%d" % (method, int((time.perf_counter() - t0) * 1000)))


# ---------------- 本地历史（SQLite，保留 15 天） ----------------
def history_path():
    return os.path.join(APP_DIR, "history.db")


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


recording = False
busy = False
chunks = []
level = 0.0
stream = None
actual_sr = 16000
events = queue.Queue()

# ---------------- 底部胶囊提示框：透明窗口自绘，不抢焦点 ----------------
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")
_launch_app = frontmost_app()          # 启动前用户在用的 App，启动完把焦点还回去
root = ctk.CTk()
root.withdraw()
if NSApplication is not None:
    try:   # 配件模式：不进 Dock、不抢"当前 App"的位置（Handy 同款）
        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyAccessory)
    except Exception as e:
        log("activation_policy_error %s" % type(e).__name__)

LW, LH = 280, 72              # 逻辑点；Mac 的 Tk 已处理 Retina，不再乘屏幕倍率
W, H = LW, LH


def px(v):
    return int(round(float(v)))


BAR_COUNT = 44
PAD_L = 30.0                            # 左右内边距，避开半圆端头
BAR_STEP = (LW - 2 * PAD_L) / BAR_COUNT
CY_STATUS, CY_WAVE = 24.0, 50.0
BG = "#1f2026"
WAVE_REC = "#ff6b6b"
FONT_MAIN = ("PingFang SC", 12, "bold")
FONT_SMALL = ("PingFang SC", 10)

_x = (root.winfo_screenwidth() - W) // 2
_y = root.winfo_screenheight() - 80 - H   # 离底边 80 点，避开 Dock

overlay = tk.Toplevel(root)
overlay.overrideredirect(True)
overlay.attributes("-topmost", True)
try:
    root.tk.call("::tk::unsupported::MacWindowStyle", "style", overlay._w,
                 "help", "noActivates")
except Exception as e:
    log("mac_window_style_error %s" % type(e).__name__)
try:
    overlay.wm_attributes("-transparent", True)
except Exception as e:
    log("transparent_error %s" % type(e).__name__)
overlay.attributes("-alpha", 0.0)
overlay.geometry(f"{W}x{H}+{_x}+{_y}")
canvas = tk.Canvas(overlay, width=W, height=H, bg="systemTransparent",
                   highlightthickness=0, bd=0)
canvas.pack(fill="both", expand=True)

# 胶囊：两端半圆 + 中间矩形；Mac 的 Tk 画图自带抗锯齿
canvas.create_oval(0, 0, H, H, fill=BG, outline="")
canvas.create_rectangle(H / 2, 0, W - H / 2, H, fill=BG, outline="")
canvas.create_oval(W - H, 0, W, H, fill=BG, outline="")

halo = canvas.create_oval(0, 0, 0, 0, fill="#5a1f22", outline="")
dot = canvas.create_oval(0, 0, 0, 0, fill="#ff4d4f", outline="")
main_text = canvas.create_text(0, px(CY_STATUS), text="正在录音", anchor="w",
                               font=FONT_MAIN, fill="#f2f3f5")
time_text = canvas.create_text(0, px(CY_STATUS), text="0:00", anchor="w",
                               font=FONT_SMALL, fill="#8b909a")
bars = []
for i in range(BAR_COUNT):
    bx = px(PAD_L + (i + 0.5) * BAR_STEP)
    bars.append(canvas.create_line(bx, px(CY_WAVE), bx, px(CY_WAVE),
                                   fill=WAVE_REC, width=3, capstyle=tk.ROUND))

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

# 拿到提示框底层的 NSWindow：之后只用 orderFrontRegardless 显示（不激活 App、不抢键盘），
# 不再走 Tk 的 deiconify（Mac 上它会把整个 App 激活，导致输入框失焦）
_OVERLAY_TITLE = "voice_typer_overlay"
overlay.title(_OVERLAY_TITLE)
_ns_overlay = None
if NSApplication is not None:
    try:
        overlay.update_idletasks()
        overlay.update()
        for _w in NSApplication.sharedApplication().windows():
            if _w.title() == _OVERLAY_TITLE:
                _ns_overlay = _w
                break
        if _ns_overlay is not None:
            _ns_overlay.setIgnoresMouseEvents_(True)       # 鼠标点击穿透
            # 所有桌面可见 | 不随调度中心移动 | 全屏 App 上也能显示
            _ns_overlay.setCollectionBehavior_((1 << 0) | (1 << 4) | (1 << 8))
            _ns_overlay.orderOut_(None)
        else:
            log("overlay_nswindow_not_found")
    except Exception as e:
        log("overlay_nswindow_error %s" % type(e).__name__)
        _ns_overlay = None
if _ns_overlay is None:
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
        if _ns_overlay is not None:
            _ns_overlay.orderFrontRegardless()   # 显示但不激活，键盘留在输入框
        else:
            overlay.deiconify()
        _fade(1.0)
        if not ani_running:
            ani_running = True
            animate()


def hide_overlay(delay_ms=0, fast=False):
    """fast=True：粘贴上屏那一刻立刻收起，不做停留。"""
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
                    if _ns_overlay is not None:
                        _ns_overlay.orderOut_(None)
                    else:
                        overlay.withdraw()
                except Exception:
                    pass

        overlay.after(35 if fast else 170, finish)

    if delay_ms:
        overlay.after(delay_ms, do_hide)
    else:
        do_hide()


def _draw_dot(color, halo_color, breathing):
    """状态点固定 8 点；光晕 8~14 循环缩放，结束态不呼吸。"""
    if breathing:
        phase = 0.5 + 0.5 * math.sin(time.monotonic() * 2 * math.pi / 1.1)
        outer = 8 + 6 * phase
    else:
        outer = 10
    r = outer / 2
    canvas.coords(halo, dot_cx - r, dot_cy - r, dot_cx + r, dot_cy + r)
    canvas.itemconfig(halo, fill=halo_color)
    canvas.itemconfig(dot, fill=color)


def fmt_time(sec):
    sec = max(0, int(sec))
    return "%d:%02d" % (sec // 60, sec % 60)


def _layout_status():
    """状态点 + 主文字 + 计时整体居中，内容离两端半圆至少 30 点。"""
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
    mic_ready.set()                  # 麦克风真的送来声音了：可以放提示音
    if recording:
        data = indata.tobytes()
        chunks.append(data)
        arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        level = float(np.sqrt((arr * arr).mean())) if arr.size else 0.0


# 声卡开关很慢，放到单独线程；主线程只更新提示框和播提示音
mic_cmds = queue.Queue()
mic_done = threading.Event()
mic_ready = threading.Event()        # 开麦后第一批声音到达时置位


def mic_worker():
    global stream, actual_sr
    while True:
        cmd = mic_cmds.get()
        if cmd[0] == "quit":
            return
        if cmd[0] == "start":
            mic_ready.clear()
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
                    play_start_sound()     # 开麦失败也给个提示音
                    continue
            actual_sr = int(stream.samplerate)
            log("mic_open mode=%s sr=%d ms=%d" % (
                mode, actual_sr, int((time.perf_counter() - t0) * 1000)))
            # 参考 Handy：等麦克风第一批真实声音到了再放提示音（最多等 0.5 秒）
            got = mic_ready.wait(0.5)
            log("mic_ready=%s ms=%d" % (got, int((time.perf_counter() - t0) * 1000)))
            play_start_sound()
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


def _set_bar(i, h):
    x = px(PAD_L + (i + 0.5) * BAR_STEP)
    half = h / 2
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
            h = 3.0 + v * 24.0   # 最高 27 点：不碰文字和胶囊底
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


_PASTE_CTRL = keyboard.Controller()


def _send_cmd_v():
    """用 pynput 发 Cmd+V；权限不足时只记错误类型，不记任何文字。"""
    try:
        _PASTE_CTRL.press(keyboard.Key.cmd)
        try:
            _PASTE_CTRL.press("v")
            time.sleep(0.02)
            _PASTE_CTRL.release("v")
        finally:
            _PASTE_CTRL.release(keyboard.Key.cmd)
    except Exception as e:
        log("paste_key_error %s" % type(e).__name__)


def _restore_clipboard(old):
    try:
        if old:
            pyperclip.copy(old)
    except Exception:
        pass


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
            old = ""
            try:
                old = pyperclip.paste()
            except Exception:
                pass
            pyperclip.copy(text)
            give_focus_back(_target_app)  # 焦点万一被抢，先还给开始录音时的 App
            time.sleep(0.06)              # 剪贴板生效再按 Cmd+V（Handy 默认 60ms）
            _send_cmd_v()
            log("paste ms=%d" % int((time.perf_counter() - t2) * 1000))
            timer = threading.Timer(0.5, _restore_clipboard, args=(old,))
            timer.daemon = True
            timer.start()
            busy = False                  # 发出 Cmd+V 就放行下一次热键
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


def _warmup():
    """按下热键就预热 TLS：同一个 client 发一个轻量请求。"""
    t0 = time.perf_counter()
    try:
        client.models.list()
        log("warmup ms=%d" % int((time.perf_counter() - t0) * 1000))
    except Exception as e:
        log("warmup_error %s" % type(e).__name__)


def toggle():
    """轻按一次开始录，再轻按一次结束并识别；主线程只做即时反馈。"""
    global recording, busy, level, level_smooth, rec_start, last_duration_s
    if busy:
        log("hotkey busy")
        busy_hint()
        return
    if not recording:
        log("hotkey start")
        remember_target_app()       # 记住文字要粘贴到哪个 App
        chunks.clear()              # 提示音改由 mic_worker 在麦克风就绪后播放（Handy 同款顺序）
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
        if not chunks:
            events.put("empty")
            return
        busy = True
        threading.Thread(target=transcribe_and_paste, daemon=True).start()


# ---------------- 热键：右 Option 轻按 + Ctrl+Option+H ----------------
_tap_candidate = None       # [按下时间, 期间是否按过别的键]


def _is_tap_key(key):
    return (key == keyboard.Key.alt_r
            or getattr(key, "name", None) == TAP_KEY
            or getattr(key, "char", None) == TAP_KEY)


def _on_tap_press(key):
    global _tap_candidate           # 缺了它，一按键就 UnboundLocalError，监听线程直接挂掉
    if _is_tap_key(key):
        if _tap_candidate is None:
            _tap_candidate = [time.monotonic(), True]
        return
    if _tap_candidate is not None:
        _tap_candidate[1] = False


def _on_tap_release(key):
    global _tap_candidate
    if _is_tap_key(key) and _tap_candidate is not None:
        t0, valid = _tap_candidate
        _tap_candidate = None
        if valid and (time.monotonic() - t0) <= TAP_MAX_HOLD:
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
    update_menu_icon()
    root.after(20, poll_events)


# ---------------- 历史查看窗口（Mac 版从这里退出程序） ----------------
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

        self.detail = ctk.CTkTextbox(self.win, height=120, font=("PingFang SC", 13))
        self.detail.pack(fill="x", padx=12, pady=(0, 6))
        self.detail.configure(state="disabled")

        bar = ctk.CTkFrame(self.win)
        bar.pack(fill="x", padx=12, pady=(0, 12))
        self.count_label = ctk.CTkLabel(bar, text="")
        self.count_label.pack(side="left")
        ctk.CTkButton(bar, text="退出程序", width=90, fg_color="#b91c1c",
                      hover_color="#7f1d1d", command=quit_app).pack(side="left", padx=8)
        ctk.CTkButton(bar, text="复制这条", command=self.copy_selected).pack(side="right", padx=4)
        ctk.CTkButton(bar, text="删除这条", fg_color="#b91c1c", hover_color="#7f1d1d",
                      command=self.delete_selected).pack(side="right", padx=4)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()

    def close(self):
        self.win.withdraw()
        give_focus_back(_history_prev_app, timeout=0.2)   # 关掉历史，回到原来的 App

    def show(self):
        self.win.deiconify()
        self.win.lift()
        try:
            self.win.focus_force()
        except Exception:
            pass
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
_history_prev_app = None       # 打开历史前用户在用的 App


def quit_app():
    """Mac 版没有托盘，退出入口在历史窗口里。"""
    global recording
    log("quit")
    try:
        recording = False
        mic_cmds.put(("quit",))
    except Exception:
        pass
    for name in ("tap_listener", "hotkey_listener"):
        listener = globals().get(name)
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass
    root.after(0, root.quit)


def open_history():
    """热键监听在子线程里，转回主 Tk 线程创建/显示窗口。"""
    root.after(0, _open_history_main)


def _open_history_main():
    global _history_window, _history_prev_app
    front = frontmost_app()
    if front is not None and not _is_me(front):
        _history_prev_app = front
    if _history_window is None:
        _history_window = HistoryWindow()
    else:
        _history_window.show()


def request_permissions():
    """没权限时请系统弹窗，并把本 App 自动加进「辅助功能」「输入监控」列表，用户只需打开开关。"""
    try:
        import HIServices
        import Quartz
        if not HIServices.AXIsProcessTrusted():
            HIServices.AXIsProcessTrustedWithOptions(
                {HIServices.kAXTrustedCheckOptionPrompt: True})
            log("permission_prompt accessibility")
        if (hasattr(Quartz, "CGPreflightListenEventAccess")
                and not Quartz.CGPreflightListenEventAccess()):
            Quartz.CGRequestListenEventAccess()
            log("permission_prompt input_monitoring")
    except Exception as e:
        log("permission_prompt_error %s" % type(e).__name__)


# ---------------- 菜单栏图标（NSStatusItem，和 Tk 共用主线程的事件循环） ----------------
_status_item = None
_menu_target = None
_menu_icon_name = ""


def _menu_symbol(name):
    from AppKit import NSImage
    img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, "语音输入")
    if img is not None:
        img.setTemplate_(True)           # 跟随菜单栏深浅色
    return img


def setup_menu_bar():
    """菜单栏小话筒：开始/结束录音、查看历史、退出。"""
    global _status_item, _menu_target
    if NSApplication is None:
        return
    try:
        from AppKit import NSStatusBar, NSMenu, NSMenuItem, NSVariableStatusItemLength
        from Foundation import NSObject

        class VoiceTyperMenuTarget(NSObject):
            def toggleRecord_(self, sender):
                events.put(1)

            def openHistory_(self, sender):
                events.put("history")

            def quitApp_(self, sender):
                quit_app()

        _menu_target = VoiceTyperMenuTarget.alloc().init()
        _status_item = NSStatusBar.systemStatusBar().statusItemWithLength_(
            NSVariableStatusItemLength)
        menu = NSMenu.alloc().init()
        for title, action in (("开始 / 结束录音（轻按右 Option）", "toggleRecord:"),
                              ("查看历史（⌃⌥H）", "openHistory:"),
                              (None, None),
                              ("退出语音输入", "quitApp:")):
            if title is None:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
            item.setTarget_(_menu_target)
            menu.addItem_(item)
        _status_item.setMenu_(menu)
        _status_item.setVisible_(True)
        update_menu_icon()

        def _log_status_frame():          # 排查用：记录图标在屏幕上的位置
            try:
                w = _status_item.button().window()
                f = w.frame() if w is not None else None
                log("menu_bar frame=%s visible=%s" % (
                    None if f is None else (int(f.origin.x), int(f.origin.y),
                                            int(f.size.width), int(f.size.height)),
                    bool(_status_item.isVisible())))
            except Exception as e:
                log("menu_bar_frame_error %s" % type(e).__name__)
        root.after(1500, _log_status_frame)
    except Exception as e:
        log("menu_bar_error %s" % type(e).__name__)
        _status_item = None


def update_menu_icon():
    """录音时实心话筒，识别中省略号，平时空心话筒。主线程调用。"""
    global _menu_icon_name
    if _status_item is None:
        return
    name = "mic.fill" if recording else ("ellipsis.circle" if busy else "mic")
    if name == _menu_icon_name:
        return
    _menu_icon_name = name
    img = _menu_symbol(name)
    button = _status_item.button()
    if img is not None:
        button.setImage_(img)
        button.setTitle_("")
    else:
        button.setTitle_("🎤")


def run_preview():
    """不录音、不调 API，四个状态依次截图供验收。"""
    from PIL import ImageGrab

    if getattr(sys, "frozen", False):
        preview_dir = os.path.join(APP_DIR, "preview")
    else:
        preview_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "preview")
    os.makedirs(preview_dir, exist_ok=True)
    states = [("recording", ""), ("recognizing", ""),
              ("unclear", ""), ("error", "网络超时")]
    names = ["01_recording.png", "02_recognizing.png",
             "04_unclear.png", "05_error.png"]
    idx = [0]

    def capture(state, name):
        bbox = (_x - 20, _y - 20, _x + W + 20, _y + H + 20)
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
    log("preview start screen=%dx%d" % (root.winfo_screenwidth(),
                                        root.winfo_screenheight()))
    run_preview()
    root.mainloop()
else:
    if _PYNPUT_PATCH_ERROR:
        log("pynput_patch_error %s" % _PYNPUT_PATCH_ERROR)
    request_permissions()
    _load_start_sound()
    threading.Thread(target=mic_worker, daemon=True).start()
    tap_listener = keyboard.Listener(on_press=_on_tap_press, on_release=_on_tap_release)
    threading.Thread(target=tap_listener.run, daemon=True).start()
    hotkey_listener = keyboard.GlobalHotKeys({HISTORY_HOTKEY: lambda: events.put("history")})
    threading.Thread(target=hotkey_listener.run, daemon=True).start()
    init_db()
    setup_menu_bar()
    poll_events()
    if not _is_me(_launch_app):     # 启动时如果抢了焦点，还给原来的 App
        root.after(300, lambda: give_focus_back(_launch_app))
    root.mainloop()
