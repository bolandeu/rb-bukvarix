"""Human-readable output (messages, key-value lists, the doctor report), kept apart from the JSON output."""

from __future__ import annotations

from rich.console import Console
from rich.markup import escape

# Data goes to stdout; errors and diagnostics go to stderr, so
# `<cli> status > out.txt` never captures an "Error: ..." line as data.
console = Console()
err_console = Console(stderr=True)


def echo(message: str) -> None:
    """Print plain text. Escaped: rich would otherwise treat `[...]` in data as markup and drop it."""
    console.print(escape(message))


def echo_markup(message: str) -> None:
    """Print rich markup (`[green]✓[/green]`); escape() any data you put inside it."""
    console.print(message)


def key_values(title: str, pairs: dict) -> None:
    console.print(f"[bold]{escape(title)}[/bold]")
    for key, value in pairs.items():
        console.print(f"  {escape(str(key))}: {escape(str(value))}")


def render_doctor(checks: list[dict]) -> None:
    for check in checks:
        mark = "[green]✓[/green]" if check["ok"] else "[red]✗[/red]"
        detail = f" ({check['detail']})" if check.get("detail") else ""
        console.print(f"{mark} {escape(check['name'] + detail)}")


def _freq(row: dict) -> str:
    """Frequency display for ClickHouse (msk + world), local DuckDB (msk), or API (world exact / broad)."""
    if "freq_msk_exact" in row and "freq_world" in row:
        return f"{row['freq_msk_exact']}\t{row['freq_world']}\t{row['freq_world_exact']}"
    if "freq_world_exact" in row:
        return f"{row['freq_world_exact']}\t{row['freq_world_broad']}"
    return str(row["freq_msk_exact"])


def render_search(data: dict) -> None:
    self_result = data.get("self")
    results = data["results"]
    smart = data["mode"] in ("default", "scan")
    if data.get("source") == "bukvarix-api":
        console.print("[dim]весь мир (API): фраза, точная, широкая[/dim]")
    if smart and self_result:
        console.print(f"[bold]{self_result['phrase']}: {_freq(self_result)}[/bold]")
    for r in results:
        console.print(f"{r['phrase']}\t{_freq(r)}")
    total_count = data.get("total_count")
    if smart and total_count is not None:
        if total_count > len(results):
            console.print(
                f"[dim]... показано {len(results)} из {total_count}, задайте --limit {total_count} чтобы увидеть все[/dim]"
            )
        if data["total_freq_sum"] is not None:
            console.print(f"[dim]сумма по всем {total_count} похожим: {data['total_freq_sum']}[/dim]")
    engine = f", engine: {data['engine']}" if data.get("engine") else ""
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s{engine})[/dim]")


def render_freq(data: dict) -> None:
    for r in data["results"]:
        if r["phrase"] is None:
            console.print(f"[yellow]not found:[/yellow] {r['query']}")
            continue
        via = r["matched_via"]
        suffix = f" [dim]({via})[/dim]" if via != "exact" else ""
        console.print(f"{r['phrase']}: {_freq(r)}{suffix}")
    date = data["data_date"] or ("живые данные" if data["source"] == "bukvarix-api" else "дата данных неизвестна")
    console.print(f"[dim]({data['source']}, регион {data['region']}, {date}; {data['elapsed_seconds']:.3f}s)[/dim]")


def render_site(data: dict) -> None:
    domains = data["domains"]
    is_ch = data.get("source") == "clickhouse"
    if is_ch:
        head = "фраза, мск, мир, позиция" if len(domains) == 1 else "фраза, мск, мир, доменов, позиции"
        console.print(f"[dim]{', '.join(domains)}; ClickHouse (Москва): {head}[/dim]")
    else:
        head = "фраза, точная, широкая, позиция" if len(domains) == 1 else "фраза, точная, широкая, доменов, позиции"
        console.print(f"[dim]{', '.join(domains)}; регион {data['region']}; весь мир (API): {head}[/dim]")
    for r in data["results"]:
        if len(domains) == 1:
            tail = r["position"]
        else:
            tail = f"{r['domains_found']}\t" + " ".join(f"{p if p else '-'}" for p in r["positions"].values())
        if is_ch:
            console.print(f"{r['phrase']}\t{r['freq_msk_exact']}\t{r['freq_world']}\t{tail}")
        else:
            console.print(f"{r['phrase']}\t{r['freq_world_exact']}\t{r['freq_world_broad']}\t{tail}")
    if data["total_count"] > len(data["results"]):
        console.print(f"[dim]... показано {len(data['results'])} из {data['total_count']}, задайте --limit[/dim]")
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s)[/dim]")


