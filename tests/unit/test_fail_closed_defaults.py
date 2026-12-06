"""A2-3：默认身份 fail-closed，审批权必须显式授予。"""

from __future__ import annotations

from types import SimpleNamespace

from specflow import auth


def _settings(role: str = "") -> SimpleNamespace:
    return SimpleNamespace(owner="specflow-user", enterprise_default_role=role)


def test_default_identity_has_no_approval_role() -> None:
    claims = auth.default_claims(_settings())
    assert claims["roles"] == ["developer"]
    assert "gate-approver" not in claims["roles"]


def test_explicit_role_grants_approval() -> None:
    claims = auth.default_claims(_settings("gate-approver"))
    assert "gate-approver" in claims["roles"]


def test_explicit_role_does_not_duplicate_developer() -> None:
    claims = auth.default_claims(_settings("developer"))
    assert claims["roles"].count("developer") == 1
