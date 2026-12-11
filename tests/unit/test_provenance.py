"""E1 代码级溯源单测：签名绑定 / 篡改检测 / 密钥轮换 / 历史链 / 批量审计 / CLI。

v2 新增：key_id 与轮换、artifact_version、只追加历史链、audit、验签不生成密钥。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.errors import UsageError
from specflow.provenance import (
    KEY_ENV,
    ProvenanceCall,
    audit,
    bind,
    key_id_of,
    list_artifacts,
    load,
    load_history,
    path_of,
    prompt_fingerprint,
    rotate_key,
    verify,
)


def _call(model: str = "qwen-plus", *, scenario: str = "design") -> ProvenanceCall:
    return ProvenanceCall(
        model=model,
        mode="mock",
        prompt_fingerprint=prompt_fingerprint([{"role": "user", "content": "约拜访"}]),
        usage={"total_tokens": 42},
        request_id="req-1",
        scenario=scenario,
    )


def _bind(settings: Settings, name: str = "design.md", version: int = 1, *, calls=None) -> object:
    return bind(
        settings,
        artifact=name,
        artifact_hash="abc123",
        artifact_version=version,
        stage="tech-design",
        calls=[_call()] if calls is None else calls,
        caller="tester",
    )


def test_bind_verify_roundtrip(settings: Settings) -> None:
    record = _bind(settings)
    result = verify(settings, "design.md", expected_hash="abc123", expected_version=1)
    assert result.ok, result.reasons
    assert result.signature_ok and result.hash_ok and result.key_known
    assert record.signature
    assert record.calls[0].model == "qwen-plus"
    assert record.artifact_version == 1 and record.stage == "tech-design"
    assert record.key_id == key_id_of(
        (settings.spec_dir / "platform" / "provenance.key").read_bytes().strip()
    )
    assert load(settings, "design.md") is not None
    assert len(load_history(settings, "design.md")) == 1


def test_verify_detects_artifact_hash_tamper(settings: Settings) -> None:
    _bind(settings)
    result = verify(settings, "design.md", expected_hash="deadbeef")
    assert not result.ok
    assert result.hash_ok is False
    assert any("产物哈希不匹配" in reason for reason in result.reasons)


def test_verify_detects_record_tamper(settings: Settings) -> None:
    _bind(settings)
    path = settings.spec_dir / "provenance" / "design.md.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["artifact_hash"] = "evil123"
    path.write_text(json.dumps(data), encoding="utf-8")
    result = verify(settings, "design.md")
    assert not result.ok
    assert not result.signature_ok
    assert any("签名不匹配" in reason for reason in result.reasons)


def test_verify_detects_version_mismatch(settings: Settings) -> None:
    _bind(settings, version=2)
    result = verify(settings, "design.md", expected_hash="abc123", expected_version=3)
    assert not result.ok
    assert any("版本不匹配" in reason for reason in result.reasons)


def test_prompt_fingerprint_is_stable_and_order_sensitive() -> None:
    a = prompt_fingerprint([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}])
    b = prompt_fingerprint([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}])
    c = prompt_fingerprint([{"role": "user", "content": "U"}, {"role": "system", "content": "S"}])
    assert a == b
    assert a != c  # 角色顺序变化 → 指纹变化（提示词结构敏感）


def test_no_calls_is_honest_degradation(settings: Settings) -> None:
    bind(settings, artifact="index.md", artifact_hash="hash1", calls=())
    result = verify(settings, "index.md", expected_hash="hash1")
    assert result.ok  # 完整性没问题
    assert any("无模型调用记录" in warning for warning in result.warnings)  # 但不能宣称 AI 生成


def test_verify_does_not_create_key_when_missing(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind(settings)
    monkeypatch.delenv(KEY_ENV, raising=False)
    key_path = settings.spec_dir / "platform" / "provenance.key"
    key_path.unlink()
    result = verify(settings, "design.md", expected_hash="abc123")
    assert not result.ok
    assert result.key_known is False
    assert any("本机无对应密钥" in reason for reason in result.reasons)
    assert not key_path.exists()  # 旧实现会在验签时静默生成新钥，把「缺钥」误报成「篡改」


def test_rotate_key_keeps_history_verifiable(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(KEY_ENV, raising=False)
    _bind(settings)
    old_kid, new_kid = rotate_key(settings)
    assert old_kid != new_kid
    # 旧记录仍可验签（旧钥已归档到 keyring）
    assert verify(settings, "design.md", expected_hash="abc123").ok
    # 新绑定使用新钥，且记录里的 kid 变了
    record = _bind(settings, version=2)
    assert record.key_id == new_kid
    assert verify(settings, "design.md", expected_hash="abc123", expected_version=2).ok
    # 历史链两条都还在
    assert len(load_history(settings, "design.md")) == 2


def test_history_chain_detects_deleted_entry(settings: Settings) -> None:
    _bind(settings, version=1)
    _bind(settings, version=2)
    history_path = settings.spec_dir / "provenance" / "design.md.events.jsonl"
    lines = history_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    history_path.write_text(lines[1] + "\n", encoding="utf-8")  # 删掉第一条（prev 指向的记录没了）
    result = verify(settings, "design.md", expected_hash="abc123")
    assert not result.ok
    assert any("prev 指向的记录不在历史链" in reason for reason in result.reasons)


def test_audit_passes_then_catches_artifact_drift(settings: Settings) -> None:
    from specflow.artifacts.store import ArtifactStore

    store = ArtifactStore(settings)
    artifact = store.save("design.md", "# 设计\n\n## 选型\nA", stage="tech-design")
    bind(
        settings,
        artifact="design.md",
        artifact_hash=artifact.hash,
        artifact_version=artifact.version,
        stage="tech-design",
        calls=[_call()],
    )
    report = audit(settings)
    assert report["failed"] == 0 and report["total"] == 1, report

    store.save("design.md", "# 设计\n\n## 选型\nB（被改）", stage="tech-design")
    drifted = audit(settings)
    assert drifted["failed"] == 1
    assert any("产物哈希不匹配" in reason for reason in drifted["results"][0]["reasons"])


def test_list_artifacts(settings: Settings) -> None:
    assert list_artifacts(settings) == []
    _bind(settings, "a.md")
    _bind(settings, "b.md")
    assert list_artifacts(settings) == ["a.md", "b.md"]


def test_path_traversal_is_rejected(settings: Settings) -> None:
    with pytest.raises(UsageError):
        path_of(settings, "../../etc/passwd")


def test_cli_provenance_commands(inited_repo: Path, settings: Settings) -> None:
    from specflow.artifacts.store import ArtifactStore

    artifact = ArtifactStore(settings).save("design.md", "# 设计\n\n## 选型\nA", stage="tech-design")
    bind(
        settings,
        artifact="design.md",
        artifact_hash=artifact.hash,
        artifact_version=artifact.version,
        stage="tech-design",
        calls=[_call()],
        caller="tester",
    )

    from conftest import hook_env

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "specflow", "provenance", *args],
            cwd=inited_repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=hook_env(inited_repo),  # 与项目 run_cli 同口径：临时仓库需显式注入 PYTHONPATH
        )

    listed = run("list")
    assert listed.returncode == 0, listed.stderr
    assert "design.md" in listed.stdout

    # --json 放在子命令之前也必须生效（旧实现被子解析器默认值覆盖）
    listed_json = run("--json", "list")
    assert listed_json.returncode == 0, listed_json.stderr
    assert json.loads(listed_json.stdout)["artifacts"] == ["design.md"]

    shown = run("show", "design.md")
    assert shown.returncode == 0, shown.stderr
    assert "qwen-plus" in shown.stdout and "key_id=" in shown.stdout

    verified = run("verify", "design.md")
    assert verified.returncode == 0, verified.stderr + verified.stdout
    assert "PASS" in verified.stdout

    audited = run("audit", "--json")
    assert audited.returncode == 0, audited.stderr
    payload = json.loads(audited.stdout)
    assert payload["total"] == 1 and payload["failed"] == 0

    rotated = run("rotate-key")
    assert rotated.returncode == 0, rotated.stderr
    assert "密钥已轮换" in rotated.stdout