def render_stats(data: dict) -> None:
    if data.get("source") == "clickhouse":
        console.print(f"ClickHouse: {escape(data['url'])} (db={escape(data['database'])})")
        console.print(f"Total size: {data['total_bytes'] / (1024**3):.2f} GiB")
        if data.get("schema_version"):
            console.print(f"Schema version: {escape(str(data['schema_version']))}")
        if data.get("data_date"):
            console.print(f"Data date: {escape(str(data['data_date']))}")
        for tbl in data["tables"]:
            size_gib = tbl["bytes"] / (1024**3)
            console.print(
                f"  {escape(tbl['name'])} ({escape(tbl['engine'])}): {tbl['rows']:,} rows, {size_gib:.2f} GiB"
            )
        return
    console.print(f"DB path: {data['db_path']}")
    console.print(f"DB size: {data['db_size_bytes'] / 1e9:.2f} GB")
    console.print(f"Tables: {', '.join(data['tables']) or '(none)'}")
    console.print(f"keywords rows: {data['keywords_rows']:,}")


def render_serp(data: dict) -> None:
    if "serp" in data:
        console.print(
            f"[bold]{escape(data['phrase'])}[/bold] "
            f"[dim](мск: {data['freq_msk_exact']}, мир: {data['freq_world']}, "
            f"точн: {data['freq_world_exact']}, док: {data['results_count']})[/dim]"
        )
        for item in data["serp"]:
            console.print(f"  {item['position']:>2}. {escape(item['domain'])}")
    else:
        for row in data["results"]:
            console.print(f"{escape(row['phrase'])}\t{row['position']}\t{escape(row['domain'])}")
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s, clickhouse)[/dim]")


def render_synonyms(data: dict) -> None:
    console.print(f"[bold]{escape(data['phrase'])}[/bold] [dim](seed domains: {len(data['seed_domains'])})[/dim]")
    for r in data["results"]:
        console.print(
            f"{escape(r['phrase'])}\t{r['common_domains']}\t{r['overlap_ratio']:.2f}\t{r['freq_msk_exact']}\t{r['freq_world']}"
        )
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s, clickhouse)[/dim]")


def render_competitors(data: dict) -> None:
    console.print(f"[dim]phrases analyzed: {data['phrases_analyzed']} (top-{data['max_pos']})[/dim]")
    for r in data["results"]:
        console.print(
            f"{escape(r['domain'])}\t{r['phrases_count']}\t{r['share'] * 100:.1f}%\t"
            f"pos {r['avg_position']:.1f}\ttop3 {r['top3_count']}\tmsk {r['total_freq_msk']}"
        )
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s, clickhouse)[/dim]")


def render_overlap(data: dict) -> None:
    for p in data["pairs"]:
        console.print(
            f"{escape(p['phrase_a'])} <-> {escape(p['phrase_b'])}\t"
            f"{p['common_domains']}\t{p['overlap_ratio']:.2f}\t{escape('[' + p['verdict'] + ']')}"
        )
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s, clickhouse)[/dim]")


def render_expand(data: dict) -> None:
    anchors = ", ".join(data["anchor_domains"][:5])
    console.print(f"[bold]{escape(data['seed'])}[/bold] [dim](anchors: {escape(anchors)})[/dim]")
    for r in data["results"]:
        console.print(
            f"{escape(r['phrase'])}\thits {r['domain_hits']}\tpos {r['avg_position']:.1f}\t"
            f"{r['freq_msk_exact']}\t{r['freq_world']}"
        )
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s, clickhouse)[/dim]")


def render_lsi(data: dict) -> None:
    console.print(f"[bold]{escape(data['phrase'])}[/bold] [dim](phrases analyzed: {data['phrases_analyzed']})[/dim]")
    for r in data["results"]:
        console.print(
            f"{escape(r['lemma'])}\tscore {r['score']:.3f}\t"
            f"{r['phrases_count']} ({r['share'] * 100:.0f}%)\tglobal {r['global_docs']:,}"
        )
    console.print(f"[dim]({data['elapsed_seconds']:.3f}s, clickhouse)[/dim]")
