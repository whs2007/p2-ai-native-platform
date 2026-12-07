"""组织级知识库：跨项目发布、去重、冲突落盘、AGENTS.md 幂等注入。"""

from __future__ import annotations

import hashlib
import time

import pytest

from specflow.org_knowledge import OrgStore, normalize_rule

AGENTS = """# AGENTS.md — demo 基线规则

> 版本：v0.1 ｜ 更新：2026-11-07

## 2. 工程规则（每条都必须可判定）
- R-01 文件读写使用 pathlib

## 5. 变更记录
- v0.1 ← 初始化
"""


def test_normalize_rule_ignores_punctuation_and_spacing() -> None:
    assert normalize_rule("使用 pathlib 读写文件") == normalize_rule("使用pathlib读写文件，")


def test_publish_deduplicates_and_records_conflicts(tmp_path) -> None:
    store = OrgStore(tmp_path / "org", enabled=True)
    first = store.publish(
        project="repo-a",
        requirement="REQ-1",
        rules=[
            {"id": "R-01", "text": "使用 pathlib 读写文件"},
            {"id": "R-02", "text": "不得引入新依赖"},
        ],
        conflicts=["新规则与 R-01 疑似语义冲突"],
        version="v0.2",
        by="lin.xu",
    )
    assert first["published"] == ["R-01", "R-02"]
    assert first["total_rules"] == 2
    assert first["conflicts_logged"] == 1
    assert len(store.conflicts()) == 1
    assert store.conflicts()[0]["status"] == "pending"

    second = store.publish(
        project="repo-b",
        requirement="REQ-2",
        rules=[{"id": "R-03", "text": "使用pathlib读写文件"}],
        version="v0.3",
        by="wang.lei",
    )
    assert second["published"] == []
    assert second["skipped_duplicate"] == ["R-03"]
    assert second["total_rules"] == 2
    assert store.summary()["projects"] == ["repo-a"]


def test_rules_are_reusable_from_another_project(tmp_path) -> None:
    store = OrgStore(tmp_path / "org", enabled=True)
    store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "必须写回归测试"}])
    another = OrgStore(tmp_path / "org", enabled=True)
    assert len(another.rules()) == 1
    assert "必须写回归测试" in another.render_context()
    assert "repo-a" in another.render_context()


def test_inject_agents_md_is_idempotent(tmp_path) -> None:
    store = OrgStore(tmp_path / "org", enabled=True)
    store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "必须写回归测试"}])
    path = tmp_path / "AGENTS.md"
    path.write_text(AGENTS, encoding="utf-8")
    first = store.inject_agents_md(path)
    text = path.read_text(encoding="utf-8")
    assert first["injected"] == 1 and first["changed"] is True
    assert text.count("## 6. 组织级复用规则（跨项目）") == 1
    assert "必须写回归测试" in text
    assert "## 2. 工程规则" in text and "## 5. 变更记录" in text
    second = store.inject_agents_md(path)
    assert second["changed"] is False
    assert path.read_text(encoding="utf-8") == text


def test_empty_store_removes_org_section(tmp_path) -> None:
    path = tmp_path / "AGENTS.md"
    store = OrgStore(tmp_path / "org", enabled=True)
    store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "必须写回归测试"}])
    path.write_text(AGENTS, encoding="utf-8")
    store.inject_agents_md(path)
    empty = OrgStore(tmp_path / "org2", enabled=True)
    empty.inject_agents_md(path)
    assert "## 6." not in path.read_text(encoding="utf-8")


def test_disabled_store_never_writes(tmp_path) -> None:
    store = OrgStore(tmp_path / "org", enabled=False)
    result = store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "x"}])
    assert result["enabled"] is False
    assert not (tmp_path / "org").exists()
    path = tmp_path / "AGENTS.md"
    path.write_text(AGENTS, encoding="utf-8")
    assert store.inject_agents_md(path)["changed"] is False
    assert path.read_text(encoding="utf-8") == AGENTS


