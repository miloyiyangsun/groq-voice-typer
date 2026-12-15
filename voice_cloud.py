# -*- coding: utf-8 -*-
"""云端语音识别：Cloudflare Workers AI / Groq Whisper。

对外接口：
  transcribe("cloudflare" | "groq", wav绝对路径) -> 纯文字
  cloud_ready(provider) -> bool（只看本地配置是否存在，不解密、不联网）

隐私与安全：不写日志，不保存音频路径/识别文字/密钥；异常只含简短中文原因和
英文错误码。只请求各自官方 HTTPS 地址，禁止重定向，绝不跨服务回退。
"""
import base64
import json
import os
import re
import sys

from qwen_local_engine import LocalEngineError

_CF_BASE = "https://api.cloudflare.com/client/v4/accounts"
_CF_RUN = "/ai/run/@cf/openai/whisper-large-v3-turbo"
_GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_GROQ_MODEL = "whisper-large-v3"
_GROQ_PROMPT = "以下是普通话的句子，请使用中文标点符号。"
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TIMEOUT = (5.0, 60.0)          # (连接, 读取)
_MAX_WAV_BYTES = 25 * 1024 * 1024


def _fail(reason, code):
    """只抛固定提示与英文错误码，不携带任何原始内容。"""
    raise LocalEngineError(reason, code)


def _config_dir():
    appdata = os.environ.get("APPDATA")
    if not appdata:
        _fail("无法定位本机配置目录", "config_dir_unavailable")
    return os.path.join(appdata, "voice_typer")


def _read_wav(path):
    try:
        wav_path = os.fspath(path)
    except TypeError:
        _fail("录音文件不可用", "bad_wav_path")
    if not wav_path or not os.path.isabs(wav_path) or not os.path.isfile(wav_path):
        _fail("录音文件不可用", "bad_wav_path")
    try:
        size = os.path.getsize(wav_path)
        with open(wav_path, "rb") as handle:
            data = handle.read()
    except OSError:
        _fail("录音文件读取失败", "wav_read_error")
    if not data:
        _fail("录音文件为空", "empty_audio")
    if size > _MAX_WAV_BYTES:
        _fail("录音文件过大", "audio_too_large")
    return data


