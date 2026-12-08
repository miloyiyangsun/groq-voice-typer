# 语音输入（macOS / Apple Silicon）

轻量语音输入：单独轻按右 Option 开始录音，再轻按一次结束；Groq Whisper 识别后自动粘贴到当前输入框。带 15 天本地历史、底部胶囊提示框和提示音。

## 下载与安装

- 从 GitHub Releases 下载 `语音输入-mac-arm64.zip`（<https://github.com/miloyiyangsun/groq-voice-typer/releases>），解压得到 `语音输入.app`。
- 或自己打包：在本目录运行 `bash build_mac.sh`，产物在 `dist/语音输入.app`。
- 不打包直接跑：`bash run_from_source.sh`（需要本机 Python 3.10+）。

## 第一次打开未签名应用

应用未签名、未公证，macOS 会提示“无法打开，因为来自身份不明的开发者”。二选一：

1. 在访达中右键 `语音输入.app` → “打开”，弹窗里再点一次“打开”；
2. 在终端执行 `xattr -dr com.apple.quarantine 语音输入.app`，然后正常双击打开。

## 第一次运行：粘贴 Groq key

首次启动会弹出小输入框，粘贴你的 Groq API key（形如 `gsk_你的key`），点“保存并启动”。key 只保存在本机 `~/Library/Application Support/voice_typer/config.json`（权限 600）；也可以事先用环境变量 `GROQ_API_KEY` 提供。取消输入框则程序退出。

运行日志在 `~/Library/Logs/voice_typer/run.log`，只记耗时和错误类型，不记识别文字和 key。历史在 `~/Library/Application Support/voice_typer/history.db`。

## 必须给的三个权限

在“系统设置 → 隐私与安全性”里逐项添加并打开：

1. **麦克风**：允许 `语音输入` 使用麦克风（源码运行时需要给终端或 Python 相应权限）。否则录不到声音。
2. **辅助功能**：添加 `语音输入.app` 并打开，程序才能发送 Cmd+V 把文字粘贴到当前输入框。
3. **输入监控**：添加 `语音输入.app` 并打开，程序才能监听右 Option 轻按和 Ctrl+Option+H。

改完权限后退出并重新打开应用。 macOS 通常在首次触发相应功能时弹出授权提示，也可以在系统设置里手动添加。

## 用法

- **单独轻按右 Option**（按下后 0.4 秒内松开，期间没按别的键）：开始 / 结束录音。按住或按着别的键不会触发。
- **Control+Option+H**：打开历史窗口，可搜索、复制、删除最近 15 天的记录。
- 历史窗口底部的“退出程序”按钮：退出。Mac 版没有托盘图标；打包后的 `.app` 运行时不显示 Dock 图标（源码运行仍会显示 Python 的 Dock 图标）。
- 要改热键，编辑 `voice_typer_mac.py` 顶部的 `TAP_KEY`、`TAP_MAX_HOLD`、`HISTORY_HOTKEY` 常量。Ctrl+Space 在 Mac 上默认用于切换输入法，所以没有沿用 Windows 版的热键。

## 开机自启

“系统设置 → 通用 → 登录项与扩展 → 登录项”，点“+”添加 `语音输入.app`；或在访达中右键应用选择“打开时登录”。

## 已知限制

- 没有托盘菜单，退出只能走历史窗口的“退出程序”。
- 未签名、未公证，首次打开需要手动放行；每次更新包都要重新放行。
- 只在 Apple Silicon（GitHub Actions 的 macos-latest 机器）上打包测试，Intel Mac 未验证。
- 输入监控权限对某些输入法或全屏应用可能失效，需要在系统设置里重新勾选。
