import re

import yaml

from app.branch_check import WorkspaceError
from app.config import Settings
from app.render import RenderClient, RenderError, RenderUnavailable, render_client
from app.required_checks import RequiredCheck, load_required_checks
from app.workspace import Workspace, product_repo


class ReleaseConfigError(Exception):
    pass


def service_host(url: object) -> str | None:
    if not isinstance(url, str):
        return None
    match = re.fullmatch(r"https://([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::443)?/?", url, re.IGNORECASE | re.ASCII)
    return match.group(1).lower() if match else None


def check_service(
    render: RenderClient, repo: str, host: str, id_name: str = "RENDER_SERVICE_ID", url_name: str = "FACTORY_SERVICE_URL"
) -> None:
    service = render.service()
    if not isinstance(service, dict) or service.get("id") != render.service_id:
        raise ReleaseConfigError(f"Render не подтвердил идентификатор сервиса {id_name}.")
    url = service.get("repo")
    if not isinstance(url, str) or product_repo(url) != repo or service.get("branch") != "main":
        raise ReleaseConfigError("Репозиторий или ветка сервиса Render не совпадают с main репозитория продукта.")
    details = service.get("serviceDetails")
    address = service_host(details.get("url")) if isinstance(details, dict) else None
    if not address or (address != host and not render.verified_domain(host)):
        raise ReleaseConfigError(f"Render не подтвердил адрес {url_name} для выбранного сервиса.")


def prepare_prod(settings: Settings) -> RenderClient:
    service_id, host = settings.render_prod_service_id, service_host(settings.prod_service_url)
    if not service_id and not settings.prod_service_url:
        raise ReleaseConfigError("Не заданы RENDER_PROD_SERVICE_ID и FACTORY_PROD_SERVICE_URL.")
    if not re.fullmatch(r"srv-[a-zA-Z0-9-]+", service_id) or not host:
        raise ReleaseConfigError("Проверьте RENDER_PROD_SERVICE_ID и HTTPS-адрес в FACTORY_PROD_SERVICE_URL.")
    if service_id == settings.render_service_id or host == service_host(settings.service_url):
        raise ReleaseConfigError("Сервисы stage и prod должны быть разными.")
    render = render_client(settings.render_api_key, service_id, base_url=settings.render_api_url)
    try:
        check_service(
            render, settings.github_repo.lower(), host, "RENDER_PROD_SERVICE_ID", "FACTORY_PROD_SERVICE_URL"
        )
    except (RenderError, RenderUnavailable, UnicodeError):
        render.http.close()
        raise ReleaseConfigError("Не удалось получить сведения о сервисе prod в Render.") from None
    except ReleaseConfigError:
        render.http.close()
        raise
    return render


def prepare_release(settings: Settings, workspace: Workspace) -> tuple[list[RequiredCheck], RenderClient]:
    if not settings.github_app_configured:
        raise ReleaseConfigError("Не заданы все параметры GitHub App.")
    repo = product_repo(settings.target_repo_url)
    if not repo or repo != settings.github_repo.lower() or repo != product_repo(settings.push_url):
        raise ReleaseConfigError("TARGET_REPO_URL и FACTORY_GITHUB_REPO должны указывать на один репозиторий vibe-chat-app.")
    if not settings.owner_login.strip():
        raise ReleaseConfigError("Не задан логин владельца FACTORY_OWNER_LOGIN.")
    if not settings.render_configured or not re.fullmatch(r"srv-[a-zA-Z0-9-]+", settings.render_service_id):
        raise ReleaseConfigError("Проверьте RENDER_API_KEY и RENDER_SERVICE_ID.")
    host = service_host(settings.service_url)
    if not host:
        raise ReleaseConfigError("Задайте HTTPS-адрес сервиса в FACTORY_SERVICE_URL.")
    try:
        sha = workspace.fetch_product_main()
    except (WorkspaceError, OSError, UnicodeError):
        raise ReleaseConfigError("Не удалось сверить origin с TARGET_REPO_URL или получить main продукта.") from None
    try:
        checks = load_required_checks(workspace.clone, sha)
    except (WorkspaceError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError):
        raise ReleaseConfigError("Не удалось прочитать обязательные проверки из main продукта.") from None
    render = render_client(settings.render_api_key, settings.render_service_id, base_url=settings.render_api_url)
    try:
        check_service(render, repo, host)
    except (RenderError, RenderUnavailable, UnicodeError):
        render.http.close()
        raise ReleaseConfigError("Не удалось получить сведения о сервисе Render.") from None
    except ReleaseConfigError:
        render.http.close()
        raise
    return checks, render
