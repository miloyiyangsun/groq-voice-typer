# Windows：使用 Cloudflare 识别

本页只适用于**带四个识别模型按钮的新版 Windows 程序**（界面里有 `Cloudflare · Turbo`、`Groq · V3`、`本地 · Qwen3 GPU`、`本地 · Whisper GPU`）。旧版 README 中的 Groq-only 用法仍然有效，但没有 Cloudflare 模型选项。

Cloudflare 配置是**按当前 Windows 用户**保存的：配置脚本和语音输入程序必须以同一个用户身份运行。

## 1. 准备 Cloudflare 凭据

在 Cloudflare 控制台取得：

- **Account ID**：32 位十六进制字符串。
- **API Token**：具有 Workers AI 调用权限的 API Token（不要用全局密钥）。

不要把这些值贴进聊天、工单、issue 或命令行参数。

## 2. 写入本机配置

先退出正在运行的语音输入程序，然后在本仓库目录打开 PowerShell（无需管理员权限）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\configure_cloudflare.ps1
```

脚本依次提示输入 Account ID 和 API Token。Token 使用 `Read-Host -AsSecureString`，**输入时不显示**；脚本没有令牌参数，不联网、不写日志、不输出任何密钥。

写入结果只有两个文件，位于当前用户的 `%APPDATA%\voice_typer\`：

| 文件 | 格式 |
|---|---|
| `cf_account.txt` | UTF-8 **无 BOM**，内容仅为 32 位十六进制 Account ID（与 `voice_cloud.py` 的正则一致） |
| `cf_token.dpapi` | Windows **当前用户 DPAPI** 加密字节；无描述、无额外熵，使用 `CRYPTPROTECT_UI_FORBIDDEN`，可直接由 `voice_cloud.py` 解密 |

两个文件任一已存在时脚本会直接停止，**不会覆盖**。轮换凭据时，请手动把旧文件移到本仓库之外的私有位置（或删除），再重新运行脚本；不要把旧文件传上网。其他 Windows 用户或另一台电脑不能直接使用这个 `cf_token.dpapi`，必须在该用户下重新运行脚本。

## 3. 设置 / 切换识别模型

切换入口有两个：

- 打开历史窗口（`Ctrl + Alt + H`，或托盘右键 →「查看历史」），点击顶部的 **Cloudflare · Turbo** 按钮；
- 或直接托盘右键 →「识别模型」→ **Cloudflare · Turbo**。

当前选择保存在 `%APPDATA%\voice_typer\asr_provider.txt`（UTF-8 无 BOM，内容只有一个英文 ID：`cloudflare` / `groq` / `local` / `whisper`）。文件缺失或损坏时程序按默认值 `cloudflare` 处理。

- 录音或识别过程中不能切换；本次已经开始的录音会继续用开始时锁定的模型。
- 切到 Cloudflare 但没有凭据时，程序会提示「缺少Cloudflare凭据，已保留所选模型（不回退）」。先按第 2 步配置，再重新选择。
- 切到 Groq 或本地模型不会删除 Cloudflare 凭据；各服务之间**不会互相回退**。切到本地模型时音频不离开本机。
- 改完配置后重新打开程序，可让新配置立即生效。

## 4. 音频如何上传 Cloudflare

选中 Cloudflare 后，轻按左 Ctrl 开始录音，再轻按一次结束。程序把这段本地 WAV 交给 `voice_cloud.py` 的 `transcribe("cloudflare", wav)`：

1. 检查 WAV 是绝对路径且非空，最大 25 MiB；超限或空文件不会上传。
2. 将音频做 Base64，放进 JSON：`{"audio": "...", "task": "transcribe", "language": "zh"}`。
3. 用 `Authorization: Bearer <API Token>` 向
   `https://api.cloudflare.com/client/v4/accounts/<Account ID>/ai/run/@cf/openai/whisper-large-v3-turbo`
   发起 HTTPS POST。
4. 禁止重定向，连接超时 5 秒、读取超时 60 秒；不重试，也不改用 Groq 或本地服务。
5. 只把返回里的 `result.text` 作为识别文字。失败提示是简短中文原因加英文错误码，不记录音频路径、识别文字或令牌。

账户 ID、令牌文件、历史记录和日志都不应提交到仓库；`.gitignore` 已包含这些规则。
