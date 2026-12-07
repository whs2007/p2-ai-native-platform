"""拜访计划日期解析（待 S5 的 TDD 流程实现）。

初始状态是 NotImplementedError：先由 Test Writer 写出失败的测试，再由
Executor 在同一任务的 files[] 内把它补成实现——与 go-s5 / node-s5 的
「先红后绿」路径一致。
"""

from __future__ import annotations

import datetime


def parse_plan_date(raw: str) -> datetime.date:
    """把 ``YYYY-MM-DD`` 解析成 ``datetime.date``。

    约定：
    - 只接受严格的 ISO 日期（``2026-11-01``），``2026/11/01`` 这类格式要报错；
    - 空白字符串（含纯空格、空串）报 ``ValueError``。
    """
    raise NotImplementedError("待实现：见 README.md 的验收点")
