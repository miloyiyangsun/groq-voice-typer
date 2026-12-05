# -*- coding: utf-8 -*-
"""Ctrl+Space 开始/结束录音 -> Groq Whisper -> 文字直接粘贴到当前输入框。

每次识别的文字会存进本地 SQLite，保留 15 天，可点托盘图标查看/复制。

运行前:  pip install -r voice_typer_requirements.txt
运行:    python voice_typer.py
"""
import os
import io
import math
import struct
import time
import wave
import tempfile
import threading
import queue
import sys
import sqlite3
import datetime
import difflib
import random
import traceback

# pythonw / exe 启动时没有控制台，出错写进固定位置的日志，方便排查
_LOG_DIR = os.path.join(
    os.getenv("APPDATA") or os.path.expanduser("~"), "voice_typer"
)
os.makedirs(_LOG_DIR, exist_ok=True)
_LOG = os.path.join(_LOG_DIR, "voice_typer_error.log")
_SOUND_LOG = os.path.join(_LOG_DIR, "sound.log")
def _excepthook(t, v, tb):
    with open(_LOG, "w", encoding="utf-8") as f:
        f.write("".join(traceback.format_exception(t, v, tb)))
sys.excepthook = _excepthook

import numpy as np
import sounddevice as sd
import pyautogui
import pyperclip
import tkinter as tk
import customtkinter as ctk
from groq import Groq
from pynput import keyboard

# ---------------- 配置 ----------------
API_KEY = os.environ.get("GROQ_API_KEY")
if not API_KEY:
    raise SystemExit("请先设置环境变量 GROQ_API_KEY（见 README）")
MODEL = "whisper-large-v3"
PUNCT_MODEL = "qwen/qwen3.8-27b"   # 给识别结果补标点
# 显式超时：Groq SDK 默认 60s + 重试 2 次，网络抖动时能拖出 28s/70s
API_TIMEOUT = 20.0
PUNCT_TIMEOUT = 10.0
API_RETRIES = 0
HOTKEY = "<ctrl>+<space>"   # 若和输入法切换冲突，改成 "<ctrl>+<alt>+s"
HISTORY_HOTKEY = "<ctrl>+<alt>+h"   # 直接打开历史窗口
HISTORY_DAYS = 15           # 历史保留天数
# 提示音：akx/Notifications 的开源短音效（CC0），随脚一起打包
# Sharp 0.15s / Taptap 0.24s / Beeper 0.30s，短而不刺耳
SOUND_FILES = {
    "start": "sounds/Sharp.wav",
    "stop": "sounds/Taptap.wav",
    "done": "sounds/Beeper.wav",
}
try:
    OUT_DEVICE = sd.query_devices(kind="output")["index"]
except Exception:
    OUT_DEVICE = None

def resource_path(rel):
    """打包成 exe 后资源在 _MEIPASS，源码运行时就在脚本旁边。"""
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, rel.replace("/", os.sep))
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), rel.replace("/", os.sep))
# --------------------------------------

# 只允许一个实例，重复双击不会开两个热键监听
import ctypes
_MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\VoiceTyperSingleInstance")
if ctypes.windll.kernel32.GetLastError() == 183:
    sys.exit(0)

client = Groq(api_key=API_KEY)
sr = int(sd.query_devices(kind="input")["default_samplerate"])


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
stop_time = None
events = queue.Queue()

# 录音时屏幕底部中间的小提示框（不抢焦点、不进任务栏）
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")
root = ctk.CTk()          # CTk 是 tk.Tk 的子类，原来的 Tk 代码照常能用
root.withdraw()

overlay = tk.Toplevel(root)
overlay.overrideredirect(True)
overlay.attributes("-topmost", True)
W, H = 250, 64
_x = (root.winfo_screenwidth() - W) // 2
_y = root.winfo_screenheight() - 150
overlay.geometry(f"{W}x{H}+{_x}+{_y}")
canvas = tk.Canvas(overlay, width=W, height=H, bg="#202020", highlightthickness=0)
canvas.pack()
status_label = canvas.create_text(W // 2, 13, text="● 录音中…", fill="#ff5c5c",
                                  font=("Microsoft YaHei", 10))
