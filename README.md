# groq-voice-typer

按一下热键说话，再按一下，Groq Whisper 识别出的中文就直接打进当前输入框。Windows 和 Mac 都有现成安装包，不用装 Python。

![录音中的胶囊提示条](assets/recording-indicator.png)

![正在识别的胶囊提示条](assets/recognizing-indicator.png)

## 快速开始（不用装 Python）

### 第 0 步：申请 Groq API key

打开 <https://console.groq.com/keys>，注册登录后点 **Create API Key**，复制 `gsk_` 开头的那串 key。第一次打开程序时要粘贴它。

### Windows 10 / 11

1. 到 [Releases 最新版](https://github.com/miloyiyangsun/groq-voice-typer/releases/latest) 下载 `voice-typer-windows-x64.exe`，放在哪都行，也可以改名成 `语音输入.exe`。
2. 双击运行。程序没有签名，SmartScreen 拦截时点「更多信息 → 仍要运行」。
3. 第一次打开会弹一个小框，粘贴 Groq key，点「保存并启动」。之后不会再问。
4. 右下角托盘出现一个绿色麦克风图标，说明已经在后台待命（可能藏在托盘的「^」里）。
5. 鼠标点进任意输入框，**单独轻按一下左 Ctrl** 开始说话，说完再轻按一下。屏幕底部的提示条消失时，文字已经粘贴进去了。轻按是指按下后 0.4 秒内松开、中间没按别的键也没点鼠标，所以平时用 Ctrl + C、Ctrl + 鼠标点击、Ctrl + 滚轮都不会误触发。
6. 按 **Ctrl + Alt + H**，或右键托盘图标选「查看历史」，打开历史记录。退出也在托盘图标的右键菜单里。

开机自动启动：按 Win + R，输入 `shell:startup` 回车，把 exe 的快捷方式放进打开的文件夹。

### Mac（Apple Silicon，M 系列芯片）

1. 到 [Releases 最新版](https://github.com/miloyiyangsun/groq-voice-typer/releases/latest) 下载 `voice-typer-mac-arm64.zip`，解压后把 `语音输入.app` 拖进「应用程序」。
2. 第一次打开要在访达里右键 `语音输入.app` →「打开」，弹窗里再点「打开」（程序没有签名）。
3. 弹框里粘贴 Groq key，点「保存并启动」。
4. 打开「系统设置 → 隐私与安全性」，给 `语音输入` 打开 **麦克风**、**辅助功能**、**输入监控** 三个权限，然后退出程序再打开一次。
5. 鼠标点进任意输入框，**单独轻按一下右 Option** 开始说话，说完再轻按一下。文字会自动粘贴进去。
6. 按 **Control + Option + H** 打开历史记录，历史窗口底部有「退出程序」。

Mac 版的录音键是右 Option。更详细的说明和常见问题见 [mac/README.md](mac/README.md)。

### 两个系统对照

| | Windows | Mac |
|---|---|---|
| 开始 / 结束录音 | 单独轻按左 Ctrl | 单独轻按右 Option |
| 打开历史 | Ctrl + Alt + H，或托盘图标右键 →「查看历史」 | Control + Option + H |
| 退出 | 托盘图标右键 →「退出」 | 历史窗口底部「退出程序」 |
| Groq key 保存在 | `%APPDATA%\voice_typer\config.json` | `~/Library/Application Support/voice_typer/config.json` |
| 历史记录 | `%APPDATA%\voice_typer\history.db` | `~/Library/Application Support/voice_typer/history.db` |
| 运行日志 | `%APPDATA%\voice_typer\run.log` | `~/Library/Logs/voice_typer/run.log` |

## 它怎么工作

- 一段一段识别：按一次开始录，再按一次结束，整段录音一次性交给 Groq 的 `whisper-large-v3` 识别。识别时不带提示词，避免提示词混进结果或让模型漏字。
- 如果整段标点太稀，或者有连续 25 个字没有任何标点，再用 Groq 上的 `qwen/qwen3.8-27b` 补一次标点。
- **只加标点，不改字**：补完后逐字对齐 Whisper 原文，模型改的错别字、换的词、翻译全部丢弃，只保留新增的标点。
- 中文旁边的半角标点（, ? ! : ; ( )）自动转成全角。
- 不到 0.5 秒的录音当成误触，不上传也不粘贴；Whisper 对静音常编出来的「Thank you.」这类结果也会丢掉，不会粘进输入框。
- 文字通过剪贴板粘贴，粘贴后把你原来剪贴板里的内容放回去。
- 识别结果存在本机 SQLite，保留最近 **15 天**，历史窗口里可搜索、复制、删除。
- 屏幕底部有一条圆角胶囊提示条：上面一行是状态，下面是实时音量波形；识别时显示流动的波纹；文字一上屏提示条就消失；没听清或失败时短暂提示后自动消失。提示条不抢输入焦点。
- 开始录音时播一次短提示音，和提示条同时出现。

![历史记录窗口](assets/history-window.png)

## API key 的三种给法

按优先级读取：

1. 环境变量 `GROQ_API_KEY`（可在 PowerShell 里用 `$env:GROQ_API_KEY = "gsk_你的key"`，或用 `setx GROQ_API_KEY "gsk_你的key"` 永久设置）。
2. 配置文件：Windows 在 `%APPDATA%\voice_typer\config.json`，macOS 在 `~/Library/Application Support/voice_typer/config.json`，其他系统在 `~/.voice_typer/config.json`，内容格式 `{"api_key": "你的 key"}`。
3. 两者都没有时，程序启动会弹一个小输入框，粘贴 key 后自动保存进上面的配置文件；取消则退出。

仓库不含任何真实 key。`.env.example` 只是格式示例，不会自动加载。

## 从源码运行 / 自己打包（Windows）

需要 Python 3.10+。

```powershell
pip install -r voice_typer_requirements.txt
python voice_typer.py
```

检查 key 和 Groq 连通性：

```powershell
python voice_typer.py --self-test
```

它只读取 key、创建 client 并请求一次模型列表，结果写进 `%APPDATA%\voice_typer\run.log`（`self_test ok` 或 `self_test_error`），不显示界面、不开麦克风、不注册热键。

用一段录音离线检查识别效果：

```powershell
python voice_typer.py --test-file 你的录音.wav
```

它会把 Whisper 原文、补标点和转全角后的结果打印在控制台，不粘贴、不碰剪贴板、不写历史。

热键和模型常量在脚本顶部：`TAP_KEY` 是录音键（默认 `ctrl_l`，即左 Ctrl；想用右 Ctrl 改成 `ctrl_r`），`TAP_MAX_HOLD` 是轻按的最长时间，`HISTORY_HOTKEY` 是打开历史的组合键。

自己打包：

```powershell
pip install pyinstaller
pyinstaller voice_typer_windows.spec --noconfirm
```

输出在 `dist/语音输入.exe`。spec 使用仓库内相对路径，提示音会一起打进包里；运行时 key 仍从上面三种方式读取，不会打进 exe。

Mac 从源码运行和自己打包见 [mac/README.md](mac/README.md)。推送 `v*` 标签时，GitHub Actions 会同时打出 Windows exe 和 Mac zip 并发布到 Releases。

## 隐私

- 音频只发给 Groq 做识别，不会在本地离线转写，也不会发给其他服务。
- 识别文字只存本机 SQLite 历史，不上传；`run.log` 只记耗时和运行状态，不记识别文字和 API key。
- 程序里没有硬编码 key；配置文件保存在本机用户目录，别把填好的 `config.json` 传上网。

## 提示音来源与许可

`assets/sounds/start.wav` 由本仓库的 `assets/sounds/make_start_sound.py` 生成（柔和、短促的上行"嘀嗒"，不削顶），没有第三方素材，详见 `assets/sounds/LICENSE.txt`。
