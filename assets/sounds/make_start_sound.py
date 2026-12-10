# -*- coding: utf-8 -*-
"""生成开始录音的提示音 start.wav：柔和、短促的上行"嘀嗒"两音，不削顶。

用法（仓库根目录）：python assets/sounds/make_start_sound.py
输出：assets/sounds/start.wav（44.1kHz、单声道、16 位，和旧文件格式一致）
"""
import os
import wave

import numpy as np

SR = 44100
PEAK = 0.45            # 峰值只到满格的 45%，留足余量，绝不削顶
DURATION = 0.12        # 总长 0.12 秒：Mac 版放完提示音才开麦，越短开麦越快


def tone(freq, start, length, total):
    """一个音：正弦 + 少量二次谐波（更温润），5ms 淡入 + 指数衰减。"""
    t = np.arange(int(length * SR)) / SR
    wave_ = np.sin(2 * np.pi * freq * t) + 0.15 * np.sin(2 * np.pi * 2 * freq * t)
    attack = np.minimum(t / 0.005, 1.0)          # 淡入，避免"咔哒"声
    decay = np.exp(-t / (length / 3.5))          # 像铃一样自然衰减
    out = np.zeros(total)
    i = int(start * SR)
    seg = wave_ * attack * decay
    out[i:i + len(seg)] += seg[:total - i]
    return out


def main():
    total = int(DURATION * SR)
    sound = (tone(784.0, 0.000, 0.07, total)      # G5 "嘀"
             + tone(1175.0, 0.040, 0.08, total))   # D6 "嗒"（上行，表示"开始"）
    fade = int(0.010 * SR)                          # 结尾 10ms 淡出，收得干净
    sound[-fade:] *= np.linspace(1.0, 0.0, fade)
    sound *= PEAK / np.abs(sound).max()             # 归一化到目标峰值
    pcm = np.round(sound * 32767).astype("<i2")

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "start.wav")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())
    print("已生成 %s（%.3f 秒，峰值 %.2f）" % (path, DURATION, PEAK))


if __name__ == "__main__":
    main()
