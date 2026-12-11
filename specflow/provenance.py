"""代码级溯源（provenance）：把「这段产物由哪次模型调用生成」做成机器可验证的关联。

设计动机（对应外部差距 E1）：
- GitLab 2026 调研：43% 组织分不清 AI 与人写的代码，仅 28% 工具链打通；
- EU AI Act 第 50 条（2026-08-02 生效）：机器可读溯源成为采购门槛。

本项目已有两块地基，本模块补的是它们之间的「关联层」，不重造：
- `.spec/traces/llm-*.jsonl` / stage events：记了 model / mode / usage / 时间戳；
- 产物 front-matter 的 `hash`：sha256_12（对正文），读取前后可比。

关联方法（一条记录回答四个问题）：
- 「哪段产物」→ artifact + artifact_version + artifact_hash；
- 「哪次调用」→ calls[]：model / mode / prompt_fingerprint / usage / ts / request_id；
- 「记录本身可信吗」→ signature = HMAC-SHA256(canonical_json(record without signature), key)；
- 「历史被删改过吗」→ prev 字段把同一产物的每次绑定串成 hash 链（`.events.jsonl`）。

企业级升级（v2，2026-12-10 深度审计后）：
- **密钥 ID + 轮换**：每条记录带 `key_id`；旧密钥可归档到 `.spec/platform/provenance-keys/<kid>.key`
  继续验签。轮换后老记录仍可验证，且「密钥缺失」与「签名被改」是两种不同结论。
- **版本绑定**：记录 `artifact_version` 与 `stage`，回答「v3 由哪次调用生成」而不是只回答「当前文件」。
- **只追加历史**：每次绑定追加一行到 `<artifact>.events.jsonl`（含 prev 链），当前记录只是最新视图。
- **批量审计**：`audit()` 一次核对全部产物，供 CI / 合规检查调用。
- **验签不生成密钥**：verify 用 `create=False`，密钥缺失就报密钥缺失——旧实现会静默生成新钥，
  把「本机没有密钥」误报成「记录被篡改」。

诚实边界（必须随模块一起讲，否则变成虚假安全感）：
- **检测篡改，不阻止篡改**：有写权限的人可以连同签名密钥一起重建；与审计链同口径（README §8）。
- **签名密钥是本地演示级**：默认 `.spec/platform/provenance.key`（0600）；生产需 KMS/HSM 或外部锚点。
- **关联是「产物级」不是「代码行级」**：能说「design.md 第 3 版由 qwen-plus 第 2 轮生成」，
  不能说「第 42 行由 AI 写」——逐行归属需要编辑器侧水印，超出本项目范围（对应 E10，明确不做）。
- **hash 链防的是「删改历史」，不防「有钥者重写全部历史」**：与所有本地哈希链一样，根基是密钥保管。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from specflow.config import Settings
from specflow.errors import UsageError
from specflow.util import atomic_write_text, dump_json, now_iso, read_text

PROVENANCE_DIR = "provenance"
KEY_SUBDIR = "provenance-keys"
PRIMARY_KEY = "provenance.key"
SCHEMA_VERSION = 2
KEY_ENV = "SPECFLOW_PROVENANCE_KEY"


# --------------------------------------------------------------------------- #
# 路径与序列化
# --------------------------------------------------------------------------- #
def provenance_dir(settings: Settings) -> Path:
    return settings.spec_dir / PROVENANCE_DIR


def path_of(settings: Settings, name: str) -> Path:
    """产物名 → 溯源记录路径；拒绝越出 .spec/provenance 的名字。"""
    base = provenance_dir(settings).resolve()
    candidate = (provenance_dir(settings) / name).resolve()
    try:
        candidate.relative_to(base)
    except ValueError as exc:
        raise UsageError(f"非法溯源对象名：{name}") from exc
    return provenance_dir(settings) / name


def history_path(settings: Settings, artifact: str) -> Path:
    return path_of(settings, f"{artifact}.events.jsonl")


def purge_marker_path(settings: Settings, artifact: str) -> Path:
    """保留期删除标记：`<artifact>.purged.json`。

    为什么单开一个文件、而不是给 `ProvenanceRecord` 加字段：记录是**被签名的**，
    加字段会让所有历史记录的规范序改变、验签全部失败。删除是后发生的事件，
    独立存就能既不改历史签名、又能在验签时改口。
    """
    return path_of(settings, f"{artifact}.purged.json")


def mark_purged(
    settings: Settings,
    artifact: str,
    *,
    reason: str = "",
    actor: str = "",
    at: str | None = None,
) -> Path:
    """写删除标记（供 `retention purge` 调用）。幂等：重复写只更新标记内容。"""
    path = purge_marker_path(settings, artifact)
    payload = {
        "artifact": artifact,
        "purged_at": at or now_iso(),
        "actor": actor,
        "reason": reason,
    }
    dump_json(path, payload)
    return path


def purge_marker(settings: Settings, artifact: str) -> dict[str, Any] | None:
    path = purge_marker_path(settings, artifact)
    if not path.is_file():
        return None
    try:
        raw = json.loads(read_text(path))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def canonical_json(payload: Mapping[str, Any]) -> str:
    """稳定序列化：签名必须用规范序，字段顺序变化不能让验签失败。"""
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def prompt_fingerprint(messages: Sequence[Mapping[str, str]]) -> str:
    """提示词指纹：对 system+user 内容做 sha256 前 12 位，不落原文（原文可能含敏感上下文）。"""
    content = [{"role": str(m.get("role", "")), "content": str(m.get("content", ""))} for m in messages]
    return hashlib.sha256(canonical_json({"messages": content}).encode("utf-8")).hexdigest()[:12]


def key_id_of(key: bytes) -> str:
    """密钥指纹（kid）：只暴露哈希前缀，不泄露密钥本身；用于选钥与轮换。"""
    return hashlib.sha256(key).hexdigest()[:12]


# --------------------------------------------------------------------------- #
# 密钥：环境变量 > 本地主钥 > 归档钥（按 kid）
# --------------------------------------------------------------------------- #
def _env_key() -> bytes | None:
    raw = os.environ.get(KEY_ENV, "").strip()
    return raw.encode("utf-8") if raw else None


def _primary_key_path(settings: Settings) -> Path:
    return settings.spec_dir / "platform" / PRIMARY_KEY


def _keyring_dir(settings: Settings) -> Path:
    return settings.spec_dir / "platform" / KEY_SUBDIR


def _chmod_private(path: Path) -> None:
    """密钥文件尽量设 0600；Windows 上 chmod 语义有限，失败不阻断（诚实记录为已知边界）。"""
    try:
        os.chmod(path, 0o600)
    except OSError:  # pragma: no cover - 平台差异
        pass


def _create_primary_key(settings: Settings) -> bytes:
    path = _primary_key_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(32).encode("ascii")
    atomic_write_text(path, key.decode("ascii") + "\n")
    _chmod_private(path)
    return key


def resolve_keys(settings: Settings, key_id: str = "", *, create: bool = False) -> list[bytes]:
    """返回候选密钥（按 kid 过滤）。

    create=True 只在**绑定**路径使用；验签必须 create=False——否则密钥缺失会被
    静默补一把新钥，把「本机无密钥」误判成「签名不匹配」。
    """
    keys: list[bytes] = []
    env = _env_key()
    if env:
        keys.append(env)
    primary = _primary_key_path(settings)
    if primary.is_file():
        raw = primary.read_bytes().strip()
        if raw:
            keys.append(raw)
    elif create and not env:
        keys.append(_create_primary_key(settings))
    keyring = _keyring_dir(settings)
    if keyring.is_dir():
        for path in sorted(keyring.glob("*.key")):
            raw = path.read_bytes().strip()
            if raw:
                keys.append(raw)
    if key_id:
        keys = [key for key in keys if key_id_of(key) == key_id]
    # 去重（env 与本地钥相同的场景）
    seen: set[str] = set()
    unique: list[bytes] = []
    for key in keys:
        fingerprint = hashlib.sha256(key).hexdigest()
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        unique.append(key)
    return unique


def rotate_key(settings: Settings) -> tuple[str, str]:
    """轮换本地主密钥：旧钥归档为 `provenance-keys/<old_kid>.key`，生成新主钥。

    返回 (old_kid, new_kid)。归档钥留在本机，历史记录继续可验签；
    跨机验签需把归档钥一并分发到对方 `.spec/platform/provenance-keys/`。
    """
    env = _env_key()
    if env:
        raise UsageError(
            f"检测到环境变量 {KEY_ENV}：密钥由外部注入，轮换请由密钥管理系统执行；"
            f"若要归档旧钥以便验签历史记录，请把旧钥写入 .spec/platform/{KEY_SUBDIR}/<kid>.key"
        )
    primary = _primary_key_path(settings)
    old = primary.read_bytes().strip() if primary.is_file() else _create_primary_key(settings)
    old_kid = key_id_of(old)
    keyring = _keyring_dir(settings)
    keyring.mkdir(parents=True, exist_ok=True)
    archived = keyring / f"{old_kid}.key"
    if not archived.is_file():
        atomic_write_text(archived, old.decode("utf-8", "replace") + "\n")
        _chmod_private(archived)
    new = secrets.token_hex(32).encode("ascii")
    atomic_write_text(primary, new.decode("ascii") + "\n")
    _chmod_private(primary)
    return old_kid, key_id_of(new)


# --------------------------------------------------------------------------- #
# 记录
# --------------------------------------------------------------------------- #
def _sign(record: Mapping[str, Any], key: bytes) -> str:
    return hmac.new(key, canonical_json(record).encode("utf-8"), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class ProvenanceCall:
    """一次模型调用的溯源摘要（不含原始 prompt 正文）。"""

    model: str
    mode: str  # live | mock
    prompt_fingerprint: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str = ""
    elapsed_ms: int = 0
    round: int | None = None
    scenario: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "mode": self.mode,
            "prompt_fingerprint": self.prompt_fingerprint,
            "usage": dict(self.usage),
            "request_id": self.request_id,
            "elapsed_ms": int(self.elapsed_ms),
            "round": self.round,
            "scenario": self.scenario,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ProvenanceCall:
        return cls(
            model=str(raw.get("model") or ""),
            mode=str(raw.get("mode") or ""),
            prompt_fingerprint=str(raw.get("prompt_fingerprint") or ""),
            usage={str(k): int(v) for k, v in dict(raw.get("usage") or {}).items()},
            request_id=str(raw.get("request_id") or ""),
            elapsed_ms=int(raw.get("elapsed_ms") or 0),
            round=raw.get("round"),
            scenario=str(raw.get("scenario") or ""),
        )


@dataclass(frozen=True)
class ProvenanceRecord:
    """一条产物溯源记录。signature 覆盖除自身外的全部字段。"""

    artifact: str
    artifact_hash: str
    artifact_version: int = 0
    stage: str = ""
    calls: tuple[ProvenanceCall, ...] = ()
    created_at: str = ""
    caller: str = ""
    key_id: str = ""
    prev: str = ""
    signature: str = ""

    def to_dict(self, *, with_signature: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "artifact": self.artifact,
            "artifact_version": int(self.artifact_version),
            "artifact_hash": self.artifact_hash,
            "stage": self.stage,
            "calls": [c.to_dict() for c in self.calls],
            "created_at": self.created_at,
            "caller": self.caller,
            "key_id": self.key_id,
            "prev": self.prev,
        }
        if with_signature:
            payload["signature"] = self.signature
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ProvenanceRecord:
        return cls(
            artifact=str(raw.get("artifact") or ""),
            artifact_hash=str(raw.get("artifact_hash") or ""),
            artifact_version=int(raw.get("artifact_version") or 0),
            stage=str(raw.get("stage") or ""),
            calls=tuple(ProvenanceCall.from_dict(c) for c in (raw.get("calls") or [])),
            created_at=str(raw.get("created_at") or ""),
            caller=str(raw.get("caller") or ""),
            key_id=str(raw.get("key_id") or ""),
            prev=str(raw.get("prev") or ""),
            signature=str(raw.get("signature") or ""),
        )


def record_hash(record: ProvenanceRecord) -> str:
    """整条记录（含签名）的哈希，用作下一条记录的 prev 与历史链校验。"""
    return hashlib.sha256(canonical_json(record.to_dict()).encode("utf-8")).hexdigest()


def bind(
    settings: Settings,
    *,
    artifact: str,
    artifact_hash: str,
    artifact_version: int = 0,
    stage: str = "",
    calls: Sequence[ProvenanceCall] = (),
    caller: str = "",
) -> ProvenanceRecord:
    """把产物哈希与模型调用摘要绑定，签名后落盘，并追加到历史链。

    重复绑定同一产物 → 当前记录覆盖（最新视图），历史追加一行（不丢证据）。
    """
    previous = load(settings, artifact)
    keys = resolve_keys(settings, create=True)
    if not keys:
        raise UsageError("无法解析溯源签名密钥（环境变量与本地主钥均为空）")
    key = keys[0]
    unsigned = ProvenanceRecord(
        artifact=artifact,
        artifact_hash=artifact_hash,
        artifact_version=int(artifact_version),
        stage=stage,
        calls=tuple(calls),
        created_at=now_iso(),
        caller=caller,
        key_id=key_id_of(key),
        prev=record_hash(previous) if previous is not None else "",
    )
    signature = _sign(unsigned.to_dict(with_signature=False), key)
    record = ProvenanceRecord(**{**unsigned.__dict__, "signature": signature})
    path = path_of(settings, f"{artifact}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(record.to_dict(), ensure_ascii=False, indent=2) + "\n")
    # 只追加历史：一次 open/write 一行，避免读改写整份历史
    with history_path(settings, artifact).open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(canonical_json(record.to_dict()) + "\n")
    return record


def load_status(settings: Settings, artifact: str) -> tuple[str, ProvenanceRecord | None]:
    """读取当前记录，区分 missing / corrupt / ok——损坏不能被当成「没有记录」。"""
    path = path_of(settings, f"{artifact}.json")
    if not path.is_file():
        return "missing", None
    try:
        raw = json.loads(read_text(path))
        if not isinstance(raw, dict):
            return "corrupt", None
        return "ok", ProvenanceRecord.from_dict(raw)
    except (ValueError, TypeError, KeyError):
        return "corrupt", None


def load(settings: Settings, artifact: str) -> ProvenanceRecord | None:
    status, record = load_status(settings, artifact)
    return record if status == "ok" else None


def load_history(settings: Settings, artifact: str) -> list[ProvenanceRecord]:
    path = history_path(settings, artifact)
    if not path.is_file():
        return []
    records: list[ProvenanceRecord] = []
    for line in read_text(path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            records.append(
                ProvenanceRecord(artifact=artifact, artifact_hash="", created_at="")
            )  # 占位：损坏链
            continue
        records.append(ProvenanceRecord.from_dict(raw))
    return records


# --------------------------------------------------------------------------- #
# 验签
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class VerificationResult:
    """结构化验签结果：把「篡改」「密钥缺失」「未做某项检查」分开表达。"""

    artifact: str
    ok: bool
    signature_ok: bool
    hash_ok: bool | None
    key_known: bool
    key_id: str = ""
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: 产物已按保留期删除（合法删除，不是篡改）。验签结论不变，只改口径。
    purged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact": self.artifact,
            "ok": self.ok,
            "signature_ok": self.signature_ok,
            "hash_ok": self.hash_ok,
            "key_known": self.key_known,
            "key_id": self.key_id,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "purged": self.purged,
        }


def verify(
    settings: Settings,
    artifact: str,
    *,
    expected_hash: str | None = None,
    expected_version: int | None = None,
) -> VerificationResult:
    """校验签名、产物哈希、版本与历史链。

    ok = 签名有效 且 密钥已知 且（给了 expected_hash 时）哈希一致。
    「无模型调用」「未给哈希比对」「无历史链」算 warning，不算失败——
    非模型产物（手工写的 runbook）是合法降级，不能因此判红。
    """
    status, record = load_status(settings, artifact)
    if status == "missing":
        return VerificationResult(artifact, False, False, None, False, reasons=(f"无溯源记录：{artifact}",))
    if record is None:
        return VerificationResult(
            artifact, False, False, None, False, reasons=(f"溯源记录损坏，无法解析：{artifact}",)
        )

    reasons: list[str] = []
    warnings: list[str] = []
    keys = resolve_keys(settings, record.key_id)
    key_known = bool(keys)
    signature_ok = False
    matched_kid = record.key_id
    if not key_known:
        reasons.append(
            f"记录 key_id={record.key_id or '（旧格式无 kid）'}，本机无对应密钥——"
            "这不是「被篡改」的结论，需取得签发方密钥后复验"
        )
    else:
        for key in keys:
            if hmac.compare_digest(record.signature, _sign(record.to_dict(with_signature=False), key)):
                signature_ok = True
                matched_kid = matched_kid or key_id_of(key)
                break
        if not signature_ok:
            reasons.append("签名不匹配（记录字段被改，或签发密钥已不可得）")

    hash_ok: bool | None = None
    if expected_hash is not None:
        hash_ok = record.artifact_hash == expected_hash
        if not hash_ok:
            reasons.append(
                f"产物哈希不匹配（记录 {record.artifact_hash} ≠ 当前 {expected_hash}）——"
                "产物在签发后被改动，或记录指向的是旧版本"
            )
    else:
        warnings.append("未提供当前产物哈希，本次只验签名不验产物一致性")

    if expected_version is not None and int(record.artifact_version or 0) != int(expected_version):
        reasons.append(f"版本不匹配（记录 v{record.artifact_version} ≠ 当前 v{expected_version}）")

    if not record.calls:
        warnings.append("无模型调用记录（该产物可能非模型生成：合法，但不可宣称由 AI 生成）")

    # 历史链：当前记录必须是历史最后一条；prev 必须能在历史中找到
    history = load_history(settings, artifact)
    if not history:
        if record.prev:
            warnings.append("历史链缺失：当前记录声明有前序版本，但 events 文件不存在（不可证明未被删改）")
        else:
            warnings.append("无历史链（首版记录或 v1 旧格式）")
    else:
        hashes = [record_hash(item) for item in history]
        if hashes[-1] != record_hash(record):
            reasons.append("当前记录与历史链末条不一致（当前视图被替换）")
        if record.prev and record.prev not in hashes:
            reasons.append("prev 指向的记录不在历史链中（历史行被删或改）")
        for index in range(1, len(history)):
            expected_prev = hashes[index - 1]
            if history[index].prev != expected_prev:
                reasons.append(f"历史链在第 {index + 1} 行断裂（prev 不指向前一条）")
                break

    ok = signature_ok and key_known and (hash_ok is not False) and not reasons
    marker = purge_marker(settings, artifact)
    purged = marker is not None
    if purged:
        reasons = [reason for reason in reasons if not reason.startswith("产物哈希不匹配")]
        stamp = (marker or {}).get("purged_at") or "（时间未知）"
        actor = (marker or {}).get("actor") or "（未记录）"
        note = (marker or {}).get("reason") or ""
        warnings.append(f"产物已按保留期删除：{stamp} by {actor}" + (f"（{note}）" if note else ""))
        # 已删除的产物没有"当前哈希"，hash_ok 保持 None（未比对），不能被当成不一致
        hash_ok = None
        ok = signature_ok and key_known and not reasons
    return VerificationResult(
        artifact=artifact,
        ok=ok,
        signature_ok=signature_ok,
        hash_ok=hash_ok,
        key_known=key_known,
        key_id=matched_kid,
        reasons=tuple(reasons),
        warnings=tuple(warnings),
        purged=purged,
    )


def audit(settings: Settings, *, names: Sequence[str] | None = None) -> dict[str, Any]:
    """批量核对全部（或指定）溯源记录，供 CI/合规使用。

    期望哈希与版本取自产物库当前值：记录指向旧版本会判为哈希不一致（这正是要发现的）。
    """
    from specflow.artifacts.store import ArtifactStore

    store = ArtifactStore(settings)
    targets = list(names) if names is not None else list_artifacts(settings)
    results: list[VerificationResult] = []
    for name in targets:
        try:
            artifact = store.load_or_none(name)
        except Exception as exc:
            results.append(
                VerificationResult(
                    artifact=name,
                    ok=False,
                    signature_ok=False,
                    hash_ok=False,
                    key_known=False,
                    reasons=(f"产物无法读取：{exc}",),
                )
            )
            continue
        result = verify(
            settings,
            name,
            expected_hash=artifact.hash if artifact is not None else None,
            expected_version=artifact.version if artifact is not None else None,
        )
        if artifact is None and not result.purged:
            result = VerificationResult(
                artifact=name,
                ok=False,
                signature_ok=result.signature_ok,
                hash_ok=result.hash_ok,
                key_known=result.key_known,
                key_id=result.key_id,
                reasons=(*result.reasons, "产物文件不存在，无法比对当前哈希"),
                warnings=result.warnings,
            )
        results.append(result)
    failed = [r for r in results if not r.ok]
    warned = [r for r in results if r.ok and r.warnings]
    return {
        "schema_version": SCHEMA_VERSION,
        "total": len(results),
        "passed": len(results) - len(failed),
        "failed": len(failed),
        "warned": len(warned),
        "purged": sum(1 for result in results if result.purged),
        "results": [r.to_dict() for r in results],
    }


def list_artifacts(settings: Settings) -> list[str]:
    directory = provenance_dir(settings)
    if not directory.is_dir():
        return []
    # `.purged.json` 是删除标记，不是产物名——不过滤会出现名为 "design.md.purged" 的幽灵产物
    return sorted(path.stem for path in directory.glob("*.json") if not path.stem.endswith(".purged"))
