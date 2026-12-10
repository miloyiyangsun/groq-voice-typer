# 语音输入（macOS / Apple Silicon）

单独轻按一下右 Option 开始录音，再轻按一下结束；Groq Whisper 识别后自动粘贴到当前输入框。识别、补标点、转全角、15 天本地历史、底部胶囊提示条和提示音，都和 Windows 版完全一样，只是热键不同。

## 三分钟上手

1. **申请 Groq API key**：打开 <https://console.groq.com/keys>，注册登录后点 **Create API Key**，复制 `gsk_` 开头的 key。
2. **下载**：到 [Releases 最新版](https://github.com/miloyiyangsun/groq-voice-typer/releases/latest) 下载 `voice-typer-mac-arm64.zip`，双击解压，把 `语音输入.app` 拖进「应用程序」文件夹。
3. **第一次打开**：程序没有签名，直接双击会被 macOS 拦下。在访达的「应用程序」里**右键** `语音输入.app` →「打开」，弹窗里再点一次「打开」。（也可以在终端执行 `xattr -dr com.apple.quarantine /Applications/语音输入.app`，之后就能正常双击。）
4. **粘贴 key**：弹出的小框里粘贴刚才的 key，点「保存并启动」。只需要做一次。
5. **给三个权限**：打开「系统设置 → 隐私与安全性」，在下面三项里分别添加并打开 `语音输入`：
   - **麦克风**：没有它录不到声音。
   - **辅助功能**：没有它没法发送 Cmd + V，文字粘贴不进去。
   - **输入监控**：没有它听不到右 Option，按了没反应。

   通常第一次用到相应功能时 macOS 会自己弹窗询问，点允许即可；没弹窗就在系统设置里点「+」手动添加。**给完权限后退出程序再打开一次。**
6. **开始用**：鼠标点进任意输入框，**单独轻按一下右 Option**（按下后 0.4 秒内松开，中间不要按别的键），听到提示音、屏幕底部出现提示条后开始说话；说完再轻按一下右 Option，文字会自动粘贴进去，提示条随即消失。
7. **看历史 / 退出**：点菜单栏的小话筒图标，可以开始/结束录音、查看历史、退出；也可以按 **Control + Option + H** 直接打开历史窗口，搜索、复制、删除最近 15 天的记录。

程序运行时不显示 Dock 图标，只在菜单栏放一个小话筒：空心是待命，实心是录音中，省略号是识别中。录音提示条不会抢走输入框的焦点。

## 常见问题

- **按右 Option 没反应**：检查「输入监控」里 `语音输入` 是否打开；改完要退出重开。按住不放、或者和别的键一起按，都不会触发。
- **提示条出来了，但字没有粘贴进去**：检查「辅助功能」里 `语音输入` 是否打开。识别出的文字也存在历史里，按 Control + Option + H 可以复制出来。
- **录不到声音，总是提示没听清**：检查「麦克风」权限，以及「系统设置 → 声音 → 输入」选的是不是你正在用的麦克风。
- **更新到新版本后突然失灵**：macOS 会把新包当成另一个程序。在麦克风、辅助功能、输入监控三个列表里，把旧的 `语音输入` 用「−」删掉，再重新添加新的。新包第一次打开也要再右键 →「打开」一次。
- **Intel 芯片的 Mac**：Releases 里没有现成的包，用下面的「从源码运行」。

## 开机自启

用下面的 `install_app.sh` 安装时会自动设置（`~/Library/LaunchAgents/local.voicetyper.plist`）。也可以手动：「系统设置 → 通用 → 登录项与扩展 → 登录项」，点「+」添加 `语音输入.app`。

## 文件都在哪

- Groq key：`~/Library/Application Support/voice_typer/config.json`（权限 600，只在本机）。也可以改用环境变量 `GROQ_API_KEY` 提供。
- 历史记录：`~/Library/Application Support/voice_typer/history.db`
- 运行日志：`~/Library/Logs/voice_typer/run.log`，只记耗时和错误类型，不记识别文字和 key。

## 从源码运行 / 自己打包

- 不打包直接跑：在本目录运行 `bash run_from_source.sh`（需要本机 Python 3.10+）。这时麦克风等权限要给「终端」或你用的 Python，Dock 上会显示 Python 图标。
- 自己打包：在本目录运行 `bash build_mac.sh`，产物在 `dist/语音输入.app`。
- 一键打包并安装：在仓库根目录运行 `bash mac/install_app.sh`，会打包、装进「应用程序」、加图标并设置开机自启；改了代码后再运行一次即可更新。卸载用 `bash mac/install_app.sh --uninstall`。
- 要改热键，编辑 `voice_typer_mac.py` 顶部的 `TAP_KEY`、`TAP_MAX_HOLD`、`HISTORY_HOTKEY` 常量。Windows 版用的是单独轻按右 Ctrl；Mac 键盘大多没有右 Control，所以这里用右 Option。

## 已知限制

- 未签名、未公证，首次打开和每次更新都要手动放行一次。
- 只在 Apple Silicon（GitHub Actions 的 macos-latest 机器）上打包，作者没有在真机上逐项测过；Intel Mac 未验证。
- 输入监控权限对某些输入法或全屏应用可能失效，需要在系统设置里重新勾选。