def test_export_bundle_digest_covers_the_written_bytes(tmp_path) -> None:
    """返回的 sha256 必须是导出文件的摘要——它的全部用途就是校验文件完整性。

    此前是对「sort_keys 重建的一份序列化」取摘要，与写盘字节（indent=2、
    未排序键、末尾换行）处处不同，跨环境迁移时校验永远失败。
    """
    store = OrgStore(tmp_path / "org", enabled=True)
    store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "必须写回归测试"}])
    bundle = tmp_path / "bundle.json"
    info = store.export_bundle(bundle)
    assert info["sha256"] == hashlib.sha256(bundle.read_bytes()).hexdigest()[:16]


def test_summary_derives_counts_from_source_even_when_index_is_corrupt(tmp_path) -> None:
    """index.json 是派生缓存：损坏时不能让「规则 0 条」冒充真实状态。"""
    store = OrgStore(tmp_path / "org", enabled=True)
    store.publish(
        project="repo-a",
        requirement="REQ-1",
        rules=[{"id": "R-01", "text": "必须写回归测试"}, {"id": "R-02", "text": "不得引入新依赖"}],
    )
    store.retract("R-02", reason="规则过时", by="lin.xu")

    store.index_path.write_text("{这不是 JSON", encoding="utf-8")
    data = store.summary()
    # 2 条发布 + 1 条撤回记录：有效规则 1 条，版本（总行数）3
    assert data["rule_count"] == 1
    assert data["retracted_count"] == 1
    assert data["version"] == 3
    assert data["projects"] == ["repo-a"]
    assert data["index_corrupt"] is True

    # index 陈旧但合法：计数仍以 JSONL 为准，元数据保留
    store.index_path.write_text('{"rule_count": 0, "updated_at": "2026-01-01T00:00:00Z"}', encoding="utf-8")
    stale = store.summary()
    assert stale["rule_count"] == 1
    assert stale["updated_at"] == "2026-01-01T00:00:00Z"
    assert "index_corrupt" not in stale


def test_corrupt_jsonl_lines_are_counted_not_silently_swallowed(tmp_path) -> None:
    """损坏行不能拖垮读取，但必须在 summary 里留痕——「少了一条」与「本来就没有」是两件事。"""
    store = OrgStore(tmp_path / "org", enabled=True)
    store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "必须写回归测试"}])
    with store.rules_path.open("a", encoding="utf-8") as f:
        f.write("{这不是合法 JSON\n")
        f.write('["是数组不是对象"]\n')

    rules = store.rules()
    assert len(rules) == 1  # 坏行不拖垮正常读取

    report = store.summary()["corrupt_lines"]
    assert report == {"rules.jsonl": 2}

    clean = OrgStore(tmp_path / "org2", enabled=True)
    assert clean.summary()["corrupt_lines"] == {}


def test_publish_releases_lock_when_index_write_fails(tmp_path, monkeypatch) -> None:
    """发布中途写盘失败必须释放锁，否则后续发布要白等 5 秒陈旧清理。"""
    from specflow import org_knowledge

    store = OrgStore(tmp_path / "org", enabled=True)
    real = org_knowledge.atomic_write_text

    def fail_on_index(path, text, *args, **kwargs):
        if str(path).endswith("index.json"):
            raise OSError("模拟磁盘写失败")
        return real(path, text, *args, **kwargs)

    monkeypatch.setattr(org_knowledge, "atomic_write_text", fail_on_index)
    with pytest.raises(OSError):
        store.publish(project="repo-a", requirement="REQ-1", rules=[{"id": "R-01", "text": "规则一"}])
    assert not store.lock_path.exists()

    monkeypatch.setattr(org_knowledge, "atomic_write_text", real)
    started = time.monotonic()
    store.publish(project="repo-a", requirement="REQ-2", rules=[{"id": "R-02", "text": "规则二"}])
    assert time.monotonic() - started < 1.0
