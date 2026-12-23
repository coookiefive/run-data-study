"""会话抽取：把散落在各处的 token/账号字段归一成 session.json。

四条来源，共用同一套解析与打分：
  1. blob   —— 一段密文（请求体里的 data=），用协议常量解出来
  2. har    —— 浏览器/代理导出的 HAR，扫所有请求体
  3. local  —— 本地目录/文件（adb pull 下来的 storage、SP、MMKV、DB）
  4. hook   —— Frida 脚本打到 stdout 的 JSON 行

字段优先级：显式 JSON 结构 > 正则旁证；多来源合并时字段多的胜出。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from lp_client import aes_decrypt  # noqa: E402

FIELDS = (
    "token",
    "uid",
    "student_num",
    "card_id",
    "school_id",
    "term_id",
    "course_id",
    "class_id",
)
ALIASES = {
    "token": ("token", "access_token", "accessToken", "user_token", "logintoken"),
    "uid": ("uid", "user_id", "userId", "userid"),
    "student_num": ("student_num", "studentNum", "stu_no", "sno", "xuehao"),
    "card_id": ("card_id", "cardId", "card_no"),
    "school_id": ("school_id", "schoolId", "schoolid"),
    "term_id": ("term_id", "termId", "termid"),
    "course_id": ("course_id", "courseId", "courseid"),
    "class_id": ("class_id", "classId", "classid"),
}

TOKEN_RE = re.compile(
    r'(?:token|access_token|accessToken)["\']?\s*[:=>]\s*["\']?([A-Za-z0-9_\-\.=]{12,})'
)
PAIR_RE = re.compile(r'["\']?([A-Za-z_][A-Za-z0-9_]*)["\']?\s*[:=]\s*["\']?([^"&,\s\'}{]{1,64})')
B64_RE = re.compile(r"^[A-Za-z0-9+/]{40,}={0,2}$")


# --------------------------------------------------------------------------- #
def _norm_key(k: str) -> str:
    return k.strip().lower().replace("-", "_")


def pick(obj: dict) -> dict:
    """从一个 dict 里按别名挑出标准字段。"""
    low = {_norm_key(k): v for k, v in obj.items()}
    out = {}
    for std, names in ALIASES.items():
        for n in names:
            v = low.get(_norm_key(n))
            if v not in (None, "", 0, "0", "null"):
                out[std] = v
                break
    return out


def walk(obj: Any, depth: int = 0) -> list[dict]:
    """递归遍历 JSON，收集所有像"会话"的字典。"""
    found: list[dict] = []
    if depth > 8:
        return found
    if isinstance(obj, dict):
        cand = pick(obj)
        if cand.get("token"):
            found.append(cand)
        for v in obj.values():
            found.extend(walk(v, depth + 1))
    elif isinstance(obj, list):
        for v in obj[:200]:
            found.extend(walk(v, depth + 1))
    elif isinstance(obj, str):
        s = obj.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                found.extend(walk(json.loads(s), depth + 1))
            except json.JSONDecodeError:
                pass
        elif B64_RE.match(s) and len(s) > 60:  # 可能是加密体
            try:
                found.extend(walk(json.loads(aes_decrypt(s)), depth + 1))
            except Exception:  # noqa: BLE001
                pass
    return found


def scan_text(text: str) -> list[dict]:
    """纯文本兜底：正则找 token，再在附近找配套字段。"""
    out = []
    for m in TOKEN_RE.finditer(text):
        tok = m.group(1)
        if len(tok) < 12:
            continue
        window = text[max(0, m.start() - 800) : m.end() + 800]
        rec = {"token": tok}
        for k, v in PAIR_RE.findall(window):
            nk = _norm_key(k)
            for std, names in ALIASES.items():
                if nk in [_norm_key(x) for x in names] and std != "token" and v not in ("", "null"):
                    rec.setdefault(std, v)
        out.append(rec)
    return out


def decrypt_blob(blob: str) -> str:
    blob = blob.strip()
    if "data=" in blob:
        blob = blob.split("data=", 1)[1]
    elif "=" in blob and not B64_RE.match(blob):
        blob = blob.split("=", 1)[1]
    blob = urllib.parse.unquote(blob).strip().replace(" ", "+")
    return aes_decrypt(blob)


def form_fields(body: str) -> dict:
    """application/x-www-form-urlencoded 的宽松解析（保留原始值，不解码）。"""
    out: dict[str, str] = {}
    for part in body.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            out.setdefault(k.strip(), v)
    return out


# --------------------------------------------------------------------------- #
def merge(cands: Iterable[dict]) -> dict:
    """合并候选：字段多的优先，缺的补齐。"""
    best: dict = {}
    for c in sorted(cands, key=lambda x: -len([k for k in x if x.get(k)])):
        for k, v in c.items():
            if k in FIELDS and v not in (None, "") and not best.get(k):
                best[k] = v
    return best


def score(rec: dict) -> int:
    return sum(1 for k in FIELDS if rec.get(k))


def valid(rec: dict) -> bool:
    return bool(rec.get("token")) and len(str(rec["token"])) >= 12


# --------------------------------------------------------------------------- #
def from_blob(text: str) -> list[dict]:
    cands = []
    try:
        plain = decrypt_blob(text)
    except Exception:  # noqa: BLE001
        plain = ""
    if plain:
        cands.extend(walk(_loads(plain)))
        cands.extend(scan_text(plain))
    cands.extend(walk(_loads(text)))
    cands.extend(scan_text(text))
    return cands


def from_har(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
    cands = []
    for entry in (data.get("log") or {}).get("entries") or []:
        req = entry.get("request") or {}
        body = ((req.get("postData") or {}).get("text") or "")
        url = req.get("url") or ""
        for chunk in (body, url):
            if not chunk:
                continue
            query = chunk.split("?", 1)[-1]
            form = form_fields(query)
            for key in ("data", "body", "payload"):
                if form.get(key):
                    cands.extend(from_blob(form[key]))
            cands.extend(scan_text(chunk))
        resp = (((entry.get("response") or {}).get("content") or {}).get("text") or "")
        if resp:
            cands.extend(walk(_loads(resp)))
            cands.extend(scan_text(resp))
    return cands


def from_paths(paths: Iterable[str], limit: int = 400) -> list[dict]:
    cands: list[dict] = []
    files: list[Path] = []
    for p in paths:
        pp = Path(p)
        if pp.is_dir():
            for root, _dirs, names in os.walk(pp):
                for n in names:
                    fp = Path(root) / n
                    try:
                        if fp.stat().st_size <= 4 * 1024 * 1024:
                            files.append(fp)
                    except OSError:
                        pass
                    if len(files) >= limit:
                        break
                if len(files) >= limit:
                    break
        elif pp.is_file():
            files.append(pp)
    for fp in files[:limit]:
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        text = raw.decode("utf-8", "replace")
        if not text.strip():
            text = raw.decode("latin-1", "replace")
        cands.extend(walk(_loads(text)))
        cands.extend(scan_text(text))
        cands.extend(_walk_binary(raw))
    return cands


def _walk_binary(raw: bytes) -> list[dict]:
    """MMKV/DB 里的字符串：粗粒度扫可打印串，再走正则。"""
    if b"token" not in raw and b"student" not in raw:
        return []
    chunks = re.findall(rb"[\x20-\x7e]{8,}", raw)
    text = "\n".join(c.decode("latin-1", "replace") for c in chunks[:5000])
    return scan_text(text)


def _loads(text: str) -> Any:
    text = text.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


# --------------------------------------------------------------------------- #
def write_session(rec: dict, path: str, extra: dict | None = None) -> dict:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    cur = {}
    if p.exists():
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cur = {}
    merged = dict(cur)
    for k, v in (extra or {}).items():
        merged[k] = v
    for k, v in rec.items():
        if k in FIELDS and v not in (None, ""):
            merged[k] = v
    merged.setdefault("mobile_model", "Pixel 7")
    merged.setdefault("mobile_device_id", 1)
    for k in ("run_zone_id", "run_zone_name"):
        merged.setdefault(k, 1 if k == "run_zone_id" else "")
    merged["_extracted_at"] = int(time.time())
    p.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


__all__ = [
    "FIELDS",
    "pick",
    "walk",
    "scan_text",
    "decrypt_blob",
    "form_fields",
    "merge",
    "score",
    "valid",
    "from_blob",
    "from_har",
    "from_paths",
    "write_session",
]
