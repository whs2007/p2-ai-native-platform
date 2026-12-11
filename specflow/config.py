"""Settings：环境变量 + `.env` + 显式覆盖项（docs/07 §2.1）。

优先级：overrides > 进程环境变量 > <project_dir>/.env > <platform_root>/.env > 默认值。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from specflow.errors import UsageError

_PLATFORM_ROOT = Path(__file__).resolve().parent.parent

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def _as_bool(raw: Any, default: bool = False, *, key: str = "") -> bool:
    """解析布尔配置；非法值 fail-fast，绝不静默降级（审计 P2）。

    以前 `SPECFLOW_ENTERPRISE=ture` 会悄悄变成 False，用户以为开了企业档
    其实没开。现在直接报出配置项名与合法值。
    """
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise UsageError(
        f"配置项 {key or '<未命名>'} 的布尔值非法：{raw!r}（可选 1/true/yes/on 或 0/false/no/off）"
    )


def _bool_env(pick: Any, name: str, default: bool) -> bool:
    return _as_bool(pick(name, "1" if default else "0"), default, key=name)


def _as_float(raw: Any, default: float) -> float:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _as_int(raw: Any, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def read_dotenv(path: Path) -> dict[str, str]:
    """解析 KEY=VALUE 形式的 .env；忽略注释/空行，去除值两端引号。"""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, PermissionError, UnicodeDecodeError):
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


@dataclass(frozen=True)
class Settings:
    project_dir: Path
    spec_dir: Path
    llm_mode: str = "auto"
    platform_mode: str = "mock"
    platform_base_url: str = ""
    platform_token: str = ""
    platform_timeout_s: float = 10.0
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_temperature: float = 0.3
    llm_timeout_s: float = 60.0
    llm_json_mode: bool = True
    llm_cache: bool = False
    owner: str = "specflow-user"
    #: 租户维度（多团队共用一个 specflow 时区分账单与产物归属）。默认单一租户。
    tenant: str = "default"
    #: 成本计量开关。默认开：只有开了才看得见花了多少钱，而记账本身是旁路，
    #: 失败不影响调用（成本硬闸只在配置了预算时生效）。
    cost_enabled: bool = True
    #: 日/月花费上限（0 = 不设限，不阻断）。单位由 cost_currency 决定。
    cost_budget_daily: float = 0.0
    cost_budget_monthly: float = 0.0
    cost_currency: str = "CNY"
    #: 价格表路径；空 = `.spec/pricing.json`
    pricing_path: str = ""
    #: 保留期策略路径；空 = `.spec/retention.json`
    retention_path: str = ""
    strict_hooks: bool = False
    max_rounds: int = 3
    gate_repeat_limit: int = 3
    session_budget: int = 900
    prompt_budget: int = 300
    platform_fixture: str | None = None
    git_branch_enabled: bool = False
    platform_root: Path = _PLATFORM_ROOT
    staging_url: str = ""
    org_secret: str = ""
    org_dir: str = ""
    org_enabled: bool = False
    strict_gates: bool = False
    static_checks: bool = False
    enterprise: bool = False
    audit_enabled: bool = False
    enterprise_default_role: str = ""
    retry_max: int = 2
    retry_backoff_s: float = 0.05
    breaker_threshold: int = 3
    breaker_cooldown_s: float = 30.0
    enterprise_timeout_s: float = 30.0
    job_timeout_s: float = 0.0
    metrics_enabled: bool = True
    platform_preflight: bool = False
    oss_github_api: str = "https://api.github.com"
    oss_github_token: str = ""
    oss_github_repo: str = ""
    oss_github_workflow: str = ""
    oss_staging_url: str = ""
    oss_staging_token: str = ""
    oss_staging_secret: str = ""
    oss_poll_attempts: int = 3
    oss_poll_interval_s: float = 1.0
    # 执行网关档位：local（默认，零依赖）| container（Docker 只读挂载 + 禁网）
    execution_mode: str = "local"
    execution_allow_confirm: bool = False
    execution_container_image: str = "python:3.11-slim"
    execution_memory_limit: str = "1g"
    execution_cpu_limit: float = 1.0
    #: 覆盖率门槛（百分比）。0 = 关闭；>0 时 verifier 的 python 栈会带 --cov 并判定
    coverage_min: float = 0.0

    # ------------------------------------------------------------------ #
    # 派生路径
    # ------------------------------------------------------------------ #
    @property
    def artifacts_dir(self) -> Path:
        return self.spec_dir / "artifacts"

    @property
    def traces_dir(self) -> Path:
        return self.spec_dir / "traces"

    @property
    def backup_dir(self) -> Path:
        return self.spec_dir / "backup"

    @property
    def locks_dir(self) -> Path:
        return self.spec_dir / "locks"

    @property
    def index_dir(self) -> Path:
        return self.spec_dir / "index"

    @property
    def cache_dir(self) -> Path:
        return self.spec_dir / "cache" / "llm"

    @property
    def state_path(self) -> Path:
        return self.spec_dir / "state.json"

    @property
    def artifacts_index_path(self) -> Path:
        return self.index_dir / "artifacts.json"

    @property
    def package_dir(self) -> Path:
        """specflow 包目录（安装后 = site-packages/specflow）。"""
        return Path(__file__).resolve().parent

    @property
    def skills_dir(self) -> Path:
        # 随包分发，保证 pip install 后仍能找到 9 个阶段定义
        return self.package_dir / "skills"

    @property
    def templates_dir(self) -> Path:
        return self.package_dir / "templates"

    @property
    def fixture_repo(self) -> Path:
        return self.platform_root / "fixtures" / "demo-repo"

    @property
    def effective_llm_mode(self) -> str:
        if self.llm_mode == "auto":
            return "live" if self.llm_api_key else "mock"
        return self.llm_mode

    @property
    def effective_static_checks(self) -> bool:
        """静态门禁：显式开关、local 平台（真实执行）或企业级配置档下启用。"""
        return self.static_checks or self.platform_mode == "local" or self.enterprise

    @property
    def enterprise_enabled(self) -> bool:
        return bool(self.enterprise or self.audit_enabled)

    # ------------------------------------------------------------------ #
    # 构造
    # ------------------------------------------------------------------ #
    @classmethod
    def load(
        cls,
        project_dir: Path | str | None = None,
        overrides: Mapping[str, Any] | None = None,
    ) -> Settings:
        overrides = dict(overrides or {})
        project = (
            Path(project_dir or os.environ.get("SPECFLOW_PROJECT_DIR") or os.getcwd()).expanduser().resolve()
        )

        dotenvs = [read_dotenv(project / ".env"), read_dotenv(_PLATFORM_ROOT / ".env")]

        def pick(name: str, default: Any = None) -> Any:
            if name in overrides and overrides[name] is not None:
                return overrides[name]
            if name in os.environ and os.environ[name] != "":
                return os.environ[name]
            for dotenv in dotenvs:
                if name in dotenv and dotenv[name] != "":
                    return dotenv[name]
            return default

        spec_name = str(pick("SPECFLOW_SPEC_DIR", ".spec")).strip() or ".spec"
        spec_dir = (project / spec_name).resolve()

        llm_mode = str(pick("LLM_MODE", pick("SPECFLOW_MODE", "auto"))).strip().lower()
        if llm_mode not in {"auto", "live", "mock"}:
            raise UsageError(f"LLM_MODE 非法：{llm_mode}（可选 auto/live/mock）")
        platform_mode = str(pick("PLATFORM_MODE", "mock")).strip().lower()
        if platform_mode not in {"mock", "live", "local", "oss"}:
            raise UsageError(f"PLATFORM_MODE 非法：{platform_mode}（可选 mock/live/local/oss）")
        platform_base_url = str(pick("PLATFORM_BASE_URL", "") or "").strip()
        platform_token = str(pick("PLATFORM_TOKEN", "") or "").strip()
        platform_timeout_s = _as_float(pick("PLATFORM_TIMEOUT_S", 10.0), 10.0)
        if platform_mode == "live":
            missing = [
                name
                for name, value in (
                    ("PLATFORM_BASE_URL", platform_base_url),
                    ("PLATFORM_TOKEN", platform_token),
                )
                if not value
            ]
            if missing:
                raise UsageError(f"PLATFORM_MODE=live 需要配置 {' 和 '.join(missing)}")
        if platform_mode == "oss":
            oss_required = {
                "SPECFLOW_OSS_GITHUB_TOKEN": str(pick("SPECFLOW_OSS_GITHUB_TOKEN", "") or "").strip(),
                "SPECFLOW_OSS_GITHUB_REPO": str(pick("SPECFLOW_OSS_GITHUB_REPO", "") or "").strip(),
                "SPECFLOW_OSS_GITHUB_WORKFLOW": str(pick("SPECFLOW_OSS_GITHUB_WORKFLOW", "") or "").strip(),
            }
            oss_missing = [name for name, value in oss_required.items() if not value]
            if oss_missing:
                raise UsageError(
                    f"PLATFORM_MODE=oss 需要配置 {'、'.join(oss_missing)}；"
                    "SPECFLOW_OSS_STAGING_URL 可选（缺失时 rpc_call 明确报 unsupported）；见 docs/18 §4"
                )

        fixture = str(pick("SPECFLOW_PLATFORM_FIXTURE", "") or "").strip() or None
        staging_url = str(pick("SPECFLOW_STAGING_URL", "") or "").strip()
        org_secret = str(pick("SPECFLOW_ORG_SECRET", "") or "").strip()
        org_dir = str(pick("SPECFLOW_ORG_DIR", "") or "").strip()

        return cls(
            project_dir=project,
            spec_dir=spec_dir,
            llm_mode=llm_mode,
            platform_mode=platform_mode,
            platform_base_url=platform_base_url,
            platform_token=platform_token,
            platform_timeout_s=platform_timeout_s,
            llm_base_url=str(pick("LLM_BASE_URL", "https://api.deepseek.com/v1")).strip(),
            llm_api_key=str(pick("LLM_API_KEY", "") or "").strip(),
            llm_model=str(pick("LLM_MODEL", "deepseek-chat")).strip(),
            llm_temperature=_as_float(pick("LLM_TEMPERATURE", 0.3), 0.3),
            llm_timeout_s=_as_float(pick("LLM_TIMEOUT_S", 60.0), 60.0),
            llm_json_mode=_bool_env(pick, "LLM_JSON_MODE", True),
            llm_cache=_bool_env(pick, "LLM_CACHE", False),
            owner=str(pick("SPECFLOW_OWNER", "specflow-user")).strip() or "specflow-user",
            tenant=str(pick("SPECFLOW_TENANT", "default") or "default").strip() or "default",
            cost_enabled=_bool_env(pick, "SPECFLOW_COST", True),
            cost_budget_daily=_as_float(pick("SPECFLOW_BUDGET_DAILY", 0.0), 0.0),
            cost_budget_monthly=_as_float(pick("SPECFLOW_BUDGET_MONTHLY", 0.0), 0.0),
            cost_currency=str(pick("SPECFLOW_CURRENCY", "CNY") or "CNY").strip() or "CNY",
            pricing_path=str(pick("SPECFLOW_PRICING", "") or "").strip(),
            retention_path=str(pick("SPECFLOW_RETENTION_CONFIG", "") or "").strip(),
            strict_hooks=_bool_env(pick, "SPECFLOW_STRICT_HOOKS", False),
            max_rounds=_as_int(pick("SPECFLOW_MAX_ROUNDS", 3), 3),
            gate_repeat_limit=_as_int(pick("SPECFLOW_GATE_REPEAT_LIMIT", 3), 3),
            session_budget=_as_int(pick("SPECFLOW_SESSION_BUDGET", 900), 900),
            prompt_budget=_as_int(pick("SPECFLOW_PROMPT_BUDGET", 300), 300),
            platform_fixture=fixture,
            git_branch_enabled=_bool_env(pick, "SPECFLOW_GIT_BRANCH", False),
            staging_url=staging_url,
            org_secret=org_secret,
            org_dir=org_dir,
            org_enabled=_bool_env(pick, "SPECFLOW_ORG_ENABLED", False),
            strict_gates=_bool_env(pick, "SPECFLOW_STRICT_GATES", False),
            static_checks=_bool_env(pick, "SPECFLOW_STATIC_CHECKS", False),
            enterprise=_bool_env(pick, "SPECFLOW_ENTERPRISE", False),
            audit_enabled=_bool_env(pick, "SPECFLOW_AUDIT", False),
            enterprise_default_role=str(pick("SPECFLOW_ENTERPRISE_ROLE", "") or "").strip(),
            retry_max=_as_int(pick("SPECFLOW_RETRY_MAX", 2), 2),
            retry_backoff_s=_as_float(pick("SPECFLOW_RETRY_BACKOFF_S", 0.05), 0.05),
            breaker_threshold=_as_int(pick("SPECFLOW_BREAKER_THRESHOLD", 3), 3),
            breaker_cooldown_s=_as_float(pick("SPECFLOW_BREAKER_COOLDOWN_S", 30.0), 30.0),
            enterprise_timeout_s=_as_float(pick("SPECFLOW_ENTERPRISE_TIMEOUT_S", 30.0), 30.0),
            job_timeout_s=_as_float(pick("SPECFLOW_JOB_TIMEOUT_S", 0.0), 0.0),
            metrics_enabled=_bool_env(pick, "SPECFLOW_METRICS", True),
            platform_preflight=_bool_env(pick, "SPECFLOW_PLATFORM_PREFLIGHT", False),
            oss_github_api=str(pick("SPECFLOW_OSS_GITHUB_API", "https://api.github.com")).strip(),
            oss_github_token=str(pick("SPECFLOW_OSS_GITHUB_TOKEN", "") or "").strip(),
            oss_github_repo=str(pick("SPECFLOW_OSS_GITHUB_REPO", "") or "").strip(),
            oss_github_workflow=str(pick("SPECFLOW_OSS_GITHUB_WORKFLOW", "") or "").strip(),
            oss_staging_url=str(pick("SPECFLOW_OSS_STAGING_URL", "") or "").strip(),
            oss_staging_token=str(pick("SPECFLOW_OSS_STAGING_TOKEN", "") or "").strip(),
            oss_staging_secret=str(pick("SPECFLOW_OSS_STAGING_SECRET", "") or "").strip(),
            oss_poll_attempts=_as_int(pick("SPECFLOW_OSS_POLL_ATTEMPTS", 3), 3),
            oss_poll_interval_s=_as_float(pick("SPECFLOW_OSS_POLL_INTERVAL_S", 1.0), 1.0),
            execution_mode=str(pick("SPECFLOW_EXECUTION_MODE", "local")).strip().lower(),
            execution_allow_confirm=_bool_env(pick, "SPECFLOW_EXECUTION_ALLOW_CONFIRM", False),
            execution_container_image=str(pick("SPECFLOW_EXECUTION_IMAGE", "python:3.11-slim")),
            execution_memory_limit=str(pick("SPECFLOW_EXECUTION_MEMORY", "1g")),
            execution_cpu_limit=_as_float(pick("SPECFLOW_EXECUTION_CPU", 1.0), 1.0),
            coverage_min=_as_float(pick("SPECFLOW_COVERAGE_MIN", 0.0), 0.0),
        )

    def with_overrides(self, **kw: Any) -> Settings:
        unknown = set(kw) - {f.name for f in self.__dataclass_fields__.values()}
        if unknown:
            raise UsageError(f"未知配置项：{', '.join(sorted(unknown))}")
        return replace(self, **kw)

    def ensure_spec_dirs(self) -> None:
        for path in (
            self.spec_dir,
            self.artifacts_dir,
            self.traces_dir,
            self.backup_dir,
            self.locks_dir,
            self.index_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
