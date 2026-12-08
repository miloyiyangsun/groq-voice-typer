# groq-voice-typer

按一下热键说话，松开就把 Groq Whisper 识别出的中文直接打进当前输入框。单文件 Python 程序，没有框架，没有复杂封装。

![录音中的胶囊提示条](assets/recording-indicator.png)

![正在识别的胶囊提示条](assets/recognizing-indicator.png)

## 功能

- **Ctrl + Space** 开始录音，再按一次结束并自动粘贴，低延迟（提示音走 WASAPI 常驻输出流，约 3ms）。
- 用 Groq 官方 SDK 调用 `whisper-large-v3` 识别；长句标点太少时，再用 Groq 上的 `qwen/qwen3.8-27b` 补一次标点。
- **只加标点，不改字**：逐字对齐 Whisper 原文，模型改的错别字、换词、翻译全部丢弃，只保留新增的标点。
- 识别结果自动存入本地 SQLite，保留最近 **15 天**；按 **Ctrl + Alt + H** 或点托盘图标打开历史窗口，可搜索、复制、删除。
- 系统托盘提供「查看历史 / 退出」。
- 屏幕底部有一条圆角胶囊提示条：录音显示实时音量波形，识别显示流动波纹，没听清或失败短暂提示后自动消失，不抢焦点。
- 开始录音时播一次短提示音，声音文件随仓库附带。

![历史记录窗口](assets/history-window.png)

## Windows 安装与运行

需要 Python 3.10+，麦克风权限正常。

```powershell
pip install -r voice_typer_requirements.txt
python voice_typer.py
```

API key 有三种给法，按优先级读取：

1. 环境变量 `GROQ_API_KEY`（可在 PowerShell 里用 `$env:GROQ_API_KEY = "gsk_你的key"`，或用 `setx GROQ_API_KEY "gsk_你的key"` 永久设置）。
2. 配置文件：Windows 在 `%APPDATA%\voice_typer\config.json`，macOS 在 `~/Library/Application Support/voice_typer/config.json`，其他系统在 `~/.voice_typer/config.json`，内容格式 `{"api_key": "你的 key"}`。
3. 两者都没有时，程序启动会弹一个小输入框，粘贴 key 后自动保存进上面的配置文件；取消则退出。

仓库不含任何真实 key。`.env.example` 只是格式示例，不会自动加载。

检查 key 和 Groq 连通性：

```powershell
python voice_typer.py --self-test
```

它只读取 key、创建 client 并请求一次模型列表，结果写进 `%APPDATA%\voice_typer\run.log`（`self_test ok` 或 `self_test_error`），不显示界面、不开麦克风、不注册热键。

把光标点进任意输入框，按 **Ctrl + Space** 说话，再按一次即可。热键和模型常量在脚本顶部，可按自己的输入法习惯改。

## Windows 打包

```powershell
pip install pyinstaller
pyinstaller voice_typer_windows.spec --noconfirm
```

输出在 `dist/语音输入.exe`。spec 使用仓库内相对路径，提示音会一起打进包里；运行时 key 仍从上面三种方式读取，不会打进 exe。

## Mac 版

见 [mac/README.md](mac/README.md)。

## 隐私

- 音频只发给 Groq 做识别，不会在本地离线转写，也不会发给其他服务。
- 识别文字只存本机 SQLite 历史，不上传；`run.log` 只记耗时和运行状态，不记识别文字和 API key。
- 程序里没有硬编码 key；配置文件保存在本机用户目录，别把填好的 `config.json` 传上网。

## 提示音来源与许可

`assets/sounds/start.wav` 来自 [akx/Notifications](https://github.com/akx/Notifications) 的 `Sharp.wav`，许可为 **CC BY 3.0 或 CC0 1.0**（双许可），详见 `assets/sounds/LICENSE.txt`。
