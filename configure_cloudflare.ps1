#Requires -Version 5.1
<#
.SYNOPSIS
  为当前 Windows 用户安全写入 Cloudflare Workers AI 识别所需的本地配置。

.DESCRIPTION
  只写两个文件：
    %APPDATA%\voice_typer\cf_account.txt   UTF-8 无 BOM 的 32 位十六进制账户 ID
    %APPDATA%\voice_typer\cf_token.dpapi   当前 Windows 用户 DPAPI 加密的令牌

  令牌只通过 Read-Host -AsSecureString 读取；脚本不接受令牌命令行参数，
  不联网、不写日志、不读取其他配置、不输出令牌或账户 ID。
  目标文件已存在时直接退出，绝不覆盖。
#>
[CmdletBinding()]
param()

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

function Stop-Setup {
    param([string]$Message)
    Write-Error $Message
    exit 1
}

if ($env:APPDATA -notmatch '\S') {
    Stop-Setup '无法定位当前用户的 APPDATA，配置未写入。'
}

# 只使用 Windows API；明文 Token 不进入 PowerShell 字符串、命令行或日志。
$nativeSource = @'
using System;
using System.Runtime.InteropServices;
using System.Text;

namespace VoiceTyperCloudflareSetup
{
    internal struct DATA_BLOB
    {
        public uint cbData;
        public IntPtr pbData;
    }

    public static class Native
    {
        private const uint CRYPTPROTECT_UI_FORBIDDEN = 0x1;

