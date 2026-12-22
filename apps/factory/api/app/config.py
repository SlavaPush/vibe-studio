import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICIES_DIR = REPO_ROOT / "policies"
SANDBOX_DIR = REPO_ROOT / "docker" / "sandbox"
APP_DIR = "apps/chat"

DEFAULT_HOSTS = ("127.0.0.1:8001", "localhost:8001", "127.0.0.1:5173", "localhost:5173")
DEFAULT_ORIGINS = (
    "http://127.0.0.1:8001",
    "http://localhost:8001",
    "http://127.0.0.1:5173",
    "http://localhost:5173",
)
CLIENT_IP_SOURCES = ("xff_from_end", "xff_first", "true-client-ip", "cf-connecting-ip", "x-real-ip")


def _list(value: str | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        return default
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _proxy_hops(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise ValueError("PROXY_HOPS должна быть целым числом не меньше 1")
    return int(value)


def _client_ip_source(value: str) -> str:
    if value not in CLIENT_IP_SOURCES:
        raise ValueError(f"CLIENT_IP_SOURCE должна быть одним из значений: {', '.join(CLIENT_IP_SOURCES)}")
    return value


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./factory.sqlite"
    registry_url: str = ""
    trust_proxy_headers: bool = False
    proxy_hops: int = 1
    client_ip_source: str = "xff_from_end"
    allowed_hosts: tuple[str, ...] = DEFAULT_HOSTS
    allowed_origins: tuple[str, ...] = DEFAULT_ORIGINS
    artifacts_dir: Path = Path("../artifacts")
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    anthropic_base_url: str = "https://api.anthropic.com"
    models_policy: Path = POLICIES_DIR / "models.yaml"
    intake_policy: Path = POLICIES_DIR / "intake.yaml"
    session_ttl_hours: int = 168
    tasks_per_hour: int = 5
    intake_timeout_seconds: float = 30.0
    sse_ping_seconds: float = 15.0
    sse_poll_seconds: float = 1.0
    sse_check_seconds: float = 5.0
    access_check_seconds: float = 5.0
    slot_check_seconds: float = 60.0
    spec_wait_minutes: float = 30.0
    target_repo_url: str = ""
    workspace_dir: Path = Path("../workspace")
    paths_policy: Path = POLICIES_DIR / "paths.yaml"
    commands_policy: Path = POLICIES_DIR / "commands.yaml"
    sandbox_image: str = "vibe-factory-sandbox:p4"
    sandbox_containers: int = 2
    model_timeout_seconds: float | None = None
    task_time_limit_minutes: float = 60.0
    github_app_id: str = ""
    github_app_installation_id: str = ""
    github_app_private_key_path: Path | None = None
    github_repo: str = ""
    github_api_url: str = "https://api.github.com"
    github_push_url: str = ""
    release_poll_seconds: float = 20.0
    checks_timeout_minutes: float = 30.0
    reconcile_timeout_minutes: float = 30.0
    pr_review_calls: int = 2
    service_url: str = ""
    render_api_key: str | None = None
    render_service_id: str = ""
    prod_service_url: str = ""
    render_prod_service_id: str = ""
    render_api_url: str = "https://api.render.com"
    verify_seconds: float = 120.0
    verify_fault: bool = False
    external_deploy_wait_minutes: float = 30.0
    trusted_github_logins: tuple[str, ...] = ()
    github_app_slug: str = "vibe-factory"
    rework_limit: int = 1
    owner_login: str = ""
    web_dist_dir: Path | None = None

    @property
    def github_app_configured(self) -> bool:
        return bool(self.github_app_id and self.github_app_installation_id and self.github_app_private_key_path)

    @property
    def render_configured(self) -> bool:
        return bool(self.render_api_key and self.render_api_key.strip() and self.render_service_id)

    @property
    def cookie_secure(self) -> bool:
        return any(origin.lower().startswith("https://") for origin in self.allowed_origins)

    @property
    def push_url(self) -> str:
        return self.github_push_url or (f"https://github.com/{self.github_repo}.git" if self.github_repo else "")

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ
        return cls(
            database_url=env.get("FACTORY_DATABASE_URL") or cls.database_url,
            registry_url=env.get("FACTORY_REGISTRY_URL", ""),
            trust_proxy_headers=(env.get("TRUST_PROXY_HEADERS") or "false").strip().lower() == "true",
            proxy_hops=_proxy_hops((env.get("PROXY_HOPS") or "1").strip()),
            client_ip_source=_client_ip_source((env.get("CLIENT_IP_SOURCE") or cls.client_ip_source).strip().lower()),
            allowed_hosts=_list(env.get("FACTORY_ALLOWED_HOSTS"), DEFAULT_HOSTS),
            allowed_origins=_list(env.get("FACTORY_ALLOWED_ORIGINS"), DEFAULT_ORIGINS),
            artifacts_dir=Path(env.get("FACTORY_ARTIFACTS_DIR") or "../artifacts"),
            anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
            openai_api_key=env.get("OPENAI_API_KEY") or None,
            anthropic_base_url=env.get("FACTORY_ANTHROPIC_BASE_URL") or cls.anthropic_base_url,
            target_repo_url=env.get("TARGET_REPO_URL", ""),
            workspace_dir=Path(env.get("WORKSPACE_DIR") or "../workspace"),
            sandbox_image=env.get("FACTORY_SANDBOX_IMAGE") or cls.sandbox_image,
            sandbox_containers=int(env.get("FACTORY_SANDBOX_CONTAINERS") or cls.sandbox_containers),
            model_timeout_seconds=float(env["FACTORY_MODEL_TIMEOUT_SECONDS"])
            if env.get("FACTORY_MODEL_TIMEOUT_SECONDS")
            else None,
            task_time_limit_minutes=float(
                env.get("FACTORY_TASK_TIME_LIMIT_MINUTES") or cls.task_time_limit_minutes
            ),
            github_app_id=env.get("GITHUB_APP_ID", ""),
            github_app_installation_id=env.get("GITHUB_APP_INSTALLATION_ID", ""),
            github_app_private_key_path=Path(env["GITHUB_APP_PRIVATE_KEY_PATH"])
            if env.get("GITHUB_APP_PRIVATE_KEY_PATH")
            else None,
            github_repo=env.get("FACTORY_GITHUB_REPO") or cls.github_repo,
            release_poll_seconds=float(env.get("FACTORY_RELEASE_POLL_SECONDS") or cls.release_poll_seconds),
            checks_timeout_minutes=float(
                env.get("FACTORY_CHECKS_TIMEOUT_MINUTES") or cls.checks_timeout_minutes
            ),
            reconcile_timeout_minutes=float(
                env.get("FACTORY_RECONCILE_TIMEOUT_MINUTES") or cls.reconcile_timeout_minutes
            ),
            pr_review_calls=int(env.get("FACTORY_PR_REVIEW_CALLS") or cls.pr_review_calls),
            service_url=env.get("FACTORY_SERVICE_URL") or cls.service_url,
            render_api_key=env.get("RENDER_API_KEY") or None,
            render_service_id=env.get("RENDER_SERVICE_ID", ""),
            prod_service_url=env.get("FACTORY_PROD_SERVICE_URL", ""),
            render_prod_service_id=env.get("RENDER_PROD_SERVICE_ID", ""),
            verify_seconds=float(env.get("FACTORY_VERIFY_SECONDS") or cls.verify_seconds),
            verify_fault=env.get("FACTORY_VERIFY_FAULT") == "1",
            external_deploy_wait_minutes=float(
                env.get("FACTORY_EXTERNAL_DEPLOY_WAIT_MINUTES") or cls.external_deploy_wait_minutes
            ),
            trusted_github_logins=_list(env.get("FACTORY_TRUSTED_GITHUB_LOGINS"), cls.trusted_github_logins),
            github_app_slug=env.get("FACTORY_GITHUB_APP_SLUG") or cls.github_app_slug,
            rework_limit=int(env.get("FACTORY_REWORK_LIMIT") or cls.rework_limit),
            owner_login=env.get("FACTORY_OWNER_LOGIN") or cls.owner_login,
            web_dist_dir=Path(env["FACTORY_WEB_DIST_DIR"]) if env.get("FACTORY_WEB_DIST_DIR") else None,
        )
