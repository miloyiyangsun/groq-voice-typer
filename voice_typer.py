# -*- coding: utf-8 -*-
"""Ctrl+Space 开始/结束录音 -> Groq Whisper -> 文字直接粘贴到当前输入框。

运行前:  pip install -r voice_typer_requirements.txt
        设置环境变量 GROQ_API_KEY（你的 Groq key）
运行:    python voice_typer.py
"""
import os
import math
import time
import wave
import tempfile
import threading
import queue
import sys
import traceback

# pythonw 启动时没有控制台，出错写进日志文件方便排查
_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_typer_error.log")
def _excepthook(t, v, tb):
    with open(_LOG, "w", encoding="utf-8") as f:
        f.write("".join(traceback.format_exception(t, v, tb)))
sys.excepthook = _excepthook

import numpy as np
import sounddevice as sd
import pyautogui
import pyperclip
import tkinter as tk
from groq import Groq
from pynput import keyboard

# ---------------- 配置 ----------------
# 从环境变量读取，不要把 key 写进代码或提交到仓库
API_KEY = os.environ.get("GROQ_API_KEY")
if not API_KEY:
    raise SystemExit("请先设置环境变量 GROQ_API_KEY（你的 Groq API key）")
MODEL = "whisper-large-v3"
PUNCT_MODEL = "qwen/qwen3.8-27b"   # 给识别结果补标点
HOTKEY = "<ctrl>+<space>"   # 若和输入法切换冲突，改成 "<ctrl>+<alt>+s"
# --------------------------------------

# 只允许一个实例，重复双击不会开两个热键监听
import ctypes
_MUTEX = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\VoiceTyperSingleInstance")
if ctypes.windll.kernel32.GetLastError() == 183:
    sys.exit(0)

client = Groq(api_key=API_KEY)
sr = int(sd.query_devices(kind="input")["default_samplerate"])

recording = False
busy = False
chunks = []
level = 0.0
stream = None
events = queue.Queue()

# 录音时屏幕底部中间的小提示框（不抢焦点、不进任务栏）
root = tk.Tk()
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
canvas.create_text(W // 2, 13, text="● 录音中…", fill="#ff5c5c",
                   font=("Microsoft YaHei", 10))
bars = []
for i in range(13):
    x = 18 + i * 17
    bars.append(canvas.create_rectangle(x, 44, x + 8, 46, fill="#4ade80", outline=""))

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
    """小窗口里的假波形：幅度跟随真实音量。"""
    if recording:
        for i, bar in enumerate(bars):
            v = min(26.0, level / 1200.0 * 26.0)
            h = 4.0 + v * (0.35 + 0.65 * abs(math.sin(time.time() * 8 + i * 0.8)))
            x = 18 + i * 17
            canvas.coords(bar, x, 46 - h / 2, x + 8, 46 + h / 2)
    overlay.after(60, animate)


# 硬校验用的“无关字符”：标点、空白、可能的包裹引号。只有这些允许被改动。
_IGNORABLE = "，。！？；：、,.!?;:…—－-~～\"'“”‘’「」『』（）()【】[]《》<> \t\r\n*`"

def _bare(s):
    """只留下真正的字词，用于比对模型有没有偷改内容。"""
    return "".join(ch for ch in s if ch not in _IGNORABLE)


def add_punctuation(text):
    """只在结尾没标点时补一次；字词有一个对不上就丢弃模型结果，保留原文。"""
    if text and text[-1] in "，。！？；：,.!?;:":
        return text
    try:
        resp = client.chat.completions.create(
            model=PUNCT_MODEL,
            messages=[
                {"role": "system", "content":
                 "你是标点助手。只给文本补上合适的标点符号，不改写、不增删字词、不翻译、不解释，保持原语言。"},
                {"role": "user", "content": text},
            ],
            temperature=0,
            max_tokens=512,
        )
        out = (resp.choices[0].message.content or "").strip().strip('"“”‘’「」『』`*\'')
        if out and _bare(out) == _bare(text):
            return out
        print("补标点结果与原文不符，已保留 Whisper 原文，未改动任何字词")
        return text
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
    """后台线程：上传 -> 识别 -> 粘贴。"""
    global busy
    path = save_wav()
    try:
        with open(path, "rb") as f:
            resp = client.audio.transcriptions.create(
                file=("audio.wav", f.read()),
                model=MODEL,
                response_format="json",
                temperature=0,
            )
        text = (resp.text or "").strip()
        if text:
            text = add_punctuation(text)
            old = pyperclip.paste()
            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.6)
            if old:
                pyperclip.copy(old)
            print("已输入:", text)
    except Exception as e:
        print("识别失败:", e)
    finally:
        busy = False
        try:
            os.remove(path)
        except OSError:
            pass


def toggle():
    """按一次开始录，再按一次结束并识别。"""
    global recording, stream, busy
    if busy:
        return
    if not recording:
        chunks.clear()
        level = 0.0
        recording = True
        stream = sd.InputStream(samplerate=sr, channels=1, dtype="int16", callback=audio_cb)
        stream.start()
        overlay.deiconify()
        print("开始录音…")
    else:
        recording = False
        if stream is not None:
            stream.stop()
            stream.close()
            stream = None
        overlay.withdraw()
        print("录音结束，正在识别…")
        if not chunks:
            return
        busy = True
        threading.Thread(target=transcribe_and_paste, daemon=True).start()


def poll_events():
    """热键在子线程里触发，统一回到主 Tk 线程执行，避免线程不安全。"""
    while not events.empty():
        events.get()
        toggle()
    root.after(40, poll_events)


listener = keyboard.GlobalHotKeys({HOTKEY: lambda: events.put(1)})
threading.Thread(target=listener.run, daemon=True).start()

animate()
poll_events()
root.mainloop()
