from __future__ import annotations

import csv
import time
from pathlib import Path

import typer

from .. import output
from ..core import api, backend, ch, services
from ..core.db import search as db_search
from ..core.db import search_smart
from ..core.errors import InvalidArguments
from .serp import read_phrases_input

_MODES = {"contains", "words", "prefix", "exact", "query", "scan"}
# rows taken from the API per search: it returns phrases shortest first, not by frequency,
# so a few hundred rows hold the phrase itself and its close variants
_API_MIN_FETCH = 200


def read_drop_file(path: Path) -> list[str]:
    """Read minus words from a text file (one per line, ignoring empty lines and # comments)."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise InvalidArguments(f"--drop-file: cannot read {str(path)!r}: {exc.strerror or exc}.") from None
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


@output.guard
def search(
    ctx: typer.Context,
    query: str | None = typer.Argument(
        None, help="Фраза; +слово — обязательное, -слово — исключить (или используйте --input)."
    ),
    input_path: str | None = typer.Option(
        None,
        "--input",
        help="Файл со списком запросов для батч-поиска (txt или CSV с колонкой phrase; '-' — stdin; только ClickHouse).",
    ),
    mode: str | None = typer.Option(
        None,
        "--mode",
        help="без флага — умный дефолт (self + похожие фразы, порядок/форма слов не важны, как в Wordstat) | contains | words | prefix | exact | query | scan",
    ),
    limit: int = typer.Option(20, "--limit", help="Сколько похожих фраз вернуть."),
    source: str = typer.Option(
        "auto",
        "--source",
        help="auto (ClickHouse если настроен, иначе local) | clickhouse/ch | local (DuckDB, Москва) | api (веб-API, весь мир)",
    ),
    scope: str = typer.Option(
        "msk",
        "--scope",
        help="Слой поиска в ClickHouse: msk (горячий слой Москвы) | serp (фразы с выдачей) | world (полная база 1.94B).",
    ),
    sort: str = typer.Option(
        "msk",
        "--sort",
        help="Сортировка в ClickHouse: msk (freq_msk_exact) | world (freq_world) | exact (freq_world_exact).",
    ),
    min_freq: int = typer.Option(0, "--min-freq", help="Минимальная частотность Москвы (только ClickHouse)."),
    min_world: int = typer.Option(0, "--min-world", help="Минимальная мировая частотность (только ClickHouse)."),
    has_serp: bool = typer.Option(False, "--has-serp", help="Только фразы с сохранённой выдачей (только ClickHouse)."),
    drop_file: Path | None = typer.Option(
        None,
        "--drop-file",
        help="Файл минус-слов (по слову на строку; фильтрация в SQL до --limit, только ClickHouse).",
    ),
    csv_path: Path | None = typer.Option(None, "--csv", help="Сохранить результаты в CSV вместо печати"),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Поиск фраз. По умолчанию: частотность самой фразы + список похожих
    фраз в глубину (порядок слов и словоформы не важны) — один вызов,
    как ввод в Wordstat.

    --source auto (по умолчанию) использует ClickHouse, если он настроен,
    иначе локальную DuckDB. Для ClickHouse доступны --scope (msk|serp|world),
    --sort (msk|world|exact), --min-freq, --min-world, --has-serp,
    --drop-file (минус-слова файлом прямо в SQL) и --input (батч-поиск по
    списку запросов с объединением и дедупликацией).

    Явный --mode (только для --source local) даёт узкий буквальный контроль:
    contains | words | prefix | exact | query | scan.

    --source api: данные веб-API Bukvarix по региону «Весь мир»
    (region "world", source "bukvarix-api"): freq_world_exact и freq_world_broad.

    Example: {cli} search "растаможка авто" --limit 10 --json
    """
    if mode is not None and mode not in _MODES:
        raise InvalidArguments(f"Invalid --mode: {mode!r}. Use {'|'.join(sorted(_MODES))}.")

    queries_list: list[str] = []
    if query and query.strip():
        queries_list.append(query.strip())
    if input_path:
        queries_list.extend(read_phrases_input(input_path))
    queries_list = list(dict.fromkeys(q for q in queries_list if q))
    if not queries_list:
        raise InvalidArguments("Pass a QUERY argument or --input <file|->.")

    drop_words = read_drop_file(drop_file) if drop_file else None
    ch_only_used = (
        scope != "msk"
        or sort != "msk"
        or min_freq > 0
        or min_world > 0
        or has_serp
        or drop_file is not None
        or input_path is not None
    )
    resolved = backend.resolve_source(
        source,
        require_clickhouse=ch_only_used,
        reason=(
            "Flags --scope world|serp, --sort world|exact, --min-freq, --min-world, "
            "--has-serp, --drop-file and --input require ClickHouse."
        ),
    )
    if resolved == "api":
        if mode is not None:
            raise InvalidArguments("--mode works only with --source local.")
        _search_api(ctx, queries_list[0], limit, csv_path)
        return
    if resolved == "clickhouse":
        if mode is not None:
            raise InvalidArguments("--mode works only with --source local.")
        if input_path is not None or len(queries_list) > 1:
            _search_clickhouse_batch(
                ctx,
                queries_list,
                limit=limit,
                scope=scope,
                sort=sort,
                min_freq=min_freq,
                min_world=min_world,
                has_serp=has_serp,
                drop_words=drop_words,
                csv_path=csv_path,
            )
            return
        _search_clickhouse(
            ctx,
            queries_list[0],
            limit,
            scope,
            sort,
            min_freq,
            min_world,
            has_serp,
            drop_words,
            csv_path,
        )
        return

    single_query = queries_list[0]
    db_path = services.resolve_db_path()
    services.require_db_ready(db_path)

    t0 = time.perf_counter()
    if mode in (None, "scan"):
        smart = search_smart(db_path, single_query, limit, force_scan=mode == "scan")
        self_result, results = smart["self"], smart["results"]
        total_count, total_freq_sum = smart["total_count"], smart["total_freq_sum"]
        engine = smart["engine"]
    else:
        self_result, results = None, db_search(db_path, single_query, mode, limit)
        total_count = total_freq_sum = engine = None
    elapsed = time.perf_counter() - t0

    if csv_path:
        _save_csv(ctx, single_query, csv_path, results, ["phrase", "freq_msk_exact"], elapsed)
        return

    payload = {"query": single_query, "mode": mode or "default", "results": results, "elapsed_seconds": elapsed}
    if mode in (None, "scan"):
        payload["self"] = self_result
        payload["total_count"] = total_count
        payload["total_freq_sum"] = total_freq_sum
        payload["engine"] = engine
    output.emit_success(ctx, payload, render_human=output.human.render_search)