        [DllImport("crypt32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CryptProtectData(
            ref DATA_BLOB pDataIn,
            IntPtr szDataDescr,
            IntPtr pOptionalEntropy,
            IntPtr pvReserved,
            IntPtr pPromptStruct,
            uint dwFlags,
            out DATA_BLOB pDataOut);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern IntPtr LocalFree(IntPtr hMem);

        // bstr 来自 SecureString。直接按 UTF-16 字符读取并编码为 UTF-8，
        // 不创建保存令牌明文的托管字符串。
        public static byte[] SealSecureBstr(IntPtr bstr)
        {
            if (bstr == IntPtr.Zero) throw new InvalidOperationException("empty_token");

            char[] chars = null;
            byte[] utf8 = null;
            DATA_BLOB input = new DATA_BLOB();
            DATA_BLOB output = new DATA_BLOB();

            try
            {
                int byteLen = Marshal.ReadInt32(bstr, -4);
                if (byteLen < 0 || (byteLen % 2) != 0)
                    throw new InvalidOperationException("bad_secure_input");

                int charLen = byteLen / 2;
                chars = new char[charLen];
                for (int i = 0; i < charLen; i++)
                    chars[i] = (char)Marshal.ReadInt16(bstr, i * 2);

                // 与 voice_cloud.py 一致：只接受去首尾空白后的单行 UTF-8 文本。
                int start = 0;
                int end = charLen;
                while (start < end && char.IsWhiteSpace(chars[start])) start++;
                while (end > start && char.IsWhiteSpace(chars[end - 1])) end--;
                if (start == end) throw new InvalidOperationException("empty_token");

                int count = end - start;
                for (int i = 0; i < count; i++)
                {
                    char c = chars[start + i];
                    if (c == '\r' || c == '\n')
                        throw new InvalidOperationException("multiline_token");
                }

                utf8 = new byte[Encoding.UTF8.GetByteCount(chars, start, count)];
                Encoding.UTF8.GetBytes(chars, start, count, utf8, 0);

                input.cbData = (uint)utf8.Length;
                input.pbData = Marshal.AllocHGlobal(utf8.Length);
                Marshal.Copy(utf8, 0, input.pbData, utf8.Length);

                // 与 save_cf_token.py / voice_cloud.py 相同的 CurrentUser DPAPI 格式：
                // 无描述、无额外熵、CRYPTPROTECT_UI_FORBIDDEN。
                if (!CryptProtectData(ref input, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero,
                                      IntPtr.Zero, CRYPTPROTECT_UI_FORBIDDEN, out output))
                    throw new InvalidOperationException("dpapi_protect_failed");

                if (output.pbData == IntPtr.Zero || output.cbData == 0)
                    throw new InvalidOperationException("dpapi_empty_output");

                byte[] sealedBlob = new byte[(int)output.cbData];
                Marshal.Copy(output.pbData, sealedBlob, 0, sealedBlob.Length);
                return sealedBlob;
            }
            finally
            {
                if (chars != null) Array.Clear(chars, 0, chars.Length);
                if (utf8 != null) Array.Clear(utf8, 0, utf8.Length);
                if (input.pbData != IntPtr.Zero)
                {
                    Marshal.FreeHGlobal(input.pbData);
                    input.pbData = IntPtr.Zero;
                }
                if (output.pbData != IntPtr.Zero)
                {
                    LocalFree(output.pbData);
                    output.pbData = IntPtr.Zero;
                }
            }
        }
    }
}
'@
if ($null -eq ('VoiceTyperCloudflareSetup.Native' -as [type])) {
    Add-Type -TypeDefinition $nativeSource -ErrorAction Stop
}

$configDir = Join-Path $env:APPDATA 'voice_typer'
$accountPath = Join-Path $configDir 'cf_account.txt'
$tokenPath = Join-Path $configDir 'cf_token.dpapi'

if ((Test-Path -LiteralPath $accountPath) -or (Test-Path -LiteralPath $tokenPath)) {
    Stop-Setup '配置已存在，未做任何修改。轮换凭据时请先手动移走旧文件，再重新运行本脚本。'
}

$accountId = (Read-Host -Prompt '请输入 Cloudflare 账户 ID（32 位十六进制）').Trim()
if ($accountId -cnotmatch '^[0-9a-fA-F]{32}$') {
    Stop-Setup '账户 ID 格式无效，配置未写入。'
}

$secureToken = $null
$bstr = [IntPtr]::Zero
$sealed = $null
try {
    $secureToken = Read-Host -AsSecureString -Prompt '请输入 Cloudflare API Token（输入内容不显示）'
    $bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    $sealed = [VoiceTyperCloudflareSetup.Native]::SealSecureBstr($bstr)
}
catch {
    Stop-Setup '令牌不可用或当前用户 DPAPI 加密失败，配置未写入。'
}
finally {
    if ($bstr -ne [IntPtr]::Zero) {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    if ($null -ne $secureToken) {
        $secureToken.Dispose()
    }
}

$accountBytes = $null
$accountCreated = $false
$tokenCreated = $false
try {
    [System.IO.Directory]::CreateDirectory($configDir) | Out-Null
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false, $true)
    $accountBytes = $utf8NoBom.GetBytes($accountId)

    $stream = [System.IO.File]::Open(
        $accountPath, [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {
        $stream.Write($accountBytes, 0, $accountBytes.Length)
        $stream.Flush($true)
    }
    finally {
        $stream.Dispose()
    }
    $accountCreated = $true

    $stream = [System.IO.File]::Open(
        $tokenPath, [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {
        $stream.Write($sealed, 0, $sealed.Length)
        $stream.Flush($true)
    }
    finally {
        $stream.Dispose()
    }
    $tokenCreated = $true

    Write-Output 'Cloudflare 配置已写入当前用户目录。请重新打开语音输入程序并选择 Cloudflare 模型。'
}
catch {
    # 只回滚本次新建的文件；绝不动事先存在的文件。
    if ($accountCreated -and -not $tokenCreated) {
        try { Remove-Item -LiteralPath $accountPath -Force -ErrorAction SilentlyContinue } catch { }
    }
    if ($tokenCreated -and -not $accountCreated) {
        try { Remove-Item -LiteralPath $tokenPath -Force -ErrorAction SilentlyContinue } catch { }
    }
    Stop-Setup '写入配置失败（可能已有文件或权限不足），未覆盖任何现有文件。'
}
finally {
    if ($null -ne $accountBytes) {
        [System.Array]::Clear($accountBytes, 0, $accountBytes.Length)
    }
    if ($null -ne $sealed) {
        [System.Array]::Clear($sealed, 0, $sealed.Length)
    }
}
