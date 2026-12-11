"""需求澄清门禁（E2）：在 TDD 回流之前，把"错误假设"拦在规格层。

设计动机（对应外部差距 E2）：
- Spec Kit `/speckit.clarify` 是完整路径第二步；Vibe Coding 与 SDD 的分水岭在"先问清再写"；
- 本项目自己的痛点句就是"避免模型在错误假设上连续扩散"——clarify 比 3 轮 TDD 回流更早拦。

企业级升级（v2，2026-12-10 深度审计后）：
- **章节检测按标题而非子串**：旧实现用 `"验收标准" in text`，一句「暂无验收标准」就能骗过检查；
  现在只认 Markdown 标题行（`# 验收标准` / `## Out of Scope`）。
- **重跑不覆盖人工答案**：旧实现每次 `clarify` 都保存产物 → 版本 +1 且把「回答」段重置为待回答；
  现在合并已有 `answers`，且内容未变时**幂等跳过保存**（不升版本、不制造噪声）。
- **未答复可门控**：新增 `unresolved()`，`STRICT_GATES=1` 时 `/tech-design` 前置检查会阻断；
  这是把「报告」变成「门」的关键一步，但默认关闭，不冲击既有流程。
- **检查模式只读**：`--check` 不落盘，供 CI 与人工巡检使用。

诚实边界（必须随模块一起讲）：
- **规则式检测，不做语义理解**：只认可枚举的模糊信号（模糊词 / 缺章节 / 缺量化）。
  它抓不住"语义上模糊但用词精确"的需求；这是"能枚举就拦，不能枚举就诚实放过"。
- **不自动代替人回答**：问题清单由人回答，答案回写产物；Agent 不得自问自答——
  否则又回到"机器自批"的老问题（与机器自批≠人批的口径一致）。
- **未答复 ≠ 需求错误**：它只表示「有人跑过 clarify 且问题还没答」，阻断是提醒不是判决。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.util import read_text

ARTIFACT_NAME = "clarifications.md"

#: 可枚举的模糊信号：命中即生成一问。每条 (pattern, 问题模板, 说明)。
AMBIGUITY_SIGNALS: tuple[tuple[str, str, str], ...] = (
    (r"不断优化|持续改进|尽快|及时|高效地", "「{token}」的量化标准是什么？", "程度副词没有可测阈值"),
    (r"等等|诸如此类|包括但不限于", "「{token}」之后还包含哪些具体项？", "开放枚举让范围不可界定"),
    (r"合适|合理|适当|尽量|可能|大概|左右", "「{token}」的判定边界是什么？", "模糊限定词无法写进验收标准"),
    (r"用户友好|易用|美观|现代化|流畅", "「{token}」如何转成可验证的验收标准？", "主观形容词不可测"),
    (r"支持.*(多种|多个|一些)", "「{token}」具体支持哪几种？数量上限是多少？", "数量与种类未枚举"),
)

#: 结构性章节：只认标题行，避免「正文提到一次」就算写了该章节。
SECTION_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("验收标准", r"^#{1,6}\s*.*(验收标准|acceptance\s*criteria)", "缺少「验收标准」章节——完成条件未定义"),
    ("范围外", r"^#{1,6}\s*.*(范围外|非目标|out\s*of\s*scope)", "缺少「范围外」章节——边界未声明"),
)

_MAX_QUESTIONS = 5

_CLARIFICATIONS_TEMPLATE = """# 需求澄清清单

> 由 `specflow clarify` 自动生成（规则式检测，非语义理解）。问题由人回答后写回本文件「回答」段。
> 未回答的问题不应进入 `/tech-design`——在错误假设上做设计是浪费。

## 检测到的模糊点

{questions}

## 回答（由人填写）

{answers}

## 附录

