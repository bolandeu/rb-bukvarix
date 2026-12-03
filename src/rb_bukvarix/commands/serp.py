from __future__ import annotations

import csv
import sys
import time
from pathlib import Path

import typer

from .. import output
from ..core import backend, ch
from ..core.errors import InvalidArguments


def read_phrases_input(source: str) -> list[str]:
    """Read phrases from a file or stdin ('-'); supports plain text lines or CSV with a 'phrase' column."""
    if source == "-":
        raw = sys.stdin.read()
        is_csv = False
    else:
        path = Path(source)
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise InvalidArguments(f"--input: cannot read {source!r}: {exc.strerror or exc}.") from None
        is_csv = path.suffix.lower() == ".csv"

    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        return []
    first_cols = [c.strip().lower() for c in next(csv.reader([lines[0]]))]
    if is_csv or (len(first_cols) > 1 and "phrase" in first_cols):
        reader = csv.DictReader(lines)
        if reader.fieldnames and "phrase" in [f.strip().lower() for f in reader.fieldnames]:
            col = next(f for f in reader.fieldnames if f.strip().lower() == "phrase")
            return [row[col].strip() for row in reader if row.get(col) and row[col].strip()]
    return [line.strip() for line in lines if line.strip()]


@output.guard
def serp(
    ctx: typer.Context,
    phrases: list[str] | None = typer.Argument(
        None, help="Одна фраза или несколько фраз для получения топа выдачи Москвы (ClickHouse)."
    ),
    input_path: str | None = typer.Option(
        None,
        "--input",
        help="Файл со списком фраз (txt по строке или CSV с колонкой phrase; '-' — stdin) для батч-выгрузки.",
    ),
    limit: int = typer.Option(11, "--limit", help="Максимальная позиция выдачи (1..11)."),
    csv_path: Path | None = typer.Option(
        None,
        "--csv",
        help="Сохранить выгрузку в CSV (phrase, position, domain — совместимо с rb-semkit cluster-serp).",
    ),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Топ выдачи Москвы по фразе или пачке фраз из ClickHouse.

    Для одной фразы возвращает позиции доменов и сводку частотности
    (freq_msk_exact, freq_world, freq_world_exact, results_count). Для
    нескольких фраз или --input делает один батч-запрос в serp_domains;
    с --csv сохраняет плоскую таблицу (phrase, position, domain), напрямую
    совместимую с `semkit read serp.csv cluster-serp`. Требует ClickHouse.

    Example: {cli} serp "растаможка авто" --limit 10 --json
    """
    all_phrases = [*(phrases or []), *(read_phrases_input(input_path) if input_path else [])]
    all_phrases = [p.strip() for p in all_phrases if p.strip()]
    if not all_phrases:
        raise InvalidArguments("No phrases given: pass them as arguments or via --input <file|->.")

    client = backend.clickhouse_client("Command 'serp' requires ClickHouse.")
    t0 = time.perf_counter()

    if len(all_phrases) == 1 and input_path is None and csv_path is None:
        data = client.serp_single(all_phrases[0], limit=limit)
        payload = {**data, "source": ch.SOURCE_NAME, "elapsed_seconds": time.perf_counter() - t0}
        output.emit_success(ctx, payload, render_human=output.human.render_serp)
        return

    rows = client.serp_batch(all_phrases, limit=limit)
    elapsed = time.perf_counter() - t0
    if csv_path:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["phrase", "position", "domain"])
            writer.writeheader()
            writer.writerows(rows)
        output.emit_success(
            ctx,
            {"phrases": len(all_phrases), "saved_to": str(csv_path), "rows": len(rows)},
            render_human=lambda d: output.human.echo(
                f"Saved {d['rows']} SERP rows for {d['phrases']} phrases to {d['saved_to']} ({elapsed:.3f}s)"
            ),
        )
        return

    payload = {
        "count": len(all_phrases),
        "rows": len(rows),
        "source": ch.SOURCE_NAME,
        "results": rows,
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_serp)
