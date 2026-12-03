"""The `doctor` command: checks of this CLI's own setup, one line per check."""

from __future__ import annotations

import typer

from .. import output
from ..core import api, ch, deps, services
from ..core.errors import CliError
from ..core.version import DEV_VERSION, installed_version, optional_module

_PACKAGE_NAME = __name__.split(".")[0]


def _db_checks() -> list[dict]:
    """Проверки db_path/db_ready для doctor — не Typer-команда, не попадает в --help."""
    db_path = services.resolve_db_path()
    ready = db_path.exists()
    return [
        {
            "name": "db_path",
            "ok": True,
            "detail": str(db_path),
        },
        {
            "name": "db_ready",
            "ok": ready,
            "detail": None
            if ready
            else f"no database at {db_path} — run '{_PACKAGE_NAME} db import-keywords <path.tsv>'",
        },
    ]


def _clickhouse_checks() -> list[dict]:
    """Проверка опционального ClickHouse-бэкенда (не ломает healthy, если ClickHouse не настроен)."""
    try:
        cfg = ch.resolve_config()
    except CliError as exc:
        return [{"name": "clickhouse", "ok": False, "detail": exc.message}]
    if cfg is None:
        return [{"name": "clickhouse", "ok": True, "detail": "not configured (optional)"}]
    client = ch.ClickHouseClient(cfg)
    try:
        alive = client.ping()
    except CliError as exc:
        return [{"name": "clickhouse", "ok": False, "detail": f"{cfg.url} ({exc.message})"}]
    return [
        {
            "name": "clickhouse",
            "ok": alive,
            "detail": f"{cfg.url} (db={cfg.db}, user={cfg.user}, via {cfg.source})",
        }
    ]


@output.guard
def doctor(
    ctx: typer.Context,
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Проверить готовность окружения, базы данных (DuckDB и ClickHouse) и внешних зависимостей.

    Внешние программы — по одной проверке `external:<имя>` на каждую из
    записей tool.rb.external в pyproject.toml (сейчас их нет). clickhouse —
    доступность опционального ClickHouse-бэкенда (не роняет healthy, если не
    настроен). api_key — откуда берётся ключ веб-API (BUKVARIX_API_KEY или
    бесплатный 'free'), без сетевого запроса и без значения ключа.

    Всегда завершается с exit 0 — сам отчёт и есть результат; `healthy`
    показывает, прошли ли все проверки.

    Example: {cli} doctor --json
    """
    checks: list[dict] = [{"name": "python", "ok": True}]
    checks.append({"name": "cli_version", "ok": True, "detail": installed_version() or DEV_VERSION})
    if project := optional_module(f"{_PACKAGE_NAME}.commands.project"):  # include_project=false drops it
        checks.extend(project.doctor_checks(ctx))

    if credentials := optional_module(f"{_PACKAGE_NAME}.credentials.health"):  # include_auth=false drops it
        checks.extend(credentials.doctor_checks())
    checks.extend(_db_checks())
    checks.extend(_clickhouse_checks())
    # --source api / site: which key is used, no network call
    checks.append({"name": "api_key", "ok": True, "detail": api.key_source()})
    checks.extend(deps.doctor_checks())  # [[tool.rb.external]] in pyproject.toml

    all_ok = all(check["ok"] for check in checks)
    output.emit_success(
        ctx,
        {"healthy": all_ok, "checks": checks},
        render_human=lambda data: output.human.render_doctor(data["checks"]),
    )
