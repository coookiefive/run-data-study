"""步道乐跑 协议客户端（预制结果提交用）。

只依赖标准库 + cryptography(AES)。协议常量全部来自小程序包反编译：
  盐      SALT   = rDJiNB9j7vD2
  AES key KEY    = Wet2C8d34f62ndi3
  AES iv  IV     = K6iv85jBD8jgf32D
  sign = MD5(按 key 升序拼接 "k+v" 后 + 盐)   —— 小写 hex
  包体 = {ostype:5, data: AES-CBC-PKCS7(JSON(params+sign)) base64}

用法（不要直接跑本文件，见 submit.py）：
    from lp_client import LpClient, UserSession
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError as exc:  # pragma: no cover
    raise SystemExit("需要 cryptography：pip install cryptography") from exc

# ---- 内网/VPN 环境兼容：强制走 WLAN 网卡并覆写 DNS（VPN fake-ip 会把 api3 解析成 198.18.x）----
import socket as _socket

_LP_ORIG_GETADDRINFO = _socket.getaddrinfo
_LP_ORIG_CONN = _socket.create_connection


def _lp_host_override(host: str) -> str:
    raw = os.environ.get("LP_RESOLVE", "")
    for item in raw.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            if host == k.strip() or (k.strip().startswith("*.") and host.endswith(k.strip()[1:])):
                return v.strip()
    if host.endswith(".aliyuncs.com") and os.environ.get("LP_OSS_IP"):
        return os.environ["LP_OSS_IP"]
    return host


def _lp_getaddrinfo(host, port, *args, **kwargs):
    try:
        return _LP_ORIG_GETADDRINFO(_lp_host_override(str(host)), port, *args, **kwargs)
    except Exception:
        return _LP_ORIG_GETADDRINFO(host, port, *args, **kwargs)


def _lp_create_connection(address, timeout=_socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **kwargs):
    bind = os.environ.get("LP_BIND_IP")
    if bind and source_address is None:
        source_address = (bind, 0)
    return _LP_ORIG_CONN(address, timeout, source_address, **kwargs)


if os.environ.get("LP_RESOLVE") or os.environ.get("LP_BIND_IP"):
    _socket.getaddrinfo = _lp_getaddrinfo
    _socket.create_connection = _lp_create_connection

API_HOST = "https://api3.lptiyu.com"
OSS_HOST_TMPL = "https://{bucket}.oss-cn-hangzhou.aliyuncs.com"
SALT = "rDJiNB9j7vD2"
AES_KEY = "Wet2C8d34f62ndi3"
AES_IV = "K6iv85jBD8jgf32D"
OSS_ENDPOINT_SUFFIX = ".oss-cn-hangzhou.aliyuncs.com"
UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Mobile Safari/537.36 MicroMessenger/8.0.47.2560(0x28002F35) "
    "WeChat/arm64 Weixin NetType/WIFI Language/zh_CN ABI/arm64"
)


def oss_host(bucket: str) -> str:
    """同上：运行时才读环境变量。"""
    return os.environ.get("LP_OSS", OSS_HOST_TMPL).format(bucket=bucket)


def api_host() -> str:
    """运行时可被 LP_API 改写（本地 mock / 测试用）。"""
    return os.environ.get("LP_API", API_HOST).rstrip("/")


# --------------------------------------------------------------------------- #
# 基础工具：AES / 签名 / JS 值序列化
# --------------------------------------------------------------------------- #
def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    n = block - len(data) % block
    return data + bytes([n]) * n


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data:
        return data
    n = data[-1]
    if 1 <= n <= 16 and data[-n:] == bytes([n]) * n:
        return data[:-n]
    return data


def aes_encrypt(text: str) -> str:
    """等价 CryptoJS.AES.encrypt(text, Utf8.parse(KEY), {iv: Utf8.parse(IV)}).toString()"""
    raw = text.encode("utf-8")
    cipher = Cipher(algorithms.AES(AES_KEY.encode()), modes.CBC(AES_IV.encode()))
    enc = cipher.encryptor()
    out = enc.update(_pkcs7_pad(raw)) + enc.finalize()
    return base64.b64encode(out).decode()


def aes_decrypt(b64: str) -> str:
    raw = base64.b64decode(b64)
    cipher = Cipher(algorithms.AES(AES_KEY.encode()), modes.CBC(AES_IV.encode()))
    dec = cipher.decryptor()
    out = dec.update(raw) + dec.finalize()
    return _pkcs7_unpad(out).decode("utf-8", "replace")


def js_number(v: float) -> str:
    """按 JS Number#toString 的常见形态输出，保证两端签名一致。"""
    if float(v).is_integer():
        return str(int(v))
    s = ("%.6f" % v).rstrip("0").rstrip(".")
    return s


