# groq-voice-typer

轻按一下热键开始说话，再轻按一下，识别出的文字会直接打进当前输入框。

先选版本：

| 版本 | 识别方式 | 入口 |
|---|---|---|
| 已有 Release 安装包（Windows / Mac） | 仅 Groq 云端 `whisper-large-v3` | [下载最新版](https://github.com/miloyiyangsun/groq-voice-typer/releases/latest) |
| 新版 Windows 源码（尚未发布 Release） | 四选一：两个云端模型 + 两个本地 GPU 模型 | 从源码运行，见下文 |
| 当前 Mac 应用 | 仅 Groq 云端 | Mac 安装包；本地模型准备见 [mac/README.md](mac/README.md) |

已有 Release 和源码不是同一个版本：安装包不能切换模型；Windows 源码的四选一也不在 Mac 应用里。

![录音中的胶囊提示条](assets/recording-indicator.png)

![正在识别的胶囊提示条](assets/recognizing-indicator.png)

## 使用入口

### 已有 Release：Groq 安装包

Windows 下载 `voice-typer-windows-x64.exe`，Mac 下载 `voice-typer-mac-arm64.zip`。两者都在[最新版 Releases](https://github.com/miloyiyangsun/groq-voice-typer/releases/latest)；程序未签名，首次打开按系统提示放行。

首次启动会弹框填写 Groq API key，可在 <https://console.groq.com/keys> 申请。Windows 单独轻按左 Ctrl 开始/结束录音，Mac 单独轻按右 Option；两者都按 Ctrl/Control + Alt/Option + H 打开历史。Windows 也可右键托盘图标查看历史或退出；Mac 从菜单栏话筒查看历史或退出。历史只保存在本机，保留最近 15 天。

Mac 还需在「系统设置 → 隐私与安全性」给应用开启麦克风、辅助功能和输入监控权限，改完重新打开应用。常见问题见 [mac/README.md](mac/README.md)。

### 新版 Windows 源码：四选一

按 Ctrl + Alt + H 打开历史窗口，或右键托盘图标 →「识别模型」切换。录音开始时锁定本次模型，缺凭据或缺本地资源时保留所选模型，不回退到其他服务。选择只写进本机 `asr_provider.txt`。

| 选项 | 处理方式 | 准备 |
|---|---|---|
| Cloudflare · Turbo | 上传到 Cloudflare Workers AI，使用 `@cf/openai/whisper-large-v3-turbo` | 按 [CLOUDFLARE.md](CLOUDFLARE.md) 配置账户 ID 和 API token |
| Groq · V3 | 上传到 Groq，使用完整版 `whisper-large-v3` | 选中 Groq 且缺 key 时弹框填写；环境变量也可提供 |
| 本地 · Qwen3 GPU | `Qwen3-ASR-0.6B` 的 `Q8_0` GGUF，本机 GPU 推理，优先 Vulkan，无需 CUDA | 引擎、模型和 GPU 驱动需自行准备 |
| 本地 · Whisper GPU | 完整版 `whisper-large-v3`（非 Turbo），CTranslate2 + CUDA，`int8_float16` | 引擎、模型和 NVIDIA CUDA 环境需自行准备 |

两类本地模型都要另行下载，本地标点引擎也要另行安装；仓库不分发这些资源。完整目录、部署和排障见 [WINDOWS_LOCAL.md](WINDOWS_LOCAL.md)。

## Mac 本地模型准备

新版 Windows 的两款本地模型分别是：

- 完整版 **Whisper Large V3（非 Turbo）**：Windows 用 `Systran/faster-whisper-large-v3` 的 CTranslate2 转换版；Mac 侧对应 [whisper.cpp](https://github.com/ggml-org/whisper.cpp) 的 `ggml-large-v3.bin`。
- **Qwen3-ASR-0.6B（Q8_0）**：Windows 用 `Qwen3-ASR-0.6B-Q8_0.gguf`；Mac 侧对应 [Qwen3-ASR-0.6B-gguf](https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf) 的同名文件，推理端参看 [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp)。

Apple Silicon 可由 Metal/MPS 使用 GPU，不需要 CUDA。当前 Mac 应用还没有本地识别或四选一菜单，下载模型不会自动启用它们。下载命令和模型来源放在 [mac/README.md#本地模型资源准备](mac/README.md#本地模型资源准备)。

## 从源码运行

新版 Windows 源码需要 Python 3.10 x64。基础依赖：

```powershell
py -3.10 -m pip install -r voice_typer_requirements.txt
py -3.10 voice_typer.py
```

离线基础检查（四个 provider 定义、模块导入和合成标点样例；不读配置、密钥或音频，不联网，也不检查 GPU）：

```powershell
py -3.10 voice_typer.py --self-test
```

可选的本地引擎检查，需要本机引擎文件、模型和可用 GPU：

```powershell
py -3.10 voice_typer.py --self-test-local
```

用 WAV 检查当前所选模型：

```powershell
py -3.10 voice_typer.py --test-file synthetic.wav
```

`--test-file` 不写历史、日志或剪贴板，但会走与实时识别相同的链路：选云端时该音频会上传到所选服务，只有选本地时音频才留在机器上。请只用合成音频做演示测试。

热键常量在 `voice_typer.py` 顶部：`TAP_KEY`、`TAP_MAX_HOLD`、`HISTORY_HOTKEY`。Windows 打包命令：

```powershell
py -3.10 -m pip install pyinstaller
py -3.10 -m PyInstaller voice_typer_windows.spec --noconfirm
```

输出在 `dist/语音输入.exe`。Mac 从源码运行和打包见 [mac/README.md](mac/README.md)。

## 识别与隐私

- 已有 Release 把音频发给 Groq；新版 Windows 源码选中云端时，只发给该选项对应的服务。
- 新版 Windows 源码的本地选项不上传音频，本地标点引擎只给文字补标点，不改字。
- 识别文字只存本机 SQLite 历史；日志不记识别文字或 key。仓库不含任何真实凭据，`.env.example` 只是格式示例。

## 提示音来源与许可

`assets/sounds/start.wav` 由本仓库的 `assets/sounds/make_start_sound.py` 生成，没有第三方素材，详见 `assets/sounds/LICENSE.txt`。
