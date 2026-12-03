from __future__ import annotations

import csv
import time
from pathlib import Path

import typer

from .. import output
from ..core import backend, ch
from .search import read_drop_file


@output.guard
def expand(
    ctx: typer.Context,
    seed: str = typer.Argument(..., help="Стартовая фраза (сид) для расширения семантики через конкурентов."),
    top_domains: int = typer.Option(10, "--top-domains", help="Сколько якорных конкурентов взять из топа выдачи."),
    min_domain_hits: int = typer.Option(
        2, "--min-domain-hits", help="У скольких якорных доменов должна встречаться фраза."
    ),
    top_pos: int = typer.Option(10, "--top-pos", help="Глубина топа выдачи для поиска якорных доменов и фраз."),
    drop: str | None = typer.Option(
        None, "--drop", help="Слова для исключения через запятую (например 'бесплатно,скачать')."
    ),
    drop_file: Path | None = typer.Option(
        None, "--drop-file", help="Файл минус-слов (по слову на строку; объединяется с --drop)."
    ),
    exclude_domains: str | None = typer.Option(
        None, "--exclude-domains", help="Дополнительные домены для исключения из якорей через запятую."
    ),
    limit: int = typer.Option(200, "--limit", help="Сколько фраз вернуть."),
    csv_path: Path | None = typer.Option(None, "--csv", help="Сохранить результаты в CSV вместо печати."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Расширение семантики через общие фразы якорных конкурентов из выдачи.

    Берёт топ-домены по сиду (отфильтровывая энциклопедии и маркетплейсы),
    находит их общие фразы в serp_by_domain, отсекает минус-слова (--drop /
    --drop-file) и ранжирует по спросу Москвы. Требует ClickHouse.

    Example: {cli} expand "растаможка авто" --top-domains 8 --min-domain-hits 2 --limit 50 --json
    """
    client = backend.clickhouse_client("Command 'expand' requires ClickHouse.")
    drop_list = [w.strip() for w in drop.split(",") if w.strip()] if drop else []
    if drop_file:
        drop_list.extend(read_drop_file(drop_file))
    excl_list = [d.strip() for d in exclude_domains.split(",") if d.strip()] if exclude_domains else None

    t0 = time.perf_counter()
    data = client.expand(
        seed,
        top_domains=top_domains,
        min_domain_hits=min_domain_hits,
        top_pos=top_pos,
        drop_words=drop_list or None,
        exclude_domains=excl_list,
        limit=limit,
    )
    elapsed = time.perf_counter() - t0
    results = data["results"]

    if csv_path:
        fields = ["phrase", "domain_hits", "avg_position", "freq_msk_exact", "freq_world", "freq_world_exact"]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(results)
        output.emit_success(
            ctx,
            {"seed": data["seed"], "saved_to": str(csv_path), "rows": len(results)},
            render_human=lambda d: output.human.echo(
                f"Saved {d['rows']} expanded phrases to {d['saved_to']} ({elapsed:.3f}s)"
            ),
        )
        return

    payload = {
        **data,
        "source": ch.SOURCE_NAME,
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_expand)
