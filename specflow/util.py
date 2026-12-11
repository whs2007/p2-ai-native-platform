"""通用工具：时间 / hash / token 估算 / 原子读写 / 参数解析（docs/07 §2.3）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from specflow.errors import UsageError

# Windows 下 os.replace / 读打开与并发冲突时的退避参数（仅 nt 生效）
# 8 次指数退避累计约 2.5s，覆盖极端读写竞争；耗尽后如实抛出
_REPLACE_MAX_ATTEMPTS = 8
_REPLACE_BACKOFF_S = 0.01

_TMP_SUFFIX = ".tmp"


# ---------------------------------------------------------------------- #
# 时间
# ---------------------------------------------------------------------- #
def now_iso() -> str:
    """本地时区 ISO8601，精确到秒，带偏移：2026-10-30T20:14:03+08:00。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_stamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text)


# ---------------------------------------------------------------------- #
# hash / id
# ---------------------------------------------------------------------- #
def sha256_12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()[:12]


def new_artifact_id(prefix: str, existing: Iterable[str]) -> str:
    """生成 ART-<PREFIX>-000N，N 在已有同前缀 id 上递增。"""
    prefix = prefix.upper()
    pattern = re.compile(rf"ART-{re.escape(prefix)}-(\d+)$")
    highest = 0
    for value in existing:
        match = pattern.match(str(value))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"ART-{prefix}-{highest + 1:04d}"


def short_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:6].upper()}"


# ---------------------------------------------------------------------- #
# token 估算（只用于预算与指标，不追求与真实 tokenizer 一致）
# ---------------------------------------------------------------------- #
def _is_cjk(char: str) -> bool:
    code = ord(char)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3000 <= code <= 0x303F
        or 0x3400 <= code <= 0x4DBF
        or 0xFF00 <= code <= 0xFFEF
    )


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for char in text if _is_cjk(char))
    other = len(text) - cjk
    return max(1, math.ceil(cjk + other / 4))


def truncate_by_tokens(text: str, budget: int) -> tuple[str, bool]:
    """按估算 token 截断，返回 (文本, 是否截断)。截断时追加标记。"""
    if budget <= 0 or estimate_tokens(text) <= budget:
        return text, False
    marker = "\n…（已截断）"
    marker_cost = estimate_tokens(marker)
    allowance = max(1, budget - marker_cost)
    cost = 0.0
    cut = 0
    for index, char in enumerate(text):
        cost += 1.0 if _is_cjk(char) else 0.25
        if cost > allowance:
            cut = index
            break
        cut = index + 1
    return text[:cut].rstrip() + marker, True


# ---------------------------------------------------------------------- #
# 文件与 JSON
# ---------------------------------------------------------------------- #
def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_text(path: Path, text: str) -> None:
    """先写同目录临时文件再 os.replace，避免半截文件。

    Windows 的 os.replace 在目标文件恰好被其他线程/进程以共享读打开时
    会抛 PermissionError（WinError 5）。POSIX 上 replace 永不失败于此，
    因此重试仅在 Windows 生效：有限次数 + 指数退避，耗尽后如实抛出。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}{_TMP_SUFFIX}")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        for attempt in range(_REPLACE_MAX_ATTEMPTS):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == _REPLACE_MAX_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_BACKOFF_S * (2**attempt))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def read_text_retry(path: Path) -> str:
    """Windows 上读打开可能与并发 os.replace 瞬时冲突，有限重试。

    「原子替换」对**写者**是无感的，对**读者**不是：Windows 在 replace 的瞬间
    会让目标文件短暂不可打开（`PermissionError` / WinError 32）。所以凡是
    「高频并发读写的热文件」都必须走这里，而不是 `path.read_text()`——
    `load_json` 早就这么做了，`engine/backend.py` 重新实现读逻辑时漏掉过一次，
    表现是 4 进程并发下偶发 `PermissionError` 直接把命令打崩。
    """
    for attempt in range(_REPLACE_MAX_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if os.name != "nt" or attempt == _REPLACE_MAX_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BACKOFF_S * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


#: 兼容旧调用点（私有名曾被直接引用）
_read_text_retry = read_text_retry


def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(_read_text_retry(path))
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UsageError(f"JSON 文件损坏：{path}（{exc}）") from exc


def dump_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def append_jsonl(path: Path, record: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)


def rel_posix(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


# ---------------------------------------------------------------------- #
# 测试文件识别（跨语言）
# ---------------------------------------------------------------------- #
#: 各语言栈「测试文件」的命名惯例。C-02/C-03 的判定必须与语言无关：
#: 只认 pytest 的 test_*.py，会让 Go/Node 仓库里合规的 *_test.go 被当成
#: 实现文件拦下——S5 在非 Python 栈上根本走不动（真踩过）。
_TEST_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^test_.*\.py$"),  # pytest
    re.compile(r"^.*_test\.py$"),  # pytest 同时收集的另一种命名
    re.compile(r"^.*_test\.go$"),  # go test
    re.compile(r"^.*\.(?:test|spec)\.(?:js|jsx|ts|tsx|mjs|cjs)$"),  # jest / vitest / mocha
)


def is_test_file(path: str | Path) -> bool:
    """按文件名判断是否为测试文件（不依赖仓库栈探测，纯命名惯例）。"""
    name = str(path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    return any(pattern.match(name) for pattern in _TEST_FILE_PATTERNS)


# ---------------------------------------------------------------------- #
# 网络入口守卫
# ---------------------------------------------------------------------- #
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


def ensure_http_url(url: str, *, source: str = "URL") -> str:
    """校验出网地址只能是 http/https。

    `urllib.request.urlopen` 默认接受 `file:` / `ftp:` / 自定义 handler，
    一旦 base_url 来自配置文件或平台返回值，就可能被 `file:///etc/passwd`
    之类的地址读本地文件（bandit B310）。这里在调用前统一挡掉。
    """
    text = str(url or "").strip()
    if not text:
        raise UsageError(f"{source} 为空，无法发起请求。")
    scheme = text.split("://", 1)[0].strip().lower() if "://" in text else ""
    if scheme not in _ALLOWED_URL_SCHEMES:
        raise UsageError(
            f"{source} 的协议不受支持：{text[:80]!r}（只允许 {'/'.join(sorted(_ALLOWED_URL_SCHEMES))}）。",
            hint="检查 PLATFORM_BASE_URL / LLM_BASE_URL 等配置，不要指向 file:// 或本地路径。",
        )
    return text


# ---------------------------------------------------------------------- #
# 参数解析
# ---------------------------------------------------------------------- #
def parse_kv_flags(argv: list[str]) -> tuple[list[str], dict[str, Any]]:
    """`--task T1 --skip-rpc --fixture=pipeline-fail` →

    (["T1"], {"task": "T1", "skip_rpc": True, "fixture": "pipeline-fail"})。
    支持 `--key=value` / `--key value` / 无值布尔；纯数字值转 int。
    """
    positionals: list[str] = []
    flags: dict[str, Any] = {}
    index = 0
    while index < len(argv):
        token = argv[index]
        if token.startswith("--") and len(token) > 2:
            body = token[2:]
            if "=" in body:
                key, value = body.split("=", 1)
            else:
                key = body
                value = None
                if index + 1 < len(argv) and not argv[index + 1].startswith("-"):
                    value = argv[index + 1]
                    index += 1
            key = key.replace("-", "_")
            if value is None:
                flags[key] = True
            elif value.isdigit():
                flags[key] = int(value)
            else:
                flags[key] = value
        else:
            positionals.append(token)
        index += 1
    return positionals, flags
