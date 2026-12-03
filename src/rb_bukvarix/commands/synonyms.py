from __future__ import annotations

import csv
import time
from pathlib import Path

import typer

from .. import output
from ..core import backend, ch


@output.guard
def synonyms(
    ctx: typer.Context,
    phrase: str = typer.Argument(..., help="Исходная фраза для поиска синонимов по перекрытию выдачи."),
    min_hits: int = typer.Option(3, "--min-hits", help="Минимальное число общих доменов в топе выдачи."),
    top_pos: int = typer.Option(10, "--top-pos", help="Глубина топа выдачи для сравнения доменов."),
    limit: int = typer.Option(30, "--limit", help="Сколько синонимов вернуть."),
    csv_path: Path | None = typer.Option(None, "--csv", help="Сохранить результаты в CSV вместо печати."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Поиск синонимов и переформулировок одного интента по перекрытию доменов в выдаче.

    Берёт топ-домены по исходной фразе из serp_domains и находит в serp_by_domain
    другие фразы, которые делят с ней не меньше --min-hits доменов. Требует ClickHouse.

    Example: {cli} synonyms "растаможка авто" --min-hits 3 --limit 20 --json
    """
    client = backend.clickhouse_client("Command 'synonyms' requires ClickHouse.")
    t0 = time.perf_counter()
    data = client.synonyms(phrase, min_hits=min_hits, top_pos=top_pos, limit=limit)
    elapsed = time.perf_counter() - t0
    results = data["results"]

    if csv_path:
        fields = ["phrase", "common_domains", "overlap_ratio", "freq_msk_exact", "freq_world"]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(results)
        output.emit_success(
            ctx,
            {"phrase": data["phrase"], "saved_to": str(csv_path), "rows": len(results)},
            render_human=lambda d: output.human.echo(f"Saved {d['rows']} synonyms to {d['saved_to']} ({elapsed:.3f}s)"),
        )
        return

    payload = {
        **data,
        "source": ch.SOURCE_NAME,
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_synonyms)
