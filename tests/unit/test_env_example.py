"""`.env.example` 与代码保持一致：声明的键必须真被读取，关键档位的键不能缺。

这是第三次踩同类问题（ADR 篇数、规模数字、配置项），所以做成可失败的检查：
README 写着「凭证只从环境变量注入，详见 .env.example」，那份文件要是缺项，
用户就只能在源码里翻。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = REPO_ROOT / ".env.example"

#: README 点名的各档位必需的键（用户按 README 走就必须能在这里找到）
REQUIRED_KEYS = {
    # 模型
    "LLM_MODE",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
    # 平台
    "PLATFORM_MODE",
    "PLATFORM_BASE_URL",
    "PLATFORM_TOKEN",
    # 企业档
    "SPECFLOW_ENTERPRISE",
    "SPECFLOW_ENTERPRISE_ROLE",
    # A1 宿主
    "SPECFLOW_HOST",
    # A2 执行边界
    "SPECFLOW_EXECUTION_MODE",
    # B1 平台真实化
    "SPECFLOW_OCR_CMD",
    "SPECFLOW_OIDC_ISSUER",
    "SPECFLOW_OIDC_CLIENT_ID",
    # B2 质量门
    "SPECFLOW_COVERAGE_MIN",
    # 运行时
    "SPECFLOW_OWNER",
    "SPECFLOW_SPEC_DIR",
}

#: 由宿主/系统注入的键，示例文件里出现反而误导（用户改不动也不该改）
_HOST_INJECTED = {"COMPUTERNAME", "SPECFLOW_SESSION_ID", "SPECFLOW_TASK_ID", "SPECFLOW_PROJECT_DIR"}

_KEY_RE = re.compile(r"^#?\s*([A-Z][A-Z0-9_]{2,})=")


def _example_keys() -> set[str]:
    keys: set[str] = set()
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = _KEY_RE.match(line.strip())
        if match:
            keys.add(match.group(1))
    return keys


def _code_source() -> str:
    """整个 specflow 包的源码拼一起。

    不去精确匹配 `environ.get` / `pick` / `_bool_env` 这些调用形态——它们不止一种
    （`_bool_env(pick, "KEY", ...)` 就不在 `pick("KEY")` 的形状里）。只要键名作为
    字符串字面量出现在包里，用户照着配就有意义。
    """
    parts: list[str] = []
    for path in (REPO_ROOT / "specflow").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        parts.append(path.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(parts)


def test_example_declares_all_required_keys() -> None:
    keys = _example_keys()
    missing = sorted(REQUIRED_KEYS - keys)
    assert not missing, f".env.example 缺这些档位的键：{missing}"


def test_every_example_key_is_actually_read() -> None:
    """示例里写的键必须真被代码引用——否则是废弃配置，照着配也没用。"""
    example = _example_keys() - _HOST_INJECTED
    source = _code_source()
    orphans = sorted(key for key in example if f'"{key}"' not in source and f"'{key}'" not in source)
    assert not orphans, f".env.example 里有代码不认的键：{orphans}"


def test_host_injected_keys_are_not_advertised() -> None:
    """宿主注入的键不该出现在示例里（用户配了也没意义，还容易误解）。"""
    example = _example_keys()
    leaked = sorted(example & _HOST_INJECTED)
    assert not leaked, f".env.example 不该声明宿主注入键：{leaked}"
