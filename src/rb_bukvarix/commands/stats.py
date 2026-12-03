from __future__ import annotations

import typer

from .. import output
from ..core import backend, services
from ..core.db import stats as db_stats


@output.guard
def stats(
    ctx: typer.Context,
    source: str = typer.Option(
        "auto",
        "--source",
        help="Источник данных: auto (ClickHouse если настроен, иначе local), clickhouse/ch, local.",
    ),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Статистика базы данных: таблицы, размер, число строк.

    Поддерживает локальную DuckDB (--source local) и ClickHouse (--source clickhouse).
    В режиме auto использует ClickHouse, если он настроен, иначе локальную DuckDB.

    Example: {cli} stats --json
    """
    resolved = backend.resolve_source(source, allow_api=False)
    if resolved == "clickhouse":
        result = backend.clickhouse_client().stats()
    else:
        db_path = services.resolve_db_path()
        result = db_stats(db_path)
    output.emit_success(ctx, result, render_human=output.human.render_stats)