bars = []
for i in range(13):
    x = 18 + i * 17
    bars.append(canvas.create_rectangle(x, 44, x + 8, 46, fill="#4ade80", outline=""))


def set_overlay(text, text_color, bar_color):
    """切换提示小窗的状态。只在主 Tk 线程里调用。"""
    canvas.itemconfig(status_label, text=text, fill=text_color)
    for bar in bars:
        canvas.itemconfig(bar, fill=bar_color)
    overlay.deiconify()


def log_event(msg):
    """把各阶段耗时写进 sound.log，方便看到底慢在哪。"""
    with open(_SOUND_LOG, "a", encoding="utf-8") as f:
        f.write("%s %s\n" % (datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3], msg))


def play_sound(name):
    """播放短音效：用 winsound 异步播放，不阻塞 Tk 主线程，也不碰 PortAudio。"""
    path = resource_path(SOUND_FILES[name])
    log_event("sound %s enter" % name)
    try:
        import winsound
        # SND_ASYNC 立刻返回；不经过 sounddevice，避免和麦克风流抢 PortAudio
        winsound.PlaySound(
            path,
            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
        )
        result = "ok(win-async)"
    except Exception as e:
        # 非 Windows / winsound 不可用时，丢到独立线程用 sounddevice 兜底
        def _fallback():
            try:
                with wave.open(path, "rb") as w:
                    rate = w.getframerate()
                    channels = w.getnchannels()
                    width = w.getsampwidth()
                    raw = w.readframes(w.getnframes())
                if width == 2:
                    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                elif width == 4:
                    samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
                else:
                    samples = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) / 128.0 - 1.0
                if channels > 1:
                    samples = samples.reshape(-1, channels).mean(axis=1)
                with sd.OutputStream(samplerate=rate, channels=1,
                                     dtype="float32", device=OUT_DEVICE) as ostream:
                    ostream.write(samples)
                log_event("sound %s ok(sd-thread)" % name)
            except Exception as e2:
                log_event("sound %s FAIL %r / %r" % (name, e, e2))
        threading.Thread(target=_fallback, daemon=True).start()
        result = "delegated(sd-thread)"
    log_event("sound %s %s" % (name, result))

# 关键：让提示窗口不抢走输入框的键盘焦点
try:
    import ctypes
    hwnd = int(overlay.winfo_id())
    user32 = ctypes.windll.user32
    GWL_EXSTYLE = -20
    WS_EX_NOACTIVATE = 0x08000000
    user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE,
                             user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE)
except Exception:
    pass
overlay.withdraw()


def audio_cb(indata, frames, time_info, status):
    """录音回调：只在 recording=True 时收集音频，并更新音量用于波形动画。"""
    global level
    if recording:
        data = indata.tobytes()
        chunks.append(data)
        arr = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        level = float(np.sqrt((arr * arr).mean())) if arr.size else 0.0


