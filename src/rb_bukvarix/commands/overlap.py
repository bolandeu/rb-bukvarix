from __future__ import annotations

import time

import typer

from .. import output
from ..core import backend, ch
from ..core.errors import InvalidArguments
from .serp import read_phrases_input


@output.guard
def overlap(
    ctx: typer.Context,
    phrases: list[str] | None = typer.Argument(None, help="Две или более фраз для проверки перекрытия выдачи."),
    input_path: str | None = typer.Option(
        None, "--input", help="Файл со списком фраз (txt или CSV с колонкой phrase; '-' — stdin)."
    ),
    top_pos: int = typer.Option(10, "--top-pos", help="Глубина топа выдачи для сравнения."),
    min_overlap: float = typer.Option(
        0.0, "--min-overlap", help="Порог доли перекрытия (0.0..1.0) для фильтрации пар."
    ),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Матрица попарного перекрытия доменов выдачи между фразами (проверка единства интента).

    Интерпретация: > 0.5 — same_intent (одна страница), 0.2..0.5 — adjacent
    (смежные, перелинковка), < 0.2 — different (разные интенты). Требует ClickHouse.

    Example: {cli} overlap "растаможка авто" "калькулятор растаможки авто" --json
    """
    all_phrases = [*(phrases or []), *(read_phrases_input(input_path) if input_path else [])]
    all_phrases = [p.strip() for p in all_phrases if p.strip()]
    if len(all_phrases) < 2:
        raise InvalidArguments("Pass at least 2 phrases as arguments or via --input <file|->.")

    client = backend.clickhouse_client("Command 'overlap' requires ClickHouse.")
    t0 = time.perf_counter()
    data = client.overlap(all_phrases, top_pos=top_pos, min_overlap=min_overlap)
    payload = {
        **data,
        "source": ch.SOURCE_NAME,
        "elapsed_seconds": time.perf_counter() - t0,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_overlap)
