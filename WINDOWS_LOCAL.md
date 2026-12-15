# Windows 本地 GPU 双模型 + 标点引擎复现说明

本页说明如何在 Windows 10/11 x64 上复现“本地 Qwen3-ASR GPU / 本地 Whisper Large-v3 GPU / 本地标点引擎”。公开仓库只保留源码和文档；原生 DLL、Python wheel、GGUF、Whisper 模型、标点 ONNX 模型和 venv 都是本机运行资源，不从仓库分发，也不要提交进 Git。

- `local`：Qwen3-ASR 0.6B GGUF，经 `transcribe.cpp` 原生库推理，优先 Vulkan。
- `whisper`：faster-whisper Large-v3（非 turbo），CTranslate2 CUDA，`int8_float16`。
- 标点：sherpa-onnx CT-Transformer ONNX，只给文字补标点，不改字。
- 两条识别链路都是本地 stdin/stdout JSON 子进程协议；选本地时不读取云端 key，也不回退云端。
- 需要 Python 3.10 x64。两个本地引擎都用到 `audioop`，不要改用 Python 3.13+。

## 1. 目录布局

所有引擎路径都相对仓库根解析。可用 `VOICE_TYPER_ROOT` 指定仓库根（必须是绝对路径）；老本机源码里可能出现旧变量名，公开版统一用这个名字。

```text
<仓库根>/
  voice_typer.py
  qwen_local_engine.py
  voice_punct_client.py
  voice_punct.py
  voice_typer_work/
    gpu_v3/
      qwen/engine.py
      whisper/engine.py
      whisper/venv/Scripts/python.exe            [本机创建]
      whisper/models/Systran--faster-whisper-large-v3/
        config.json  model.bin  preprocessor_config.json
        tokenizer.json  vocabulary.json          [本机下载]
    qwen_local/                                   [注意：不在 gpu_v3/qwen 下]
      engine-0.4.0/transcribe-native-windows-x86_64-cpu-vulkan/
        transcribe.dll  ggml*.dll  contract.json  licenses/
      py/
        transcribe_cpp/  transcribe_cpp-0.4.0.dist-info/
    punct_v1/engine/
      engine.py
      deps/sherpa_onnx/  deps/sherpa_onnx_core/
      model/zh_en_20240412/model.onnx  tokens.json
```

在仓库根打开 PowerShell，先设置本次会话的根路径：

```powershell
$env:VOICE_TYPER_ROOT = (Get-Location).Path
$root = $env:VOICE_TYPER_ROOT
```

> 这些本地资源可能位于 clone 目录内。提交前用 `git status --short` 检查；DLL、wheel、模型、venv 一律不要入库，用本地未跟踪排除规则处理。

## 2. 主程序环境

安装 Python 3.10 x64（Qwen 和标点客户端默认找 `%LOCALAPPDATA%\Programs\Python\Python310\python.exe`），然后只装源码依赖：

```powershell
py -3.10 --version
py -3.10 -m pip install -r voice_typer_requirements.txt
```

不需要 PyTorch，也不需要 Groq key 才能跑本地模式。云端 HTTPS 请求已统一用 `requests`（`voice_typer_requirements.txt` 不再依赖已移除的 `groq` 包）；Groq key 只在本机 `config.json` 中使用，本地 provider 不读取它。

路径覆盖变量（均为本地文件路径，不接收任何用户数据）：

| 变量 | 用途 |
|---|---|
| `VOICE_TYPER_ROOT` | 仓库根，包含 `voice_typer.py` 和 `voice_typer_work/` |
| `VOICE_TYPER_QWEN_PYTHON` | 跑 Qwen 引擎的 Python 3.10 |
| `VOICE_TYPER_QWEN_ENGINE` | `gpu_v3\qwen\engine.py` |
| `VOICE_TYPER_WHISPER_PYTHON` | `gpu_v3\whisper\venv\Scripts\python.exe` |
| `VOICE_TYPER_WHISPER_ENGINE` | `gpu_v3\whisper\engine.py` |