def animate():
    """小窗口里的波形：录音时跟音量，处理中时慢速呼吸，不出现空档。"""
    if recording:
        for i, bar in enumerate(bars):
            v = min(26.0, level / 1200.0 * 26.0)
            h = 4.0 + v * (0.35 + 0.65 * abs(math.sin(time.time() * 8 + i * 0.8)))
            x = 18 + i * 17
            canvas.coords(bar, x, 46 - h / 2, x + 8, 46 + h / 2)
    elif busy:
        for i, bar in enumerate(bars):
            h = 6.0 + 12.0 * abs(math.sin(time.time() * 4 + i * 0.55))
            x = 18 + i * 17
            canvas.coords(bar, x, 46 - h / 2, x + 8, 46 + h / 2)
    overlay.after(60, animate)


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
    return marks < max(1, len(text) // 40)


def add_punctuation(text):
    """只补标点。字词完全保持 Whisper 原文，模型顺手改的错别字也丢掉。"""
    if not _needs_punctuation(text):
        return text
    try:
        resp = client.with_options(timeout=PUNCT_TIMEOUT, max_retries=API_RETRIES).chat.completions.create(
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
        print("补标点失败，已保留原文:", e)
        return text


def save_wav():
    path = os.path.join(tempfile.gettempdir(), "voice_typer.wav")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"".join(chunks))
    return path


def transcribe_and_paste():
    """后台线程：上传 -> 识别 -> 粘贴。完成后通知主线程收起提示窗。"""
    global busy
    path = save_wav()
    ok = False          # False=失败，None=没识别到文字，True=成功
    t0 = time.time()
    log_event("api start model=%s" % MODEL)
    try:
        with open(path, "rb") as f:
            resp = client.with_options(timeout=API_TIMEOUT, max_retries=API_RETRIES).audio.transcriptions.create(
                file=("audio.wav", f.read()),
                model=MODEL,
                response_format="json",
                temperature=0,
            )
        text = (resp.text or "").strip()
        t1 = time.time()
        log_event("api done %.2fs textlen=%d" % (t1 - t0, len(text)))
        if not text:
            ok = None
            log_event("empty")
        else:
            text = add_punctuation(text)
            t2 = time.time()
            log_event("punct done %.2fs" % (t2 - t1))
            insert_transcript(text)   # 先存历史，粘贴失败也不丢
            old = pyperclip.paste()
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.6)
            if old:
                pyperclip.copy(old)
            print("已输入:", text)
            ok = True
            log_event("paste done %.2fs total %.2fs" %
                      (time.time() - t2, time.time() - (stop_time or t0)))
    except Exception as e:
        print("识别失败:", e)
        log_event("error %.2fs %r" % (time.time() - t0, e))
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
        events.put("empty" if ok is None else ("done" if ok else "error"))
        busy = False


def toggle():
    """按一次开始录，再按一次结束并识别。"""
    global recording, stream, busy, stop_time
    if busy:
        return
    if not recording:
        chunks.clear()
        level = 0.0
        recording = True
        # 先响提示音，再开麦克风，免得录音设备把喇叭占住听不到声音
        set_overlay("● 录音中…", "#ff5c5c", "#4ade80")
        play_sound("start")
        stream = sd.InputStream(samplerate=sr, channels=1, dtype="int16", callback=audio_cb)
        stream.start()
        print("开始录音…")
    else:
        recording = False
        stop_time = time.time()
        if stream is not None:
            stream.stop()
            stream.close()
            stream = None
        # 先响一声，再把画面切成处理中；小窗一直留着直到文字真正粘进去
        play_sound("stop")
        set_overlay("● 处理中…", "#fbbf24", "#fbbf24")
        print("录音结束，正在识别…")
        if not chunks:
            events.put("empty")
            return
        busy = True
        threading.Thread(target=transcribe_and_paste, daemon=True).start()


def poll_events():
    """热键和后台线程的事件统一回到主 Tk 线程执行，避免线程不安全。"""
    while not events.empty():
        ev = events.get()
        if ev == "history":
            open_history()
        elif ev == "done":
            overlay.withdraw()
            play_sound("done")
        elif ev == "error":
            canvas.itemconfig(status_label, text="● 识别失败", fill="#ff5c5c")
            root.after(1500, overlay.withdraw)
        elif ev == "empty":
            canvas.itemconfig(status_label, text="● 没听清", fill="#fbbf24")
            root.after(1500, overlay.withdraw)
        else:
            toggle()
    root.after(40, poll_events)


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


def on_toggle_hotkey():
    log_event("hotkey toggle")
    events.put(1)


listener = keyboard.GlobalHotKeys({
    HOTKEY: on_toggle_hotkey,
    HISTORY_HOTKEY: lambda: events.put("history"),
})
threading.Thread(target=listener.run, daemon=True).start()

init_db()
setup_tray()
animate()
poll_events()
root.mainloop()
