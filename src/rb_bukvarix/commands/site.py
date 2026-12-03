from __future__ import annotations

import csv
import time
from pathlib import Path

import typer

from .. import output
from ..core import api, backend, ch
from ..core.errors import InvalidArguments

_REGION_HELP = ", ".join(f"{code} — {name}" for code, name in api.REGIONS.items())


def _domain(value: str) -> str:
    domain = value.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
    if not domain or "." not in domain:
        raise InvalidArguments(f"Not a domain: {value!r}. Pass domain.com or sub.domain.com, without a path.")
    return domain


@output.guard
def site(
    ctx: typer.Context,
    domains: list[str] = typer.Argument(
        ..., help="Домен (domain.com, sub.domain.com) или домены конкурентов через пробел."
    ),
    source: str = typer.Option(
        "auto",
        "--source",
        help="auto (ClickHouse если настроен, иначе api) | clickhouse/ch (локальная serp_by_domain) | api (веб-API Bukvarix)",
    ),
    mode: str = typer.Option(
        "union",
        "--mode",
        help="Режим объединения нескольких доменов в ClickHouse: union (все фразы) | intersect (общие для всех).",
    ),
    gap: str | None = typer.Option(
        None,
        "--gap",
        help="Gap-анализ в ClickHouse: исключить фразы, где указанный домен(ы) (через запятую) уже есть в выдаче.",
    ),
    min_pos: int | None = typer.Option(
        None,
        "--min-pos",
        help="Ограничить минимальную позицию в выдаче (только ClickHouse, например --min-pos 4 --top-pos 10).",
    ),
    top_pos: int | None = typer.Option(
        None,
        "--top-pos",
        help="Ограничить максимальную позицию в выдаче (только ClickHouse, например 10).",
    ),
    region: str = typer.Option(
        api.DEFAULT_REGION, "--region", help=f"Поисковик и регион выдачи для --source api: {_REGION_HELP}."
    ),
    limit: int = typer.Option(
        1000, "--limit", help=f"Сколько фраз выгрузить (до {api.MAX_ROWS:,} на бесплатном ключе API).".replace(",", " ")
    ),
    csv_path: Path | None = typer.Option(None, "--csv", help="Сохранить результаты в CSV вместо печати"),
    json_output: bool = output.JsonOption,
    quiet: bool = output.QuietOption,
    verbose: bool = output.VerboseOption,
) -> None:
    """Ключевые слова домена или ядро конкурентов (ClickHouse или веб-API Bukvarix).

    При настроенном ClickHouse (--source auto|clickhouse) работает мгновенно по
    таблице serp_by_domain без лимитов веб-API: поддерживает 1+ доменов,
    --mode union|intersect, --min-pos/--top-pos и gap-анализ (--gap my.ru или
    несколько доменов через запятую).

    Без ClickHouse (или с --source api) обращается к веб-API Bukvarix (нужна
    сеть, 1-10 доменов, --region меняет выдачу позиций, частоты по всему миру).

    Example: {cli} site avito.ru auto.ru drom.ru --limit 1000 --csv core.csv
    """
    names = list(dict.fromkeys(_domain(d) for d in domains))
    gap_domains = list(dict.fromkeys(_domain(d) for d in gap.split(",") if d.strip())) if gap else None
    ch_only = mode != "union" or bool(gap_domains) or min_pos is not None or top_pos is not None

    norm_source = source.strip().lower()
    if norm_source == "local":
        raise InvalidArguments("--source local (DuckDB) has no domain SERP data; use clickhouse or api.")
    if ch_only:
        resolved = backend.resolve_source(
            source,
            require_clickhouse=True,
            reason="Flags --mode intersect, --gap, --min-pos and --top-pos require ClickHouse.",
        )
    elif norm_source == "auto":
        resolved = "clickhouse" if ch.resolve_config() is not None else "api"
    else:
        resolved = backend.resolve_source(source)

    if resolved == "clickhouse":
        _site_clickhouse(
            ctx, names, mode=mode, gap=gap_domains, min_pos=min_pos, top_pos=top_pos, limit=limit, csv_path=csv_path
        )
        return

    if region not in api.REGIONS:
        raise InvalidArguments(f"Invalid --region: {region!r}. Use one of: {', '.join(api.REGIONS)}.")
    if not 1 <= limit <= api.MAX_ROWS:
        raise InvalidArguments(f"--limit must be between 1 and {api.MAX_ROWS}.")
    if len(names) > api.MAX_DOMAINS:
        raise InvalidArguments(f"At most {api.MAX_DOMAINS} domains in one report (free API key), got {len(names)}.")

    t0 = time.perf_counter()
    if len(names) == 1:
        results = api.site(names[0], region, limit)
        total_count = api.site_count(names[0], region)
    else:
        results = api.sites(names, region, limit)
        total_count = api.sites_count(names, region)
    elapsed = time.perf_counter() - t0

    if csv_path:
        _save_csv(csv_path, results)
        output.emit_success(
            ctx,
            {"domains": names, "saved_to": str(csv_path), "rows": len(results), "total_count": total_count},
            render_human=lambda d: output.human.echo(
                f"Saved {d['rows']} of {d['total_count']} rows to {d['saved_to']} ({elapsed:.3f}s)"
            ),
        )
        return

    payload = {
        "domains": names,
        "region": region,
        "freq_region": api.REGION_WORLD,
        "source": api.SOURCE,
        "results": results,
        "total_count": total_count,
        "truncated": total_count > len(results),
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_site)


def _site_clickhouse(
    ctx: typer.Context,
    names: list[str],
    *,
    mode: str,
    gap: list[str] | None,
    min_pos: int | None,
    top_pos: int | None,
    limit: int,
    csv_path: Path | None,
) -> None:
    client = backend.clickhouse_client()
    t0 = time.perf_counter()
    data = client.site(names, mode=mode, gap=gap, min_pos=min_pos, top_pos=top_pos, limit=limit)
    elapsed = time.perf_counter() - t0
    results = data["results"]
    total_count = data["total_count"]

    if csv_path:
        _save_csv(csv_path, results)
        output.emit_success(
            ctx,
            {"domains": names, "saved_to": str(csv_path), "rows": len(results), "total_count": total_count},
            render_human=lambda d: output.human.echo(
                f"Saved {d['rows']} of {d['total_count']} rows to {d['saved_to']} ({elapsed:.3f}s)"
            ),
        )
        return

    payload = {
        "domains": names,
        "mode": mode,
        "gap": gap,
        "min_pos": min_pos,
        "top_pos": top_pos,
        "region": "213",
        "source": ch.SOURCE_NAME,
        "results": results,
        "total_count": total_count,
        "truncated": total_count > len(results),
        "elapsed_seconds": elapsed,
    }
    output.emit_success(ctx, payload, render_human=output.human.render_site)


def _save_csv(csv_path: Path, results: list[dict]) -> None:
    """One column per competitor instead of the nested `positions` object."""
    rows = [
        {**{k: v for k, v in r.items() if k != "positions"}, **{f"position {d}": p for d, p in r["positions"].items()}}
        if "positions" in r
        else r
        for r in results
    ]
    fields = list(rows[0]) if rows else ["phrase", "freq_world_exact", "freq_world_broad"]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