## 3. Qwen3-ASR GGUF（GPU）

上游来源：

| 组件 | 来源 | 版本 / 文件 |
|---|---|---|
| 原生推理库 | [handy-computer/transcribe.cpp v0.4.0](https://github.com/handy-computer/transcribe.cpp/releases/tag/v0.4.0) | `transcribe-native-0.4.0-windows-x86_64-cpu-vulkan.tar.gz`（内含 `transcribe.dll`、`ggml*.dll`、`ggml-vulkan.dll`） |
| Python 绑定 | 同一 release | `transcribe_cpp-0.4.0-py3-none-any.whl`，导入名 `transcribe_cpp`，MIT |
| GGUF 模型 | [handy-computer/Qwen3-ASR-0.6B-gguf](https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf) | `Qwen3-ASR-0.6B-Q8_0.gguf`，Apache-2.0 |

把两个 release 文件先手动下载到临时下载目录，再在本机展开/安装：

```powershell
$dl = Join-Path $env:TEMP 'vt-qwen-0.4.0'
$dest = Join-Path $root 'voice_typer_work\qwen_local\engine-0.4.0\transcribe-native-windows-x86_64-cpu-vulkan'
New-Item -ItemType Directory -Force -Path $dest | Out-Null
tar -xzf (Join-Path $dl 'transcribe-native-0.4.0-windows-x86_64-cpu-vulkan.tar.gz') -C $dest --strip-components=1
py -3.10 -m pip install --no-deps --target (Join-Path $root 'voice_typer_work\qwen_local\py') (Join-Path $dl 'transcribe_cpp-0.4.0-py3-none-any.whl')
```

`--no-deps` 是有意的：原生库由上一步的目录提供，引擎会设置 `TRANSCRIBE_LIBRARY` 指向 `transcribe.dll`，不要额外全局安装 native provider。若 `tar --strip-components=1` 不适用，手工把压缩包内容拷到 `$dest`，使 `transcribe.dll` 直接位于该目录。

模型放到 Hugging Face 默认缓存中的任一 snapshot 子目录：

```text
%USERPROFILE%\.cache\huggingface\hub\models--handy-computer--Qwen3-ASR-0.6B-gguf\snapshots\<revision>\Qwen3-ASR-0.6B-Q8_0.gguf
```

引擎启动时后台加载模型，按 `vulkan → cuda → rocm` 选后端，并校验设备必须是 GPU/iGPU；没有可用 GPU 后端就直接报 `gpu_backend_unavailable`，**不回退 CPU**。排障时可设 `QWEN_GPU_DIAG=1`，诊断只写 stderr，stdout 仍只有一行一个 JSON。

## 4. Whisper Large-v3 CUDA（独立 venv）

上游来源：[Systran/faster-whisper-large-v3](https://huggingface.co/Systran/faster-whisper-large-v3)（MIT）。引擎把 `config.json`、`model.bin`、`preprocessor_config.json`、`tokenizer.json`、`vocabulary.json` 当作本地转换模型直接读取，不调用 Hugging Face Hub；本机实测 Python 包为 `faster-whisper==1.2.1`、`ctranslate2==4.9.3`。

创建 venv 并安装 Python 依赖（这不会下载语音模型）：

```powershell
$whisper = Join-Path $root 'voice_typer_work\gpu_v3\whisper'
$wpy = Join-Path $whisper 'venv\Scripts\python.exe'
py -3.10 -m venv (Join-Path $whisper 'venv')
& $wpy -m pip install --upgrade pip
& $wpy -m pip install faster-whisper==1.2.1 ctranslate2==4.9.3 numpy `
  nvidia-cuda-runtime-cu12 nvidia-cuda-nvrtc-cu12 nvidia-cublas-cu12 nvidia-cudnn-cu12
```

从上面的模型仓库手动取得 5 个文件，放到：

```text
<仓库根>\voice_typer_work\gpu_v3\whisper\models\Systran--faster-whisper-large-v3\
```

CUDA DLL 就在该 venv 内，不复制到 `System32`，也不改全局 PATH：

```text
<venv>\Lib\site-packages\nvidia\cuda_runtime\bin
<venv>\Lib\site-packages\nvidia\cuda_nvrtc\bin
<venv>\Lib\site-packages\nvidia\cublas\bin
<venv>\Lib\site-packages\nvidia\cudnn\bin
```

引擎启动时用 `os.add_dll_directory()` 加这四个目录并把它们前置到子进程 `PATH`，再预加载 `cudart64_12.dll`、`nvrtc64_120_0.dll`、`cublasLt64_12.dll` 等。它要求 `ctranslate2.get_cuda_device_count() >= 1`，设备固定 `cuda`、计算类型 `int8_float16`，没有 CPU 回退。运行期设了 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`。需要支持 CUDA 12 的 NVIDIA 驱动。

## 5. 本地标点引擎

来源：[k2-fsa/sherpa-onnx punctuation-models](https://github.com/k2-fsa/sherpa-onnx/releases/tag/punctuation-models)，模型包名 `sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12.tar.bz2`（用非 int8 包）。把包内的 `model.onnx`、`tokens.json` 放到 `voice_typer_work\punct_v1\engine\model\zh_en_20240412\`。

依赖只装进引擎自己的 `deps/`，不污染全局 Python（1.12.14 没有 cp310 win_amd64 wheel，故固定 1.12.40）：

```powershell
$punct = Join-Path $root 'voice_typer_work\punct_v1\engine'
py -3.10 -m pip install --no-deps --target (Join-Path $punct 'deps') `
  sherpa-onnx==1.12.40 sherpa-onnx-core==1.12.40
```

客户端用同一个 Python 3.10 启动隐藏子进程，`cwd` 为引擎目录，只传最小环境变量（`SystemRoot`/`PATH`/`PATHEXT` 和 UTF-8 标志），不传 APPDATA、凭据或用户目录。首次请求 6 秒、后续 3 秒；模型或依赖缺失时客户端原样返回输入文字。引擎用 `OfflinePunctuationModelConfig(ct_transformer=model.onnx, num_threads=1)`，并把模型输出与原文逐字对齐，只保留新增标点。

## 6. 选择本地模型并启动

在仓库根运行：

```powershell
# 先 cd 到仓库根，再执行：
$env:VOICE_TYPER_ROOT = (Get-Location).Path
py -3.10 voice_typer.py
```

在托盘菜单切换 `本地 · Qwen3 GPU` 或 `本地 · Whisper GPU`；选择写进 `asr_provider.txt` 的只是英文 ID。切换时会先关闭另一个引擎释放显存，再异步预热目标引擎。本地识别失败会显示错误，不会偷偷改用云端。启动本地模式不需要 API key。

测试隔离：启动前把 `$env:APPDATA` 指向临时空目录，避免碰到真实历史、配置和日志；退出该 shell 即恢复。

## 7. 只用合成数据的冒烟检查

以下步骤不读用户录音、不用真实转写、不联网。先确认资源已放好；没有 GPU 时会直接收到错误码，这是预期结果。

无 GPU / CI 环境只跑离线自测：`python voice_typer.py --self-test`。它核对四项模型定义、模块导入与合成标点样例（原文只增标点、错误建议回退），不读配置、密钥、音频，也不启动模型。需要验证本机 GPU 引擎时才用 `python voice_typer.py --self-test-local`，该命令需要模型文件与可用显卡。

Windows PowerShell 5.1 把管道字符串送给子进程时默认不是 UTF-8；向标点引擎发送中文 JSON 前先设置无 BOM 的 UTF-8 管道/控制台编码（PowerShell 7 可跳过）：

```powershell
$OutputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
```

生成 1 秒静音 WAV（纯合成）：

```powershell
$wav = Join-Path $env:TEMP 'vt-synthetic-1s.wav'
py -3.10 -c 'import sys,wave; w=wave.open(sys.argv[1],"wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\x00\x00"*16000); w.close()' $wav
$wavAbs = (Resolve-Path -LiteralPath $wav).ProviderPath
```

Qwen 引擎（首次加载模型可能几十秒，静音返回空 `text` 也属正常）：

```powershell
$qp = if ($env:VOICE_TYPER_QWEN_PYTHON) { $env:VOICE_TYPER_QWEN_PYTHON } else { Join-Path $env:LOCALAPPDATA 'Programs\Python\Python310\python.exe' }
$qe = Join-Path $root 'voice_typer_work\gpu_v3\qwen\engine.py'
$env:QWEN_GPU_DIAG = '1'
$wavAbs | & $qp -X utf8 -u $qe
```

Whisper 引擎：

```powershell
$wpy = Join-Path $root 'voice_typer_work\gpu_v3\whisper\venv\Scripts\python.exe'
$we = Join-Path $root 'voice_typer_work\gpu_v3\whisper\engine.py'
$wavAbs | & $wpy -X utf8 -u $we
```

标点引擎（合成短句）：

```powershell
$pe = Join-Path $root 'voice_typer_work\punct_v1\engine\engine.py'
'{"text":"今天天气不错"}' | & $qp -X utf8 -u $pe
```

每条输入只应对应 stdout 的一行 JSON；不要向他人提供真实录音、真实转写、配置内容或日志原文，只报错误码、Python 包版本和“路径是否存在”。

## 8. 常见错误码

| 现象 | 检查 |
|---|---|
| `engine_missing` | `transcribe.dll` 与 `ggml*.dll` 是否直接在 `qwen_local\engine-0.4.0\transcribe-native-windows-x86_64-cpu-vulkan\` |
| `model_missing` | GGUF 是否位于 HF snapshot 子目录；Whisper 五个文件是否齐全 |
| `gpu_backend_unavailable` / `gpu_verify_failed` | Qwen 需要可用 Vulkan/CUDA/ROCm GPU 驱动；没有 CPU 回退 |
| `cuda_unavailable` | Whisper venv 的四个 `nvidia\...\bin` 目录、CUDA 12 驱动、`ctranslate2` 是否可用 |
| `dependency_missing` | `transcribe_cpp` 是否装在 `qwen_local\py`，或 venv 依赖是否完整 |
| `audio_too_long` | 单段 WAV 最长 300 秒 |
| 标点总是返回原文 | `punct_v1\engine\deps` 中 sherpa-onnx 包与 `model\zh_en_20240412\model.onnx` 是否齐全 |
| Whisper 退出时 `CLEANUP_ERROR` / `FLUSH_CHILD_ERROR` | 原生库卸载/最终 flush 异常；stdout 结果已尝试输出，先检查驱动和 venv 版本 |

## 9. 隐私与许可

- 本地 provider 不请求云端、不读取 API key；音频路径只在主程序与子进程之间传递，引擎不写日志。
- 文档里的测试全部是静音 WAV 和合成短句；不包含任何用户内容。
- 第三方 DLL/wheel/模型按上游许可使用，`transcribe.cpp` 与 Python 绑定为 MIT，Qwen GGUF 为 Apache-2.0，Systran Whisper 转换模型页面标注 MIT；标点模型按其 release 页面许可。
- 不要把下载物、venv、真实配置或日志提交到仓库。

### 依赖来源

- [transcribe.cpp v0.4.0 release](https://github.com/handy-computer/transcribe.cpp/releases/tag/v0.4.0)
- [transcribe.cpp v0.4.0 release assets（API）](https://api.github.com/repos/handy-computer/transcribe.cpp/releases/tags/v0.4.0)
- [Qwen3-ASR-0.6B-gguf](https://huggingface.co/handy-computer/Qwen3-ASR-0.6B-gguf/tree/main)
- [Systran/faster-whisper-large-v3](https://huggingface.co/Systran/faster-whisper-large-v3/tree/main)
- [sherpa-onnx punctuation-models](https://github.com/k2-fsa/sherpa-onnx/releases/tag/punctuation-models)
- [sherpa-onnx punctuation-models release assets（API）](https://api.github.com/repos/k2-fsa/sherpa-onnx/releases/tags/punctuation-models)