def _dpapi_unprotect(sealed):
    """解密本机 CurrentUser DPAPI 字节（与 save_cf_token.py 的写入格式一致）。"""
    if sys.platform != "win32":
        _fail("凭据系统不可用", "unsupported_platform")
    try:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_byte)),
            ]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        blob_p = ctypes.POINTER(DATA_BLOB)
        void_p = ctypes.c_void_p
        crypt32.CryptUnprotectData.argtypes = [
            blob_p, ctypes.POINTER(wintypes.LPWSTR), blob_p,
            void_p, void_p, wintypes.DWORD, blob_p,
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [void_p]
        kernel32.LocalFree.restype = void_p

        source = (ctypes.c_byte * len(sealed)).from_buffer_copy(sealed)
        blob_in = DATA_BLOB(len(sealed), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
        blob_out = DATA_BLOB()
        if not crypt32.CryptUnprotectData(
                ctypes.byref(blob_in), None, None, None, None, 0x1,
                ctypes.byref(blob_out)):
            _fail("Cloudflare 凭据无法解密", "token_decrypt_failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                kernel32.LocalFree(ctypes.cast(blob_out.pbData, void_p))
    except LocalEngineError:
        raise
    except Exception:
        _fail("Cloudflare 凭据无法解密", "token_decrypt_failed")


def _cf_credentials():
    directory = _config_dir()
    account_path = os.path.join(directory, "cf_account.txt")
    token_path = os.path.join(directory, "cf_token.dpapi")

    try:
        with open(account_path, "rb") as handle:
            raw_id = handle.read()
    except FileNotFoundError:
        _fail("缺少 Cloudflare 账户配置", "missing_account")
    except OSError:
        _fail("读取 Cloudflare 账户配置失败", "account_read_error")
    try:
        account_id = raw_id.decode("utf-8").strip()   # 带 BOM 时正则会拒绝
    except UnicodeDecodeError:
        _fail("Cloudflare 账户 ID 格式无效", "invalid_account")
    if not _ACCOUNT_ID_RE.fullmatch(account_id):
        _fail("Cloudflare 账户 ID 格式无效", "invalid_account")

    try:
        with open(token_path, "rb") as handle:
            sealed = handle.read()
    except FileNotFoundError:
        _fail("缺少 Cloudflare 凭据", "missing_token")
    except OSError:
        _fail("读取 Cloudflare 凭据失败", "token_read_error")
    if not sealed:
        _fail("Cloudflare 凭据无效", "invalid_token")
    plain = _dpapi_unprotect(sealed)
    try:
        token = plain.decode("utf-8").strip()
    except UnicodeDecodeError:
        _fail("Cloudflare 凭据无效", "invalid_token")
    if not token or "\r" in token or "\n" in token:
        _fail("Cloudflare 凭据无效", "invalid_token")
    return account_id, token


def _groq_key():
    key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if key:
        return key
    config_path = os.path.join(_config_dir(), "config.json")
    try:
        with open(config_path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        _fail("缺少 Groq 密钥配置", "missing_api_key")
    except (OSError, ValueError):
        _fail("Groq 配置读取失败", "config_read_error")
    if not isinstance(data, dict):
        _fail("Groq 配置格式错误", "bad_config")
    key = data.get("api_key")
    if not isinstance(key, str) or not key.strip():
        _fail("缺少 Groq 密钥配置", "missing_api_key")
    return key.strip()


def _check_status(status):
    if status == 429:
        _fail("请求过于频繁，请稍后重试", "rate_limited")
    if status in (401, 403):
        _fail("云端授权失败，请检查密钥", "unauthorized")
    if status == 400:
        _fail("云端请求参数无效", "bad_request")
    if status == 404:
        _fail("云端服务不可用", "not_found")
    if status is not None and status >= 500:
        _fail("云端服务暂时不可用", "server_error")
    if status != 200:
        _fail("云端服务返回错误", "api_error")


def _post(url, headers, json_body=None, files=None, form=None):
    """唯一的网络出口：官方 URL、禁止重定向、有限超时、requests 优先。"""
    try:
        import requests
    except ImportError:
        _fail("缺少网络组件", "missing_requests")
    try:
        session = requests.Session()
    except Exception:
        _fail("网络组件初始化失败", "network_error")
    try:
        session.max_redirects = 0
        kwargs = {"headers": headers, "timeout": _TIMEOUT, "allow_redirects": False}
        if json_body is not None:
            kwargs["json"] = json_body
        else:
            kwargs["files"] = files
            if form:
                kwargs["data"] = form
        try:
            response = session.post(url, **kwargs)
        except requests.exceptions.Timeout:
            _fail("云端请求超时", "timeout")
        except requests.exceptions.SSLError:
            _fail("安全连接建立失败", "ssl_error")
        except requests.exceptions.ConnectionError:
            _fail("无法连接云端服务", "network_error")
        except requests.exceptions.RequestException:
            _fail("云端请求失败", "network_error")
        status = getattr(response, "status_code", None)
        if status is not None and 300 <= status < 400:
            _fail("服务返回重定向，已中止", "redirect_blocked")
        _check_status(status)
        try:
            return response.json()
        except Exception:
            _fail("云端返回格式错误", "bad_response")
    finally:
        try:
            session.close()
        except Exception:
            pass


def _cf_text(payload):
    if not isinstance(payload, dict):
        _fail("Cloudflare 返回格式错误", "bad_response")
    if payload.get("success") is not True:
        _fail("Cloudflare 服务返回错误", "api_error")
    result = payload.get("result")
    if not isinstance(result, dict):
        _fail("Cloudflare 返回格式错误", "bad_response")
    text = result.get("text")
    if not isinstance(text, str) or not text.strip():
        _fail("识别结果为空", "empty_result")
    return text


def _groq_text(payload):
    if not isinstance(payload, dict):
        _fail("Groq 返回格式错误", "bad_response")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        _fail("识别结果为空", "empty_result")
    return text


def transcribe(provider, path):
    """把本地 wav 发给指定云端服务，返回纯文字；不重试、不回退到其他服务。"""
    name = str(provider or "").strip().lower()
    if name not in ("cloudflare", "groq"):
        _fail("不支持的云端识别服务", "unsupported_provider")
    wav = _read_wav(path)

    if name == "cloudflare":
        account_id, token = _cf_credentials()
        url = _CF_BASE + "/" + account_id + _CF_RUN
        body = {
            "audio": base64.b64encode(wav).decode("ascii"),
            "task": "transcribe",
            "language": "zh",
        }
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        }
        return _cf_text(_post(url, headers, json_body=body))

    key = _groq_key()
    headers = {"Authorization": "Bearer " + key}
    files = {"file": ("audio.wav", wav, "audio/wav")}
    form = {
        "model": _GROQ_MODEL,
        "prompt": _GROQ_PROMPT,
        "response_format": "json",
        "temperature": "0",
    }
    return _groq_text(_post(_GROQ_URL, headers, files=files, form=form))


def cloud_ready(provider):
    """只判断本地配置是否存在，返回布尔值；不解密、不读取音频、不联网。"""
    try:
        name = str(provider or "").strip().lower()
        directory = _config_dir()
        if name == "cloudflare":
            return (
                os.path.isfile(os.path.join(directory, "cf_account.txt"))
                and os.path.isfile(os.path.join(directory, "cf_token.dpapi"))
            )
        if name == "groq":
            if (os.environ.get("GROQ_API_KEY") or "").strip():
                return True
            config_path = os.path.join(directory, "config.json")
            if not os.path.isfile(config_path):
                return False
            try:
                with open(config_path, "r", encoding="utf-8-sig") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                return False
            return isinstance(data, dict) and bool(
                str(data.get("api_key") or "").strip())
        return False
    except Exception:
        return False
