# groq-voice-typer

**最简洁、最 simple 的 Groq 语音 API 包装方式，最原生的体验。**

一个 Python 文件，没有框架，没有复杂封装。按住热键说话，松开就把 Groq Whisper 识别出来的文字直接打到你正在用的输入框里。录音时屏幕底部会有一个小小的小窗，绿条跟着声音跳动。每次识别的文字还会存进本地历史，保留 15 天，随时能找回来复制。

![录音中的提示小窗](assets/recording-indicator.png)

按一次 **Ctrl + Space** 开始录音，再按一次结束，文字自动粘贴到当前光标所在位置。就这样，没别的步骤。

## 它做了什么

1. 用 `sounddevice` 从麦克风采音
2. 用 Groq 官方 SDK `groq` 把音频发给 `whisper-large-v3` 转写，显式 20 秒超时、不自动重试，避免网络抖动拖出一分钟的等待
3. 如果识别结果结尾没有标点，再用 Groq 上的 `qwen/qwen3.8-27b` 补一次标点
4. 先写进本地 SQLite 历史，再用剪贴板 + `Ctrl+V` 把文字送进当前输入框，然后还原你原来的剪贴板
5. 托盘图标提供「查看历史 / 退出」，历史窗口能搜索、复制、删除单条记录

第 3 步有硬校验：把模型输出和 Whisper 原文做文本对齐，**原文字一个不动地全部保留**，只取模型新插入的标点。模型就算顺手把错别字改正、换了词、翻译了，那些改动也全部丢掉。所以它**只会加标点，不会改字、不会翻译、不会删你的内容**。长句子哪怕结尾已经有句号，只要中间几乎没有标点，也照样会补。

## 安装

需要 Python 3.10+。

```bash
pip install -r voice_typer_requirements.txt
```

设置你自己的 Groq API key（本仓库不包含任何 key）：

```powershell
# Windows PowerShell（临时）
$env:GROQ_API_KEY = "gsk_你的key"
```

```bash
# macOS / Linux
export GROQ_API_KEY="gsk_你的key"
```

Windows 想永久生效可以用：

```powershell
setx GROQ_API_KEY "gsk_你的key"
```

也可以复制 `.env.example` 成 `.env` 自己填，然后在启动脚本里加载它。

## 运行

```bash
python voice_typer.py
```

Windows 上也可以用 `pythonw.exe voice_typer.py` 静默启动，没有控制台窗口。

## 用法

1. 把光标点进任意输入框（浏览器、微信、Word 都可以）
2. 按 **Ctrl + Space**，先响一声提示音，然后才打开麦克风、底部出现红色「● 录音中…」小窗
3. 说话
4. 再按一次 **Ctrl + Space**，先响一声提示音，然后小窗立刻变成黄色「● 处理中…」，绿条改成慢速呼吸
5. 文字真正粘贴进输入框后小窗才消失，同时响两声结束音，中间没有不知道在干嘛的空档。识别失败会短暂显示「● 识别失败」，没听清会显示「● 没听清」

热键在脚本顶部的 `HOTKEY` 常量里，和你的输入法冲突的话自己换一个，比如 `<ctrl>+<alt>+s`。提示音用的是开源音效包 [akx/Notifications](https://github.com/akx/Notifications) 里的三个短音（CC0）：`Sharp.wav` 0.15s（开始）、`Taptap.wav` 0.24s（结束录音）、`Beeper.wav` 0.30s（完成），文件都在 `sounds/` 目录下，`SOUND_FILES` 常量里可以换。提示音用 `winsound` 的 `SND_ASYNC` 异步播放，不阻塞主线程，也不经过 `sounddevice` 的 PortAudio，避免和麦克风流抢音频设备；非 Windows 上才用独立线程 + `sounddevice` 兜底。

`%APPDATA%\voice_typer\sound.log` 会记下每次热键、提示音是否发出，以及 `api start / api done / punct done / paste done` 各阶段耗时，方便看到底是 API 慢还是本机慢。超时与重试次数可以在 `API_TIMEOUT`、`PUNCT_TIMEOUT`、`API_RETRIES` 里调。

### 历史记录

- 每次识别成功都会自动存一条，保留最近 **15 天**，启动时自动清理更旧的。
- 点右下角托盘里的小话筒图标 → **查看历史**，或者按 **Ctrl + Alt + H** 直接打开。
- 窗口里可以输入关键词搜索、点一条看全文、**复制这条**、**删除这条**。
- 数据库文件不在代码旁边，Windows 在 `%APPDATA%\voice_typer\history.db`，方便打包后仍然能写。

![历史记录窗口](assets/history-window.png)

## 隐私和费用

- 录音会上传到 Groq 的 API 做识别，不会在本地离线转写。
- `GROQ_API_KEY` 只从环境变量读取，代码里没有硬编码，仓库里也没有你的 key。
- 补标点会额外调用一次 Groq 的 chat 模型；已经有标点的文本不会再调用。
- 识别文字只存本地 SQLite，不上传；路径见上面的「历史记录」。
- 识别失败会在控制台打印原因；用 `pythonw` / exe 启动时错误写到 `%APPDATA%\voice_typer\voice_typer_error.log`。

## 打包成 exe

```bash
pip install pyinstaller
pyinstaller --noconfirm --windowed --onefile --name 语音输入 --add-data "sounds;sounds" voice_typer.py
```

生成的可执行文件在 `dist/语音输入.exe`。它运行时仍然从环境变量读 key，所以分发给别人时不要把你的 key 打进去。

## 平台说明

开箱即用是针对 **Windows** 的：提示框用了 Windows 专有调用做「不抢焦点」，开机自启用 Startup 文件夹里的快捷方式。

**macOS 没有开箱即用，需要你自己改几处**：

- 删除或包住单实例锁那几行 `ctypes.windll.kernel32...`，Mac 没有 `windll`
- `Ctrl+Space` 在 macOS 是切换输入法，会被系统截走，换一个热键
- 粘贴键从 `"ctrl", "v"` 改成 `"command", "v"`
- 给 Python / `.app` 打开「输入监控」「辅助功能」「麦克风」权限，改完要重启程序
- 字体 `"Microsoft YaHei"` Mac 上没有，可以换成系统字体
- 如果打成 `.app`，Info.plist 里要加 `NSMicrophoneUsageDescription`，否则麦克风会被静默拒绝
- Homebrew 的 Python 默认不带 Tkinter，建议用 python.org 的安装包或 `brew install python-tk`

这些改动留给使用者自己处理，本仓库保持最简单、最原生的单文件形态。