def _save_csv(
    ctx: typer.Context, query: str, csv_path: Path, results: list[dict], default_fields: list[str], elapsed: float
) -> None:
    fieldnames = list(results[0].keys()) if results else default_fields
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(results)
    output.emit_success(
        ctx,
        {"query": query, "saved_to": str(csv_path), "rows": len(results)},
        render_human=lambda d: output.human.echo(f"Saved {d['rows']} rows to {d['saved_to']} ({elapsed:.3f}s)"),
    )


def _search_api(ctx: typer.Context, query: str, limit: int, csv_path: Path | None) -> None:
    if limit < 1:
        raise InvalidArguments("--limit must be at least 1.")
    t0 = time.perf_counter()
    rows = api.keywords(query, min(max(limit, _API_MIN_FETCH), api.MAX_ROWS))
    total_count = api.keywords_count(query)
    self_row = api.pick_phrase(rows, query)
    if self_row is None and api.phrase_words(query):
        self_row = api.lookup(query)
    results = sorted(rows, key=lambda r: r["freq_world_exact"] or 0, reverse=True)[:limit]
    elapsed = time.perf_counter() - t0

    if csv_path:
        _save_csv(ctx, query, csv_path, results, ["phrase", "freq_world_exact", "freq_world_broad"], elapsed)
        return

    payload = {
        "query": query,
        "mode": "default",
        "source": api.SOURCE,
        "region": api.REGION_WORLD,
        "results": results,
        "self": {**self_row, "matched_via": "exact"} if self_row else None,
        "total_count": total_count,
        "total_freq_sum": None,
        "fetched": len(rows),
        "truncated": total_count > len(rows),
        "engine": "api",
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_search)


def _search_clickhouse(
    ctx: typer.Context,
    query: str,
    limit: int,
    scope: str,
    sort: str,
    min_freq: int,
    min_world: int,
    has_serp: bool,
    drop_words: list[str] | None,
    csv_path: Path | None,
) -> None:
    client = backend.clickhouse_client()
    t0 = time.perf_counter()
    data = client.search(
        query,
        limit=limit,
        scope=scope,
        sort=sort,
        min_freq=min_freq,
        min_world=min_world,
        has_serp=has_serp,
        drop_words=drop_words,
    )
    elapsed = time.perf_counter() - t0
    results = data["results"]

    if csv_path:
        default_fields = ["phrase", "freq_msk_exact", "freq_world", "freq_world_exact"]
        _save_csv(ctx, query, csv_path, results, default_fields, elapsed)
        return

    payload = {
        "query": query,
        "mode": "default",
        "source": ch.SOURCE_NAME,
        "scope": scope,
        "sort": sort,
        "results": results,
        "self": data["self"],
        "total_count": data["total_count"],
        "total_freq_sum": data["total_freq_sum"],
        "engine": data["engine"],
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_search)


def _search_clickhouse_batch(
    ctx: typer.Context,
    queries: list[str],
    *,
    limit: int,
    scope: str,
    sort: str,
    min_freq: int,
    min_world: int,
    has_serp: bool,
    drop_words: list[str] | None,
    csv_path: Path | None,
) -> None:
    client = backend.clickhouse_client()
    t0 = time.perf_counter()
    merged: dict[str, dict] = {}
    engine = "clickhouse-postings"
    for q in queries:
        data = client.search(
            q,
            limit=limit,
            scope=scope,
            sort=sort,
            min_freq=min_freq,
            min_world=min_world,
            has_serp=has_serp,
            drop_words=drop_words,
        )
        engine = data["engine"]
        for row in data["results"]:
            merged.setdefault(row["phrase"], row)

    sort_key = {
        "msk": lambda r: (r["freq_msk_exact"], r["freq_world"]),
        "world": lambda r: (r["freq_world"], r["freq_msk_exact"]),
        "exact": lambda r: (r["freq_world_exact"], r["freq_msk_exact"]),
    }[sort]
    all_rows = sorted(merged.values(), key=sort_key, reverse=True)
    results = all_rows[:limit]
    total_freq_sum = sum(r["freq_msk_exact"] for r in all_rows)
    elapsed = time.perf_counter() - t0
    label = "; ".join(queries[:3]) + (" ..." if len(queries) > 3 else "")

    if csv_path:
        default_fields = ["phrase", "freq_msk_exact", "freq_world", "freq_world_exact"]
        _save_csv(ctx, label, csv_path, results, default_fields, elapsed)
        return

    payload = {
        "query": label,
        "queries": queries,
        "mode": "default",
        "source": ch.SOURCE_NAME,
        "scope": scope,
        "sort": sort,
        "results": results,
        "self": None,
        "total_count": len(all_rows),
        "total_freq_sum": total_freq_sum,
        "engine": engine,
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_search)