```json
{appendix}
```
"""


@dataclass(frozen=True)
class Question:
    id: str
    signal: str
    question: str
    evidence: str
    answer: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "signal": self.signal,
            "question": self.question,
            "evidence": self.evidence,
            "answered": bool(self.answer.strip()),
        }


@dataclass(frozen=True)
class ClarifyReport:
    source: str
    questions: tuple[Question, ...]
    passed: bool  # 无模糊点 → True

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "question_count": len(self.questions),
            "passed": self.passed,
            "questions": [q.to_dict() for q in self.questions],
        }


def detect(text: str, *, max_questions: int = _MAX_QUESTIONS) -> list[Question]:
    """规则式歧义检测：扫描可枚举模糊信号，最多 max_questions 条。"""
    found: list[Question] = []
    seen_signals: set[str] = set()
    for pattern, template, _why in AMBIGUITY_SIGNALS:
        for match in re.finditer(pattern, text):
            token = match.group(0)
            key = f"{pattern}|{token}"
            if key in seen_signals:
                continue
            seen_signals.add(key)
            line_no = text.count("\n", 0, match.start()) + 1
            lines = text.splitlines()
            line = lines[line_no - 1] if line_no - 1 < len(lines) else ""
            found.append(
                Question(
                    id=f"Q-{len(found) + 1:02d}",
                    signal=token,
                    question=template.format(token=token),
                    evidence=f"L{line_no}: {line.strip()[:80]}",
                )
            )
            if len(found) >= max_questions:
                return found
    return found


def missing_sections(text: str) -> list[tuple[str, str]]:
    """返回缺失的结构性章节 [(名称, 提示)]。只认标题行。"""
    missing: list[tuple[str, str]] = []
    for name, pattern, hint in SECTION_PATTERNS:
        if not re.search(pattern, text, re.IGNORECASE | re.MULTILINE):
            missing.append((name, hint))
    return missing


def analyze(source_text: str, *, source: str = "prd.md") -> ClarifyReport:
    questions = detect(source_text)
    # 结构性缺失：PRD 没有验收标准/范围外章节时，也算一个澄清点。
    for section, hint in missing_sections(source_text):
        if len(questions) >= _MAX_QUESTIONS:
            break
        questions.append(
            Question(
                id=f"Q-{len(questions) + 1:02d}",
                signal=f"缺章节:{section}",
                question=f"{hint}，请补充。",
                evidence="（全文未检出该章节标题）",
            )
        )
    return ClarifyReport(source=source, questions=tuple(questions), passed=not questions)


def render(report: ClarifyReport, *, answers: Mapping[str, str] | None = None) -> str:
    answers = {str(k): str(v) for k, v in (answers or {}).items()}
    if report.passed:
        q_block = "_未检出可枚举的模糊信号（规则式检测，非语义保证）。_"
        a_block = "_无需回答。_"
    else:
        q_block = "\n".join(
            f"- **{q.id}** [{q.signal}] {q.question}\n  - 证据：{q.evidence}" for q in report.questions
        )
        a_block = "\n".join(f"- **{q.id}**：{answers.get(q.id) or '（待回答）'}" for q in report.questions)
    questions_payload = [
        {**q.to_dict(), "answered": bool(answers.get(q.id, "").strip())} for q in report.questions
    ]
    appendix = json.dumps(
        {
            "source": report.source,
            "question_count": len(report.questions),
            "passed": report.passed,
            "questions": questions_payload,
            "answers": {k: v for k, v in answers.items() if v.strip()},
        },
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    return _CLARIFICATIONS_TEMPLATE.format(questions=q_block, answers=a_block, appendix=appendix)


def _normalize(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip().splitlines()) + "\n"


def load_existing_answers(settings: Settings) -> dict[str, str]:
    """从已有 clarifications.md 的附录读取人工答案（重跑时合并，不丢弃）。"""
    store = ArtifactStore(settings)
    artifact = store.load_or_none(ARTIFACT_NAME)
    if artifact is None:
        return {}
    appendix = artifact.appendix() or {}
    raw = appendix.get("answers") or {}
    return {str(k): str(v) for k, v in dict(raw).items() if str(v).strip()}


def unresolved(settings: Settings) -> list[Question]:
    """返回「已检出但未答复」的问题；无澄清产物时返回空（门禁只在有人跑过 clarify 时生效）。"""
    store = ArtifactStore(settings)
    artifact = store.load_or_none(ARTIFACT_NAME)
    if artifact is None:
        return []
    appendix = artifact.appendix() or {}
    answers = {str(k): str(v) for k, v in dict(appendix.get("answers") or {}).items() if str(v).strip()}
    pending: list[Question] = []
    for raw in appendix.get("questions") or []:
        if not isinstance(raw, dict):
            continue
        qid = str(raw.get("id") or "")
        if qid and qid not in answers:
            pending.append(
                Question(
                    id=qid,
                    signal=str(raw.get("signal") or ""),
                    question=str(raw.get("question") or ""),
                    evidence=str(raw.get("evidence") or ""),
                )
            )
    return pending


def save_report(
    settings: Settings,
    report: ClarifyReport,
    *,
    answers: Mapping[str, str] | None = None,
    artifact_name: str = ARTIFACT_NAME,
) -> Path:
    """落澄清清单产物（不计入 9 阶段，不进主链路门控）。

    幂等：内容与已有产物一致时不保存（不升版本），并把已有答案合并进来。
    """
    merged: dict[str, str] = {**load_existing_answers(settings)}
    for key, value in (answers or {}).items():
        text = str(value).strip()
        if text:
            merged[str(key)] = text
    body = render(report, answers=merged)
    store = ArtifactStore(settings)
    old = store.load_or_none(artifact_name)
    if old is not None and _normalize(old.body) == _normalize(body):
        return old.path
    artifact = store.save(
        artifact_name,
        body,
        meta={"source": report.source, "stage": "clarify"},
        status="draft",
        stage="clarify",
    )
    return artifact.path


def load_prd_text(settings: Settings) -> str:
    """优先读 prd.md 产物正文；没有则读 sources/ 或 docs/prd/ 的原文件。"""
    store = ArtifactStore(settings)
    artifact = store.load_or_none("prd.md")
    if artifact is not None:
        return artifact.body
    for candidate in (
        settings.spec_dir / "sources" / "prd.md",
        settings.project_dir / "docs" / "prd" / "prd.md",
    ):
        if candidate.is_file():
            return read_text(candidate)
    return ""