def js_value(v: Any) -> str:
    """模拟 JS 里 String(value) 的拼接语义（签名用）。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int,)):
        return str(v)
    if isinstance(v, float):
        return js_number(v)
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return ",".join(js_value(x) for x in v)
    if isinstance(v, dict):
        return "[object Object]"
    return str(v)


def sign_md5(params: dict, salt: str = SALT) -> str:
    buf = "".join(f"{k}{js_value(params[k])}" for k in sorted(params.keys()))
    return hashlib.md5((buf + salt).encode("utf-8")).hexdigest()


def nonce6() -> str:
    return str(random.randint(100000, 999999))


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #
@dataclass
class UserSession:
    token: str = ""
    uid: str = ""
    student_num: str = ""
    card_id: str = ""
    school_id: Any = ""
    term_id: Any = ""
    course_id: Any = ""
    class_id: Any = ""
    mobile_model: str = "Pixel 7"
    mobile_device_id: Any = 1
    mobile_os_version: Any = 1
    ostype: int = 5
    version: int = 1
    run_zone_id: Any = ""
    run_zone_name: str = ""
    extra: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: str) -> "UserSession":
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        known = cls.__dataclass_fields__.keys()
        kw = {k: v for k, v in raw.items() if k in known}
        sess = cls(**kw)
        sess.extra = {k: v for k, v in raw.items() if k not in known}
        if not sess.token:
            raise SystemExit(f"{path} 缺少 token")
        return sess

    def common_params(self) -> dict:
        p = {
            "school_id": self.school_id,
            "term_id": self.term_id,
            "course_id": self.course_id,
            "class_id": self.class_id,
            "student_num": self.student_num,
            "card_id": self.card_id,
            "uid": self.uid,
            "token": self.token,
            "timestamp": round(time.time(), 3),
            "version": self.version,
            "nonce": nonce6(),
            "ostype": self.ostype,
        }
        return {k: v for k, v in p.items() if v != "" and v is not None}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class LpClient:
    def __init__(self, session: UserSession, timeout: float = 25.0, verbose: bool = True):
        self.s = session
        self.timeout = timeout
        self.verbose = verbose
        self.last_raw: str = ""

    # ---------------- 内部 ----------------
    def _log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    def _post_form(self, url: str, form: dict) -> tuple[int, str]:
        body = urllib.parse.urlencode(form).encode()
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": UA,
                "Accept": "*/*",
                "Referer": "https://servicewechat.com/wx0e2b54f9c09c0b31/1/page-frame.html",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")

    # ---------------- 业务 ----------------
    def call(self, path: str, payload: dict | None = None) -> tuple[bool, Any]:
        """返回 (ok, data|info)。ok=False 时 data 是服务端 info 话术。"""
        params = dict(self.s.common_params())
        params.update(payload or {})
        params["sign"] = sign_md5(params)
        ct = aes_encrypt(json.dumps(params, ensure_ascii=False, separators=(",", ":")))
        status, raw = self._post_form(api_host() + path, {"ostype": 5, "data": ct})
        self.last_raw = raw
        if status != 200:
            return False, f"HTTP {status}: {raw[:300]}"
        text = raw.strip()
        try:
            outer = json.loads(text)
        except json.JSONDecodeError:
            try:
                outer = json.loads(aes_decrypt(text))
            except Exception:  # noqa: BLE001
                return False, f"无法解析应答: {text[:300]}"
        if isinstance(outer, dict) and outer.get("status") == 1:
            data = outer.get("data")
            if isinstance(data, str) and data:
                try:
                    return True, json.loads(aes_decrypt(data))
                except Exception:  # noqa: BLE001
                    return True, data
            return True, data
        if isinstance(outer, dict):
            return False, outer.get("info") or outer
        return True, outer

    # ---------------- 具体接口 ----------------
    def user_info(self):
        return self.call("/v3/api.php/WpLogin/UserInfo", {})

    def server_time(self):
        return self.call("/v3/api.php/Run/getTimestampV278", {})

    def before_run(self):
        return self.call("/v3/api.php/Run2/beforeRunV260", {})

    def set_run_zone(self, run_zone_id):
        return self.call("/v3/api.php/Run/setRunZone", {"run_zone_id": run_zone_id})

    def oss_sts(self):
        return self.call("/v3/api.php/WpIndex/getOssSts", {})

    def stop_run(self, record: dict):
        return self.call("/v3/api.php/Run/stopRunV278", record)

    def stop_free_run(self, record: dict):
        return self.call("/v3/api.php/Run/stopFreeRunV220", record)

    def gyroscope(self, record_id, gyroscope_file: str):
        return self.call(
            "/v3/api.php/Run2/gyroscope",
            {"record_id": record_id, "gyroscope_file": gyroscope_file},
        )


# --------------------------------------------------------------------------- #
# OSS 直传（Aliyun PostObject）
# --------------------------------------------------------------------------- #
class OssUploader:
    def __init__(self, sts: dict):
        self.bucket = sts.get("bucket") or ""
        self.key_id = sts.get("AccessKeyId") or ""
        self.key_secret = sts.get("AccessKeySecret") or ""
        self.token = sts.get("SecurityToken") or ""
        if not (self.bucket and self.key_id and self.key_secret and self.token):
            raise SystemExit(f"getOssSts 返回不完整: {list(sts)}")

    def _policy(self) -> tuple[str, str]:
        exp = datetime.now(timezone.utc) + timedelta(hours=1)
        policy = {
            "expiration": exp.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "conditions": [["content-length-range", 0, 1073741824]],
        }
        b64 = base64.b64encode(json.dumps(policy, separators=(",", ":")).encode()).decode()
        sig = base64.b64encode(
            hmac.new(self.key_secret.encode(), b64.encode(), hashlib.sha1).digest()
        ).decode()
        return b64, sig

    def put(self, data: bytes, prefix: str = "Public/Upload/file/run_record", ext: str = "txt") -> str:
        """上传并返回 OSS key（形如 Public/Upload/file/run_record/123/2026-12-05/xxx.txt）。"""
        policy, signature = self._policy()
        stamp = int(time.time() * 1000)
        key = (
            f"{prefix}/{str(stamp)[-3:]}/"
            f"{datetime.now().strftime('%Y-%m-%d')}/{stamp}-{random.randint(0, 149)}.{ext}"
        )
        boundary = "----lp" + uuid.uuid4().hex
        fields = {
            "key": key,
            "policy": policy,
            "OSSAccessKeyId": self.key_id,
            "signature": signature,
            "x-oss-security-token": self.token,
        }
        body = bytearray()
        for k, v in fields.items():
            body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
        body += (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"file\"; filename=\"{os.path.basename(key)}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        body += data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()

        url = oss_host(self.bucket)
        req = urllib.request.Request(
            url,
            data=bytes(body),
            method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": UA,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                code = resp.status
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            code = exc.code
            text = exc.read().decode("utf-8", "replace")
        if code >= 400:
            raise RuntimeError(f"OSS 上传失败 {code}: {text[:300]}")
        return key


__all__ = [
    "LpClient",
    "UserSession",
    "OssUploader",
    "aes_encrypt",
    "aes_decrypt",
    "sign_md5",
    "js_value",
    "js_number",
    "API_HOST",
    "api_host",
    "SALT",
    "AES_KEY",
    "AES_IV",
]



