from __future__ import annotations

import csv
import time
from pathlib import Path

import typer

from .. import output
from ..core import backend, ch
from ..core.errors import InvalidArguments
from .serp import read_phrases_input


@output.guard
def competitors(
    ctx: typer.Context,
    query: str | None = typer.Argument(None, help="Поисковый запрос для среза фраз (если не задан --input)."),
    input_path: str | None = typer.Option(
        None, "--input", help="Файл со списком фраз (txt или CSV с колонкой phrase; '-' — stdin)."
    ),
    top: int = typer.Option(30, "--top", help="Сколько доменов-лидеров вернуть."),
    max_pos: int = typer.Option(10, "--max-pos", help="Учитывать позиции выдачи не ниже этой."),
    scope: str = typer.Option("serp", "--scope", help="Слой для подбора фраз по QUERY: serp | msk."),
    limit_phrases: int = typer.Option(500, "--limit-phrases", help="Сколько фраз взять по QUERY для анализа."),
    exclude_domains: str | None = typer.Option(
        None, "--exclude-domains", help="Исключить указанные домены из результата (через запятую)."
    ),
    csv_path: Path | None = typer.Option(None, "--csv", help="Сохранить результаты в CSV вместо печати."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Лидеры ниши (конкуренты) по срезу фраз или файлу запросов.

    Считает для каждого домена охват фраз (phrases_count, share), среднюю
    позицию (avg_position), попадания в топ-3 (top3_count) и суммарный спрос
    Москвы (total_freq_msk). Поддерживает исключение доменов через
    --exclude-domains. Требует ClickHouse.

    Example: {cli} competitors "растаможка авто" --top 20 --json
    """
    phrases = read_phrases_input(input_path) if input_path else None
    if not query and not phrases:
        raise InvalidArguments("Pass a QUERY argument or --input <file|->.")
    excl_list = [d.strip() for d in exclude_domains.split(",") if d.strip()] if exclude_domains else None

    client = backend.clickhouse_client("Command 'competitors' requires ClickHouse.")
    t0 = time.perf_counter()
    data = client.competitors(
        query=query,
        phrases=phrases,
        top=top,
        max_pos=max_pos,
        scope=scope,
        limit_phrases=limit_phrases,
        exclude_domains=excl_list,
    )
    elapsed = time.perf_counter() - t0
    results = data["results"]

    if csv_path:
        fields = ["domain", "phrases_count", "share", "avg_position", "top3_count", "total_freq_msk"]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(results)
        output.emit_success(
            ctx,
            {"phrases_analyzed": data["phrases_analyzed"], "saved_to": str(csv_path), "rows": len(results)},
            render_human=lambda d: output.human.echo(
                f"Saved {d['rows']} competitors to {d['saved_to']} ({elapsed:.3f}s)"
            ),
        )
        return

    payload = {
        "query": query,
        "max_pos": max_pos,
        **data,
        "source": ch.SOURCE_NAME,
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_competitors)
