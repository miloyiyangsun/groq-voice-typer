## 下载哪个

| 系统 | 文件 |
|---|---|
| Windows 10 / 11（64 位） | `voice-typer-windows-x64.exe` |
| Mac（Apple Silicon，M 系列芯片） | `voice-typer-mac-arm64.zip` |

用之前先在 <https://console.groq.com/keys> 建一个 Groq API key（`gsk_` 开头），第一次打开程序时粘贴进去。

## 三步上手

**Windows**
1. 双击 `voice-typer-windows-x64.exe`。SmartScreen 拦截时点「更多信息 → 仍要运行」（程序没有签名）。
2. 第一次打开会弹框，粘贴 Groq key，保存。
3. 光标点进任意输入框，按 **Ctrl + Space** 开始说话，再按一次 **Ctrl + Space** 结束，文字自动粘贴进去。

**Mac**
1. 解压 `voice-typer-mac-arm64.zip`，把 `语音输入.app` 拖进「应用程序」，第一次右键 →「打开」。
2. 粘贴 Groq key；在「系统设置 → 隐私与安全性」里给它 **麦克风、辅助功能、输入监控** 三个权限，然后退出重开。
3. 单独轻按一下 **右 Option** 开始说话，再轻按一下结束，文字自动粘贴进去。

详细说明见 [README](https://github.com/miloyiyangsun/groq-voice-typer#readme) 和 [Mac 说明](https://github.com/miloyiyangsun/groq-voice-typer/blob/main/mac/README.md)。

## 这一版改了什么

- 一段一段识别：按一次开始、再按一次结束，整段一起转成文字。
- 识别时不再给 Whisper 带提示词。以前的提示词会混进结果，还会让它漏字。
- 标点太少时（整段太稀，或连续 25 个字没有标点），再用 `qwen/qwen3.8-27b` 补一次标点。只加标点，一个字都不改。
- 中文旁边的半角标点自动转成全角。
- 屏幕底部改成圆角胶囊提示条：上面是状态，下面是实时音量波形。提示音和提示条同时出现，文字一上屏提示条就消失。
- 新增 Mac 版，识别、补标点、历史记录和 Windows 版完全一样。
