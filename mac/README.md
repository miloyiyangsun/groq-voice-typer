# 语音输入（macOS / Apple Silicon）

这里说明两件事：现有的 Groq 安装包怎么用，以及为 Mac 准备两款本地模型资源。当前 Mac 应用只支持 Groq 云端识别，没有四选一菜单；Windows 源码的四选一功能不等于 Mac 应用已经支持本地识别。

## 已有 Groq 安装包

现有安装包使用 Groq 云端 `whisper-large-v3`，历史记录、补标点、录音提示条和录音键都已包含在应用内。

1. 在 <https://console.groq.com/keys> 申请 API key。
2. 从 [最新版 Releases](https://github.com/miloyiyangsun/groq-voice-typer/releases/latest) 下载 `voice-typer-mac-arm64.zip`，解压后把 `语音输入.app` 拖进「应用程序」。
3. 应用未签名。在访达里右键 `语音输入.app` →「打开」，确认弹窗里再点「打开」。
4. 首次打开的弹框中粘贴 Groq key，点「保存并启动」。key 只保存在本机配置文件里。
5. 在「系统设置 → 隐私与安全性」给 `语音输入` 开启麦克风、辅助功能和输入监控权限，然后退出应用并重新打开。
6. 鼠标点进任意输入框，单独轻按一下右 Option 开始说话，再轻按一下结束。文字会自动粘贴；提示条不会抢输入焦点。
7. 按 Control + Option + H 打开历史窗口，可搜索、复制、删除最近 15 天的记录；也可从菜单栏话筒退出。

菜单栏话筒显示状态：空心待命、实心录音、省略号识别中。应用不显示 Dock 图标。

### 常见问题

- 按右 Option 没反应：确认「输入监控」里已允许 `语音输入`，改完要重新打开应用。按住不放、或和其他键一起按都不会触发。
- 提示条出现但文字没粘贴：确认「辅助功能」已允许 `语音输入`。识别结果也保存在历史里，可以复制出来。
- 总是提示没听清：确认「麦克风」权限，以及「系统设置 → 声音 → 输入」选的是正在使用的麦克风。
- 更新后突然失灵：macOS 会把新包当成另一个程序。在三个权限列表里移除旧的 `语音输入`，重新添加，并再次右键打开新包。
- Intel Mac 没有现成安装包，可以使用下面的源码运行方式。

## 本地模型资源准备

新版 Windows 源码使用的两款本地模型如下。Mac 侧按同型号准备文件；Apple Silicon 通过 Metal/MPS 使用 GPU，不需要 CUDA。

| 模型 | Windows 源码用法 | Mac 侧对应文件 |
|---|---|---|
| 完整版 Whisper Large V3（非 Turbo） | `Systran/faster-whisper-large-v3`，CTranslate2 + CUDA | `ggml-large-v3.bin`，来自 `ggerganov/whisper.cpp` |
| Qwen3-ASR-0.6B（Q8_0） | `Qwen3-ASR-0.6B-Q8_0.gguf`，本机 GPU 推理 | 同名 GGUF，来自 `handy-computer/Qwen3-ASR-0.6B-gguf` |

把两份模型直接下载到用户目录下的同一个位置：

```bash
mkdir -p "$HOME/VoiceTyperModels"
cd "$HOME/VoiceTyperModels"

curl -fL -o ggml-large-v3.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3.bin

curl -fL -o Qwen3-ASR-0.6B-Q8_0.gguf \
  https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf/resolve/main/Qwen3-ASR-0.6B-Q8_0.gguf
```

这只需要写入 `$HOME/VoiceTyperModels`，不必改动全局 pip 环境。当前 Mac 应用不会自动读取这些文件；本地识别的引擎适配和效果验证是另一项工作。Windows 侧的引擎、模型目录和部署步骤见 [WINDOWS_LOCAL.md](../WINDOWS_LOCAL.md)。

模型与推理引擎参考：[whisper.cpp 模型仓库](https://huggingface.co/ggerganov/whisper.cpp) · [whisper.cpp 引擎](https://github.com/ggml-org/whisper.cpp) · [Qwen3-ASR-0.6B GGUF](https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf) · [Qwen3-ASR-0.6B 原版权重](https://huggingface.co/Qwen/Qwen3-ASR-0.6B) · [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp)。版本区别见根 [README.md](../README.md)。

## 文件都在哪

- Groq key：`~/Library/Application Support/voice_typer/config.json`。也可通过环境变量 `GROQ_API_KEY` 提供。
- 历史记录：`~/Library/Application Support/voice_typer/history.db`。
- 运行日志：`~/Library/Logs/voice_typer/run.log`，只记耗时和错误类型。
- 本地模型：下载命令中的 `$HOME/VoiceTyperModels`。
- Windows 源码的模型选择文件 `asr_provider.txt` 属于 Windows 侧，当前 Mac 应用不使用。

## 从源码运行 / 自己打包

现有 Groq 版 Mac 源码需要 Python 3.10+。在 `mac/` 目录直接运行或打包：

```bash
bash run_from_source.sh
bash build_mac.sh
```

从源码运行时，麦克风等权限要给终端或所用的 Python，Dock 上会显示 Python 图标。自己打包的产物在 `dist/语音输入.app`。

在仓库根目录可以一键打包并安装，安装时会设置开机自启：

```bash
bash mac/install_app.sh
```

卸载用这条命令：

```bash
bash mac/install_app.sh --uninstall
```

热键常量在 `mac/voice_typer_mac.py` 顶部：`TAP_KEY`、`TAP_MAX_HOLD`、`HISTORY_HOTKEY`。Windows 源码的四选一入口见根 [README.md](../README.md)，它不属于当前 Mac 源码。

## 已知限制

- 未签名、未公证，首次打开和每次更新都需要手动放行。
- Release 只覆盖 Apple Silicon；Intel Mac 走源码方式，效果尚未验证。
- 输入监控权限对某些输入法或全屏应用可能失效，需要在系统设置里重新勾选。
- 当前 Mac 应用没有本地识别或四选一菜单；上面下载的文件是供 Mac 侧适配和验证的模型资源。
