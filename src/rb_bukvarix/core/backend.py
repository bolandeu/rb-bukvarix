"""Unified backend resolution (`auto`, `clickhouse`/`ch`, `local`, `api`)."""

from __future__ import annotations

from typing import Literal

from . import ch
from .errors import InvalidArguments

BackendKind = Literal["clickhouse", "local", "api"]
VALID_SOURCES = ("auto", "clickhouse", "ch", "local", "api")


def resolve_source(
    source: str,
    *,
    allow_api: bool = True,
    require_clickhouse: bool = False,
    reason: str | None = None,
) -> BackendKind:
    """Resolve the requested `--source` value into a concrete backend (`clickhouse`, `local`, or `api`).

    - `auto`: uses ClickHouse if configured, otherwise falls back to `local` (DuckDB)
      unless `require_clickhouse=True` (in which case raises `ClickHouseNotConfigured`).
    - `clickhouse` / `ch`: strictly ClickHouse (raises `ClickHouseNotConfigured` if unset).
    - `local`: strictly local DuckDB (rejected if `require_clickhouse=True`).
    - `api`: Bukvarix web API (rejected if `allow_api=False` or `require_clickhouse=True`).
    """
    normalized = source.strip().lower()
    if normalized not in VALID_SOURCES:
        allowed = ", ".join(s for s in VALID_SOURCES if allow_api or s != "api")
        raise InvalidArguments(f"Unknown --source {source!r}. Use one of: {allowed}.")
    if normalized == "api" and not allow_api:
        raise InvalidArguments("--source api is not supported for this command.")

    if require_clickhouse:
        if normalized in ("local", "api"):
            raise InvalidArguments(reason or f"--source {normalized} is not supported: this mode requires ClickHouse.")
        ch.require_config(reason)
        return "clickhouse"

    if normalized in ("clickhouse", "ch"):
        ch.require_config(reason)
        return "clickhouse"
    if normalized == "local":
        return "local"
    if normalized == "api":
        return "api"
    # auto
    return "clickhouse" if ch.resolve_config() is not None else "local"


def clickhouse_client(detail: str | None = None) -> ch.ClickHouseClient:
    """Build a ClickHouseClient from resolved config or raise ClickHouseNotConfigured."""
    return ch.ClickHouseClient(ch.require_config(detail))
