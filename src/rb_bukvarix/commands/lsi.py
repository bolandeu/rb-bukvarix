from __future__ import annotations

import csv
import time
from pathlib import Path

import typer

from .. import output
from ..core import backend, ch


@output.guard
def lsi(
    ctx: typer.Context,
    phrase: str = typer.Argument(..., help="Исходная фраза для извлечения LSI-лемм по выдаче."),
    min_hits: int = typer.Option(
        2, "--min-hits", help="Минимальное число общих доменов в топе для сбора связанных фраз."
    ),
    top_pos: int = typer.Option(10, "--top-pos", help="Глубина топа выдачи для поиска связанных фраз."),
    limit: int = typer.Option(30, "--limit", help="Сколько LSI-лемм или n-грамм вернуть."),
    ngram: int = typer.Option(1, "--ngram", help="Размер n-граммы >= 1 (1 — слова, 2 — биграммы, 3 — триграммы, …)."),
    include_seed: bool = typer.Option(False, "--include-seed", help="Включить в вывод леммы самой исходной фразы."),
    csv_path: Path | None = typer.Option(None, "--csv", help="Сохранить результаты в CSV вместо печати."),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Тематические LSI-слова и n-граммы (TF-IDF) по фразам с общим топом выдачи.

    Собирает фразы, делящие топ-10 с исходным запросом, лемматизирует их через
    words и взвешивает каждую лемму или n-грамму (--ngram N, где N >= 1) по
    глобальной частоте в lemma_postings (отсекает общие слова вроде
    «купить/цена» и поднимает лексику ниши). Требует ClickHouse.

    Example: {cli} lsi "растаможка авто" --ngram 2 --limit 25 --json
    """
    client = backend.clickhouse_client("Command 'lsi' requires ClickHouse.")
    t0 = time.perf_counter()
    data = client.lsi(phrase, min_hits=min_hits, top_pos=top_pos, limit=limit, ngram=ngram, include_seed=include_seed)
    elapsed = time.perf_counter() - t0
    results = data["results"]

    if csv_path:
        fields = ["lemma", "score", "phrases_count", "share", "global_docs"]
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields)
            writer.writeheader()
            writer.writerows(results)
        output.emit_success(
            ctx,
            {"phrase": data["phrase"], "saved_to": str(csv_path), "rows": len(results)},
            render_human=lambda d: output.human.echo(
                f"Saved {d['rows']} LSI lemmas to {d['saved_to']} ({elapsed:.3f}s)"
            ),
        )
        return

    payload = {
        **data,
        "source": ch.SOURCE_NAME,
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_lsi)
