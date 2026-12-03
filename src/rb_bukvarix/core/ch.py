"""HTTP client and configuration resolver for the optional ClickHouse backend.

Uses only the standard library (`urllib.request`) with `ProxyHandler({})` so
private/VPN ClickHouse endpoints (localhost, LAN, Tailscale) are never routed
through an ambient system HTTP proxy. Credentials are passed via HTTP headers
(`X-ClickHouse-User`, `X-ClickHouse-Key`), never in URLs or logs.
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from rb_credentials import Store

from . import services
from .errors import ClickHouseAuthError, ClickHouseNotConfigured, ClickHouseUnreachable, InvalidArguments
from .normalize import STOPWORDS
from .query_syntax import parse_query

DEFAULT_EXPAND_EXCLUDE_DOMAINS: tuple[str, ...] = (
    "ru.wikipedia.org",
    "wikipedia.org",
    "dzen.ru",
    "youtube.com",
    "rutube.ru",
    "vk.com",
    "ok.ru",
    "t.me",
    "yandex.ru",
    "market.yandex.ru",
    "uslugi.yandex.ru",
    "ozon.ru",
    "wildberries.ru",
    "avito.ru",
    "2gis.ru",
    "otzovik.com",
    "irecommend.ru",
    "mail.ru",
    "otvet.mail.ru",
)

_STOPWORDS_SET = frozenset(STOPWORDS)
_SORT_CLAUSES = {
    "msk": "freq_msk_exact DESC, freq_world DESC",
    "world": "freq_world DESC, freq_msk_exact DESC",
    "exact": "freq_world_exact DESC, freq_msk_exact DESC",
}

ENV_URL = "BUKVARIX_CH_URL"
ENV_DB = "BUKVARIX_CH_DB"
ENV_USER = "BUKVARIX_CH_USER"
ENV_PASSWORD = "BUKVARIX_CH_PASSWORD"  # noqa: S105 — env var name, not a secret
ENV_TIMEOUT = "BUKVARIX_CH_TIMEOUT"

DEFAULT_DB = "sem"
DEFAULT_USER = "bukvarix"
DEFAULT_TIMEOUT = 30.0
SOURCE_NAME = "clickhouse"

_STORE = Store("bukvarix")
_PROVIDER = "clickhouse"
_LEGACY_PASSWORD = {"password": ENV_PASSWORD}


@dataclass(frozen=True)
class ClickHouseConfig:
    """Resolved ClickHouse connection settings (password is never logged or serialized)."""

    url: str
    db: str
    user: str
    password: str
    timeout: float
    source: str  # "env" or "config"


def validate_url(url: str) -> str:
    """Ensure the ClickHouse URL uses http:// or https:// and strip trailing slash."""
    cleaned = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise InvalidArguments(f"ClickHouse URL must start with http:// or https:// and include a host, got {url!r}.")
    return cleaned


def _resolve_password() -> str:
    env_pw = os.environ.get(ENV_PASSWORD)
    if env_pw is not None:
        return env_pw
    credential = _STORE.get(_PROVIDER, env_fields=["password"], legacy_env=_LEGACY_PASSWORD)
    return (credential or {}).get("password") or ""


def _resolve_timeout() -> float:
    raw = os.environ.get(ENV_TIMEOUT)
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        raise InvalidArguments(f"{ENV_TIMEOUT} must be a positive number, got {raw!r}.") from None
    if value <= 0:
        raise InvalidArguments(f"{ENV_TIMEOUT} must be a positive number, got {raw!r}.")
    return value


def resolve_config() -> ClickHouseConfig | None:
    """Resolve ClickHouse config from env vars (priority) or user config file; None if not configured."""
    cfg = services.get_user_clickhouse_config() or {}
    env_url = os.environ.get(ENV_URL)
    raw_url = env_url or cfg.get("url")
    if not raw_url:
        return None
    url = validate_url(raw_url)
    db = os.environ.get(ENV_DB) or cfg.get("db") or DEFAULT_DB
    user = os.environ.get(ENV_USER) or cfg.get("user") or DEFAULT_USER
    return ClickHouseConfig(
        url=url,
        db=db,
        user=user,
        password=_resolve_password(),
        timeout=_resolve_timeout(),
        source="env" if env_url else "config",
    )


def require_config(detail: str | None = None) -> ClickHouseConfig:
    """Return resolved ClickHouseConfig or raise ClickHouseNotConfigured."""
    cfg = resolve_config()
    if cfg is None:
        raise ClickHouseNotConfigured(detail)
    return cfg


_BATCH_CHUNK_SIZE = 200
_WORD_RE = re.compile(r"[a-zа-яё0-9]+")
_APPROX_ACTIVE_CORPUS = 178_000_000


def _chunks(items: list[str], size: int = _BATCH_CHUNK_SIZE) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _escape_ch_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _encode_param(value: Any) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        items = [_escape_ch_string(v) if isinstance(v, str) else str(v) for v in value]
        return "[" + ",".join(items) + "]"
    return str(value)


class ClickHouseClient:
    """Lightweight ClickHouse HTTP client with parameterized queries and proxy bypass."""

    def __init__(self, config: ClickHouseConfig) -> None:
        self.config = config
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _headers(self) -> dict[str, str]:
        headers = {
            "X-ClickHouse-User": self.config.user,
            "Content-Type": "text/plain; charset=utf-8",
        }
        if self.config.password:
            headers["X-ClickHouse-Key"] = self.config.password
        return headers

    def ping(self) -> bool:
        """Check ClickHouse server liveness via GET /ping."""
        req = urllib.request.Request(f"{self.config.url}/ping", method="GET")  # noqa: S310 — scheme validated
        try:
            with self._opener.open(req, timeout=min(self.config.timeout, 5.0)) as resp:
                body = resp.read().decode("utf-8", errors="replace").strip()
                return body.startswith("Ok")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ClickHouseAuthError() from None
            raise ClickHouseUnreachable(exc.reason or str(exc), status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            raise ClickHouseUnreachable(str(reason)) from None

    def query_rows(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute a read query with ClickHouse HTTP parameters and return parsed JSONEachRow dicts."""
        query_params: dict[str, str] = {
            "database": self.config.db,
            "default_format": "JSONEachRow",
        }
        if params:
            for key, value in params.items():
                query_params[f"param_{key}"] = _encode_param(value)
        url = f"{self.config.url}/?{urllib.parse.urlencode(query_params)}"
        req = urllib.request.Request(  # noqa: S310 — scheme validated by validate_url
            url,
            data=sql.encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.config.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ClickHouseAuthError() from None
            body = exc.read().decode("utf-8", errors="replace").strip()
            detail = body.splitlines()[0] if body else (exc.reason or str(exc))
            raise ClickHouseUnreachable(detail, status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None) or str(exc)
            raise ClickHouseUnreachable(str(reason)) from None

        rows: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
        return rows

    def stats(self) -> dict[str, Any]:
        """Return database tables, row counts, byte sizes, and metadata from ClickHouse."""
        table_rows = self.query_rows(
            """
            SELECT
                name,
                engine,
                toUInt64(coalesce(total_rows, 0)) AS total_rows,
                toUInt64(coalesce(total_bytes, 0)) AS total_bytes
            FROM system.tables
            WHERE database = currentDatabase()
            ORDER BY total_bytes DESC, name ASC
            """
        )
        tables = [
            {
                "name": str(r["name"]),
                "engine": str(r["engine"]),
                "rows": int(r["total_rows"]),
                "bytes": int(r["total_bytes"]),
            }
            for r in table_rows
        ]
        total_bytes = sum(int(t["bytes"]) for t in tables)
        table_names = {t["name"] for t in tables}

        meta: dict[str, str] = {}
        if "dataset_meta" in table_names:
            meta_rows = self.query_rows("SELECT key, argMax(value, updated_at) AS value FROM dataset_meta GROUP BY key")
            meta = {str(r["key"]): str(r["value"]) for r in meta_rows}

        return {
            "source": SOURCE_NAME,
            "url": self.config.url,
            "database": self.config.db,
            "total_bytes": total_bytes,
            "tables": tables,
            "schema_version": meta.get("schema_version"),
            "data_date": meta.get("data_date"),
        }

    def data_date(self) -> str | None:
        """Read `data_date` from `dataset_meta` if the table and key exist."""
        tables = self.query_rows(
            "SELECT name FROM system.tables WHERE database = currentDatabase() AND name = 'dataset_meta'"
        )
        if not tables:
            return None
        rows = self.query_rows(
            "SELECT argMax(value, updated_at) AS value FROM dataset_meta WHERE key = 'data_date' HAVING count() > 0"
        )
        return str(rows[0]["value"]) if rows and rows[0].get("value") else None

    def lemmatize_words(self, words: list[str]) -> dict[str, str]:
        """Resolve words to ClickHouse `words` table lemmas (identity fallback for unknown words)."""
        unique = list(dict.fromkeys(w.lower() for w in words if w))
        if not unique:
            return {}
        rows = self.query_rows(
            "SELECT word, lemma FROM words WHERE word IN {words:Array(String)}",
            {"words": unique},
        )
        mapping = {str(r["word"]): str(r["lemma"]) for r in rows}
        return {w: mapping.get(w, w) for w in unique}

    def freq_batch(self, phrases: list[str]) -> dict[str, dict[str, Any] | None]:
        """Look up exact Moscow + world frequencies and SERP metadata for a batch of phrases."""
        norm_map = {q: " ".join(q.strip().lower().split()) for q in phrases}
        unique_norms = list(dict.fromkeys(v for v in norm_map.values() if v))
        if not unique_norms:
            return {q: None for q in phrases}

        phrase_rows: list[dict[str, Any]] = []
        serp_rows: list[dict[str, Any]] = []
        for chunk in _chunks(unique_norms):
            phrase_rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, freq_msk_exact, freq_world, freq_world_exact
                    FROM phrases
                    WHERE phrase IN {phrases:Array(String)}
                    """,
                    {"phrases": chunk},
                )
            )
            serp_rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, results
                    FROM serp
                    WHERE phrase IN {phrases:Array(String)}
                    """,
                    {"phrases": chunk},
                )
            )
        serp_by_phrase = {str(r["phrase"]): int(r["results"]) for r in serp_rows}
        by_phrase: dict[str, dict[str, Any]] = {}
        for r in phrase_rows:
            p = str(r["phrase"])
            has_serp = p in serp_by_phrase
            by_phrase[p] = {
                "phrase": p,
                "freq_msk_exact": int(r["freq_msk_exact"]),
                "freq_world": int(r["freq_world"]),
                "freq_world_exact": int(r["freq_world_exact"]),
                "has_serp": has_serp,
                "results": serp_by_phrase.get(p, 0),
                "matched_via": "exact",
            }
        return {q: by_phrase.get(norm_map[q]) for q in phrases}

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        scope: str = "msk",
        sort: str = "msk",
        min_freq: int = 0,
        min_world: int = 0,
        has_serp: bool = False,
        drop_words: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search phrases in ClickHouse (`msk`/`serp` hot layer via lemma_postings, or `world` via tokenbf_v1)."""
        if scope not in ("msk", "serp", "world"):
            raise InvalidArguments(f"Invalid --scope: {scope!r}. Use msk|serp|world.")
        if sort not in _SORT_CLAUSES:
            raise InvalidArguments(f"Invalid --sort: {sort!r}. Use msk|world|exact.")
        if limit < 1:
            raise InvalidArguments("--limit must be at least 1.")

        parsed = parse_query(query)
        forced_set = set(parsed.forced)
        req_words = [w for w in parsed.required if w in forced_set or w not in _STOPWORDS_SET]
        if not req_words:
            req_words = list(parsed.required)
        if not req_words:
            raise InvalidArguments("Query must contain at least one search word.")

        extra_drops = [w.strip().lower() for w in (drop_words or []) if w.strip()]
        excl_words = list(dict.fromkeys([*parsed.excluded, *extra_drops]))

        self_result: dict[str, Any] | None = None
        if not parsed.excluded:
            clean_self = " ".join(parsed.required)
            self_result = self.freq_batch([clean_self]).get(clean_self)

        if scope == "world":
            return self._search_world(
                req_words=req_words,
                excl_words=excl_words,
                limit=limit,
                sort=sort,
                min_freq=min_freq,
                min_world=min_world,
                self_result=self_result,
            )
        return self._search_active(
            req_words=req_words,
            excl_words=excl_words,
            limit=limit,
            scope=scope,
            sort=sort,
            min_freq=min_freq,
            min_world=min_world,
            has_serp=has_serp or scope == "serp",
            self_result=self_result,
        )

    def _search_active(
        self,
        *,
        req_words: list[str],
        excl_words: list[str],
        limit: int,
        scope: str,
        sort: str,
        min_freq: int,
        min_world: int,
        has_serp: bool,
        self_result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        lemma_map = self.lemmatize_words([*req_words, *excl_words])
        req_lemmas = list(dict.fromkeys(lemma_map[w] for w in req_words))
        excl_lemmas = list(dict.fromkeys(lemma_map[w] for w in excl_words))

        where_parts = [
            "phrase_id IN (SELECT phrase_id FROM lemma_postings "
            "WHERE lemma IN {req_lemmas:Array(String)} GROUP BY phrase_id HAVING count() = {req_cnt:UInt32})"
        ]
        params: dict[str, Any] = {
            "req_lemmas": req_lemmas,
            "req_cnt": len(req_lemmas),
            "limit": limit,
        }
        if excl_lemmas:
            where_parts.append(
                "phrase_id NOT IN (SELECT phrase_id FROM lemma_postings WHERE lemma IN {excl_lemmas:Array(String)})"
            )
            params["excl_lemmas"] = excl_lemmas
        if has_serp:
            where_parts.append("has_serp = 1")
        elif scope == "msk":
            where_parts.append("freq_msk_exact > 0")
        if min_freq > 0:
            where_parts.append("freq_msk_exact >= {min_freq:UInt32}")
            params["min_freq"] = min_freq
        if min_world > 0:
            where_parts.append("freq_world >= {min_world:UInt32}")
            params["min_world"] = min_world

        where_sql = " AND ".join(where_parts)
        order_sql = _SORT_CLAUSES[sort]

        rows = self.query_rows(
            f"SELECT phrase, freq_msk_exact, freq_world, freq_world_exact, has_serp, results "  # noqa: S608
            f"FROM phrases_active WHERE {where_sql} ORDER BY {order_sql} LIMIT {{limit:UInt32}}",
            params,
        )
        totals = self.query_rows(
            f"SELECT count() AS total_count, sum(toUInt64(freq_msk_exact)) AS total_freq_sum "  # noqa: S608
            f"FROM phrases_active WHERE {where_sql}",
            params,
        )
        total_count = int(totals[0]["total_count"]) if totals else 0
        total_freq_sum = int(totals[0]["total_freq_sum"]) if totals else 0

        results = [
            {
                "phrase": str(r["phrase"]),
                "freq_msk_exact": int(r["freq_msk_exact"]),
                "freq_world": int(r["freq_world"]),
                "freq_world_exact": int(r["freq_world_exact"]),
                "has_serp": bool(int(r["has_serp"])),
                "results": int(r["results"]),
            }
            for r in rows
        ]
        return {
            "self": self_result,
            "results": results,
            "total_count": total_count,
            "total_freq_sum": total_freq_sum,
            "engine": "clickhouse-postings",
        }

    def _search_world(
        self,
        *,
        req_words: list[str],
        excl_words: list[str],
        limit: int,
        sort: str,
        min_freq: int,
        min_world: int,
        self_result: dict[str, Any] | None,
    ) -> dict[str, Any]:
        where_parts: list[str] = []
        params: dict[str, Any] = {"limit": limit}
        for i, word in enumerate(req_words):
            key = f"tok_{i}"
            where_parts.append(f"hasToken(phrase, {{{key}:String}})")
            params[key] = word
        for i, word in enumerate(excl_words):
            key = f"excl_{i}"
            where_parts.append(f"NOT hasToken(phrase, {{{key}:String}})")
            params[key] = word
        if min_freq > 0:
            where_parts.append("freq_msk_exact >= {min_freq:UInt32}")
            params["min_freq"] = min_freq
        if min_world > 0:
            where_parts.append("freq_world >= {min_world:UInt32}")
            params["min_world"] = min_world

        where_sql = " AND ".join(where_parts)
        order_sql = _SORT_CLAUSES[sort]

        rows = self.query_rows(
            f"SELECT phrase, freq_msk_exact, freq_world, freq_world_exact "  # noqa: S608
            f"FROM phrases WHERE {where_sql} ORDER BY {order_sql} LIMIT {{limit:UInt32}}",
            params,
        )
        totals = self.query_rows(
            f"SELECT count() AS total_count, sum(toUInt64(freq_msk_exact)) AS total_freq_sum "  # noqa: S608
            f"FROM phrases WHERE {where_sql}",
            params,
        )
        total_count = int(totals[0]["total_count"]) if totals else 0
        total_freq_sum = int(totals[0]["total_freq_sum"]) if totals else 0

        results = [
            {
                "phrase": str(r["phrase"]),
                "freq_msk_exact": int(r["freq_msk_exact"]),
                "freq_world": int(r["freq_world"]),
                "freq_world_exact": int(r["freq_world_exact"]),
            }
            for r in rows
        ]
        return {
            "self": self_result,
            "results": results,
            "total_count": total_count,
            "total_freq_sum": total_freq_sum,
            "engine": "clickhouse-world",
        }

    def site(
        self,
        domains: list[str],
        *,
        mode: str = "union",
        gap: str | list[str] | None = None,
        min_pos: int | None = None,
        top_pos: int | None = None,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """Query domain keywords, multi-domain union/intersect, or competitor gap from `serp_by_domain`."""
        if mode not in ("union", "intersect"):
            raise InvalidArguments(f"Invalid --mode: {mode!r}. Use union|intersect.")
        if min_pos is not None and min_pos < 1:
            raise InvalidArguments("--min-pos must be at least 1.")
        if top_pos is not None and top_pos < 1:
            raise InvalidArguments("--top-pos must be at least 1.")
        if min_pos is not None and top_pos is not None and min_pos > top_pos:
            raise InvalidArguments(f"--min-pos ({min_pos}) cannot be greater than --top-pos ({top_pos}).")
        if limit < 1:
            raise InvalidArguments("--limit must be at least 1.")

        params: dict[str, Any] = {
            "domains": domains,
            "n_domains": len(domains),
            "limit": limit,
        }
        pos_filter = ""
        if min_pos is not None:
            pos_filter += " AND position >= {min_pos:UInt8}"
            params["min_pos"] = min_pos
        if top_pos is not None:
            pos_filter += " AND position <= {top_pos:UInt8}"
            params["top_pos"] = top_pos

        gap_list = [gap] if isinstance(gap, str) else list(gap or [])
        gap_filter = ""
        if gap_list:
            gap_pos = " AND position <= {top_pos:UInt8}" if top_pos is not None else ""
            gap_filter = f" AND phrase NOT IN (SELECT phrase FROM serp_by_domain WHERE domain IN {{gap_domains:Array(String)}}{gap_pos})"  # noqa: S608
            params["gap_domains"] = gap_list

        having_sql = " HAVING domains_found = {n_domains:UInt32}" if (mode == "intersect" and len(domains) > 1) else ""

        if len(domains) == 1:
            cte_sql = (
                f"SELECT phrase, min(position) AS position FROM serp_by_domain "  # noqa: S608
                f"WHERE domain = {{d0:String}}{pos_filter}{gap_filter} GROUP BY phrase"
            )
            params["d0"] = domains[0]
            select_cols = "m.phrase AS phrase, m.position AS position"
        else:
            cte_sql = (
                f"SELECT phrase, countDistinct(domain) AS domains_found, "  # noqa: S608
                f"round(avg(position), 2) AS avg_position, "
                f"groupArray((domain, position)) AS domain_positions "
                f"FROM serp_by_domain "
                f"WHERE domain IN {{domains:Array(String)}}{pos_filter}{gap_filter} "
                f"GROUP BY phrase{having_sql}"
            )
            select_cols = (
                "m.phrase AS phrase, m.domains_found AS domains_found, "
                "m.avg_position AS avg_position, m.domain_positions AS domain_positions"
            )

        count_rows = self.query_rows(
            f"WITH matched AS ({cte_sql}) SELECT count() AS total_count FROM matched",  # noqa: S608
            params,
        )
        total_count = int(count_rows[0]["total_count"]) if count_rows else 0

        data_rows = self.query_rows(
            f"WITH matched AS ({cte_sql}) "  # noqa: S608
            f"SELECT {select_cols}, "
            f"p.freq_msk_exact AS freq_msk_exact, "
            f"p.freq_world AS freq_world, "
            f"p.freq_world_exact AS freq_world_exact "
            f"FROM matched AS m "
            f"LEFT JOIN ("
            f"  SELECT phrase, freq_msk_exact, freq_world, freq_world_exact "
            f"  FROM phrases WHERE phrase IN (SELECT phrase FROM matched)"
            f") AS p ON m.phrase = p.phrase "
            f"ORDER BY p.freq_msk_exact DESC, p.freq_world DESC "
            f"LIMIT {{limit:UInt32}}",
            params,
        )

        results: list[dict[str, Any]] = []
        for r in data_rows:
            item: dict[str, Any] = {
                "phrase": str(r["phrase"]),
                "freq_msk_exact": int(r["freq_msk_exact"]),
                "freq_world": int(r["freq_world"]),
                "freq_world_exact": int(r["freq_world_exact"]),
            }
            if len(domains) == 1:
                item["position"] = int(r["position"])
            else:
                pos_map: dict[str, int | None] = {d: None for d in domains}
                for pair in r.get("domain_positions") or []:
                    d_name, d_pos = str(pair[0]), int(pair[1])
                    prev = pos_map.get(d_name)
                    if prev is None or d_pos < prev:
                        pos_map[d_name] = d_pos
                item["domains_found"] = int(r["domains_found"])
                item["avg_position"] = float(r["avg_position"])
                item["positions"] = pos_map
            results.append(item)

        return {"results": results, "total_count": total_count}

    def serp_single(self, phrase: str, *, limit: int = 11) -> dict[str, Any]:
        """Fetch top Moscow SERP domains and frequency summary for one phrase."""
        if limit < 1:
            raise InvalidArguments("--limit must be at least 1.")
        norm = " ".join(phrase.strip().lower().split())
        if not norm:
            raise InvalidArguments("Phrase cannot be empty.")
        serp_rows = self.query_rows(
            """
            SELECT position, domain
            FROM serp_domains
            WHERE phrase = {phrase:String} AND position <= {limit:UInt8}
            ORDER BY position ASC
            """,
            {"phrase": norm, "limit": limit},
        )
        summary = self.freq_batch([norm]).get(norm)
        return {
            "phrase": norm,
            "freq_msk_exact": summary["freq_msk_exact"] if summary else 0,
            "freq_world": summary["freq_world"] if summary else 0,
            "freq_world_exact": summary["freq_world_exact"] if summary else 0,
            "results_count": summary["results"] if summary else 0,
            "serp": [{"position": int(r["position"]), "domain": str(r["domain"])} for r in serp_rows],
        }

    def serp_batch(self, phrases: list[str], *, limit: int = 11) -> list[dict[str, Any]]:
        """Fetch top Moscow SERP rows (phrase, position, domain) for a batch of phrases."""
        if limit < 1:
            raise InvalidArguments("--limit must be at least 1.")
        unique_norms = list(dict.fromkeys(" ".join(p.strip().lower().split()) for p in phrases if p.strip()))
        if not unique_norms:
            return []
        rows: list[dict[str, Any]] = []
        for chunk in _chunks(unique_norms):
            rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, position, domain
                    FROM serp_domains
                    WHERE phrase IN {phrases:Array(String)} AND position <= {limit:UInt8}
                    ORDER BY phrase ASC, position ASC
                    """,
                    {"phrases": chunk, "limit": limit},
                )
            )
        rows.sort(key=lambda r: (str(r["phrase"]), int(r["position"])))
        return [{"phrase": str(r["phrase"]), "position": int(r["position"]), "domain": str(r["domain"])} for r in rows]

    def synonyms(
        self,
        phrase: str,
        *,
        min_hits: int = 3,
        top_pos: int = 10,
        limit: int = 30,
    ) -> dict[str, Any]:
        """Find SERP-based synonyms (phrases sharing at least `min_hits` top domains with `phrase`)."""
        if min_hits < 1 or top_pos < 1 or limit < 1:
            raise InvalidArguments("--min-hits, --top-pos, and --limit must be at least 1.")
        norm = " ".join(phrase.strip().lower().split())
        if not norm:
            raise InvalidArguments("Phrase cannot be empty.")

        seed_rows = self.query_rows(
            """
            SELECT DISTINCT domain
            FROM serp_domains
            WHERE phrase = {phrase:String} AND position <= {top_pos:UInt8}
            """,
            {"phrase": norm, "top_pos": top_pos},
        )
        seed_domains = [str(r["domain"]) for r in seed_rows if r.get("domain")]
        if not seed_domains:
            return {"phrase": norm, "seed_domains": [], "results": []}

        cand_limit = max(limit * 10, 500)
        cand_rows = self.query_rows(
            """
            SELECT
                phrase,
                countDistinct(domain) AS common_domains
            FROM serp_by_domain
            WHERE domain IN {domains:Array(String)}
              AND position <= {top_pos:UInt8}
              AND phrase != {phrase:String}
            GROUP BY phrase
            HAVING common_domains >= {min_hits:UInt32}
            ORDER BY common_domains DESC
            LIMIT {cand_limit:UInt32}
            """,
            {
                "domains": seed_domains,
                "top_pos": top_pos,
                "phrase": norm,
                "min_hits": min_hits,
                "cand_limit": cand_limit,
            },
        )
        if not cand_rows:
            return {"phrase": norm, "seed_domains": seed_domains, "results": []}

        cand_phrases = [str(r["phrase"]) for r in cand_rows]
        freq_rows: list[dict[str, Any]] = []
        for chunk in _chunks(cand_phrases):
            freq_rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, freq_msk_exact, freq_world
                    FROM phrases
                    WHERE phrase IN {phrases:Array(String)}
                    """,
                    {"phrases": chunk},
                )
            )
        freq_map = {str(r["phrase"]): (int(r["freq_msk_exact"]), int(r["freq_world"])) for r in freq_rows}

        n_seed = len(seed_domains)
        results = []
        for r in cand_rows:
            p = str(r["phrase"])
            common = int(r["common_domains"])
            f_msk, f_world = freq_map.get(p, (0, 0))
            results.append(
                {
                    "phrase": p,
                    "common_domains": common,
                    "overlap_ratio": round(common / n_seed, 3),
                    "freq_msk_exact": f_msk,
                    "freq_world": f_world,
                }
            )
        results.sort(key=lambda x: (x["common_domains"], x["freq_msk_exact"], x["freq_world"]), reverse=True)
        return {"phrase": norm, "seed_domains": seed_domains, "results": results[:limit]}

    def competitors(
        self,
        *,
        query: str | None = None,
        phrases: list[str] | None = None,
        top: int = 30,
        max_pos: int = 10,
        scope: str = "serp",
        limit_phrases: int = 500,
        exclude_domains: list[str] | None = None,
    ) -> dict[str, Any]:
        """Aggregate top competing domains across a phrase slice (from query or explicit phrase list)."""
        if top < 1 or max_pos < 1 or limit_phrases < 1:
            raise InvalidArguments("--top, --max-pos, and --limit-phrases must be at least 1.")
        if scope not in ("msk", "serp"):
            raise InvalidArguments(f"Invalid --scope: {scope!r}. Use msk|serp.")

        phrase_freq: dict[str, int] = {}
        if query:
            found = self.search(query, limit=limit_phrases, scope=scope, sort="msk", has_serp=True)
            for row in found["results"]:
                phrase_freq[row["phrase"]] = int(row["freq_msk_exact"])
        if phrases:
            clean = list(dict.fromkeys(" ".join(p.strip().lower().split()) for p in phrases if p.strip()))
            if clean:
                freqs = self.freq_batch(clean)
                for p in clean:
                    hit = freqs.get(p)
                    phrase_freq[p] = int(hit["freq_msk_exact"]) if hit else 0

        target_phrases = list(phrase_freq.keys())
        if not target_phrases:
            return {"phrases_analyzed": 0, "results": []}

        serp_rows: list[dict[str, Any]] = []
        for chunk in _chunks(target_phrases):
            serp_rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, domain, min(position) AS pos
                    FROM serp_domains
                    WHERE phrase IN {phrases:Array(String)} AND position <= {max_pos:UInt8}
                    GROUP BY phrase, domain
                    """,
                    {"phrases": chunk, "max_pos": max_pos},
                )
            )
        excluded_set = {d.strip().lower() for d in (exclude_domains or []) if d.strip()}
        stats_by_domain: dict[str, dict[str, Any]] = {}
        phrases_with_serp: set[str] = set()
        for r in serp_rows:
            p = str(r["phrase"])
            d = str(r["domain"])
            pos = int(r["pos"])
            phrases_with_serp.add(p)
            if d.lower() in excluded_set:
                continue
            bucket = stats_by_domain.setdefault(
                d,
                {"phrases_count": 0, "pos_sum": 0, "top3_count": 0, "total_freq_msk": 0},
            )
            bucket["phrases_count"] += 1
            bucket["pos_sum"] += pos
            if pos <= 3:
                bucket["top3_count"] += 1
            bucket["total_freq_msk"] += phrase_freq.get(p, 0)

        denom = max(len(phrases_with_serp), 1)
        results = [
            {
                "domain": d,
                "phrases_count": b["phrases_count"],
                "share": round(b["phrases_count"] / denom, 4),
                "avg_position": round(b["pos_sum"] / b["phrases_count"], 2),
                "top3_count": b["top3_count"],
                "total_freq_msk": b["total_freq_msk"],
            }
            for d, b in stats_by_domain.items()
        ]
        results.sort(
            key=lambda x: (int(x["phrases_count"]), int(x["total_freq_msk"]), -float(x["avg_position"])), reverse=True
        )
        return {"phrases_analyzed": len(phrases_with_serp), "results": results[:top]}

    def overlap(
        self,
        phrases: list[str],
        *,
        top_pos: int = 10,
        min_overlap: float = 0.0,
    ) -> dict[str, Any]:
        """Compute pairwise SERP domain overlap matrix between phrases for intent verification."""
        if top_pos < 1:
            raise InvalidArguments("--top-pos must be at least 1.")
        unique_norms = list(dict.fromkeys(" ".join(p.strip().lower().split()) for p in phrases if p.strip()))
        if len(unique_norms) < 2:
            raise InvalidArguments("Pass at least 2 distinct phrases to compute overlap.")

        rows: list[dict[str, Any]] = []
        for chunk in _chunks(unique_norms):
            rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, domain
                    FROM serp_domains
                    WHERE phrase IN {phrases:Array(String)} AND position <= {top_pos:UInt8}
                    """,
                    {"phrases": chunk, "top_pos": top_pos},
                )
            )
        domains_by_phrase: dict[str, set[str]] = {p: set() for p in unique_norms}
        for r in rows:
            p = str(r["phrase"])
            if p in domains_by_phrase:
                domains_by_phrase[p].add(str(r["domain"]))

        pairs: list[dict[str, Any]] = []
        for i, p1 in enumerate(unique_norms):
            d1 = domains_by_phrase[p1]
            for p2 in unique_norms[i + 1 :]:
                d2 = domains_by_phrase[p2]
                common = len(d1 & d2)
                denom = min(len(d1), len(d2)) if d1 and d2 else max(len(d1), len(d2), 1)
                ratio = round(common / denom, 3) if d1 and d2 else 0.0
                if ratio < min_overlap:
                    continue
                if ratio > 0.5:
                    verdict = "same_intent"
                elif ratio >= 0.2:
                    verdict = "adjacent"
                else:
                    verdict = "different"
                pairs.append(
                    {
                        "phrase_a": p1,
                        "phrase_b": p2,
                        "common_domains": common,
                        "overlap_ratio": ratio,
                        "verdict": verdict,
                    }
                )
        pairs.sort(key=lambda x: (x["overlap_ratio"], x["common_domains"]), reverse=True)
        return {
            "phrases": unique_norms,
            "top_pos": top_pos,
            "pairs": pairs,
        }

    def expand(
        self,
        seed: str,
        *,
        top_domains: int = 10,
        min_domain_hits: int = 2,
        top_pos: int = 10,
        drop_words: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Expand semantics around `seed` via shared phrases of anchor competitor domains."""
        if top_domains < 1 or min_domain_hits < 1 or top_pos < 1 or limit < 1:
            raise InvalidArguments("--top-domains, --min-domain-hits, --top-pos, and --limit must be at least 1.")
        norm = " ".join(seed.strip().lower().split())
        if not norm:
            raise InvalidArguments("Seed phrase cannot be empty.")

        excluded = set(DEFAULT_EXPAND_EXCLUDE_DOMAINS)
        if exclude_domains:
            excluded.update(d.strip().lower() for d in exclude_domains if d.strip())

        serp_rows = self.query_rows(
            """
            SELECT position, domain
            FROM serp_domains
            WHERE phrase = {phrase:String} AND position <= {top_pos:UInt8}
            ORDER BY position ASC
            """,
            {"phrase": norm, "top_pos": top_pos},
        )
        anchors: list[str] = []
        for r in serp_rows:
            d = str(r["domain"]).lower()
            if d not in excluded and d not in anchors:
                anchors.append(d)
            if len(anchors) >= top_domains:
                break

        if not anchors:
            return {"seed": norm, "anchor_domains": [], "results": []}

        cand_limit = max(limit * 5, 1000)
        cand_rows = self.query_rows(
            """
            SELECT
                phrase,
                countDistinct(domain) AS domain_hits,
                round(avg(position), 2) AS avg_position
            FROM serp_by_domain
            WHERE domain IN {domains:Array(String)}
              AND position <= {top_pos:UInt8}
            GROUP BY phrase
            HAVING domain_hits >= {min_hits:UInt32}
            ORDER BY domain_hits DESC, avg_position ASC
            LIMIT {cand_limit:UInt32}
            """,
            {
                "domains": anchors,
                "top_pos": top_pos,
                "min_hits": min_domain_hits,
                "cand_limit": cand_limit,
            },
        )
        drops = [w.strip().lower() for w in (drop_words or []) if w.strip()]
        filtered = [r for r in cand_rows if not any(w in str(r["phrase"]) for w in drops)]
        if not filtered:
            return {"seed": norm, "anchor_domains": anchors, "results": []}

        cand_phrases = [str(r["phrase"]) for r in filtered]
        freq_rows: list[dict[str, Any]] = []
        for chunk in _chunks(cand_phrases):
            freq_rows.extend(
                self.query_rows(
                    """
                    SELECT phrase, freq_msk_exact, freq_world, freq_world_exact
                    FROM phrases
                    WHERE phrase IN {phrases:Array(String)}
                    """,
                    {"phrases": chunk},
                )
            )
        freq_map = {
            str(r["phrase"]): (int(r["freq_msk_exact"]), int(r["freq_world"]), int(r["freq_world_exact"]))
            for r in freq_rows
        }

        results = []
        for r in filtered:
            p = str(r["phrase"])
            f_msk, f_world, f_we = freq_map.get(p, (0, 0, 0))
            results.append(
                {
                    "phrase": p,
                    "domain_hits": int(r["domain_hits"]),
                    "avg_position": float(r["avg_position"]),
                    "freq_msk_exact": f_msk,
                    "freq_world": f_world,
                    "freq_world_exact": f_we,
                }
            )
        results.sort(key=lambda x: (x["freq_msk_exact"], x["domain_hits"], x["freq_world"]), reverse=True)
        return {"seed": norm, "anchor_domains": anchors, "results": results[:limit]}

    def lsi(
        self,
        phrase: str,
        *,
        min_hits: int = 2,
        top_pos: int = 10,
        limit: int = 30,
        ngram: int = 1,
        include_seed: bool = False,
    ) -> dict[str, Any]:
        """Extract TF-IDF weighted LSI lemmas or n-grams (1..3) from SERP-related phrases using `lemma_postings`."""
        if min_hits < 1 or top_pos < 1 or limit < 1:
            raise InvalidArguments("--min-hits, --top-pos, and --limit must be at least 1.")
        if ngram < 1:
            raise InvalidArguments(f"Invalid --ngram: {ngram!r}. Must be at least 1.")
        syn = self.synonyms(phrase, min_hits=min_hits, top_pos=top_pos, limit=200)
        norm = syn["phrase"]
        related = [r["phrase"] for r in syn["results"]]
        if not related:
            return {"phrase": norm, "ngram": ngram, "phrases_analyzed": 0, "results": []}

        all_tokens: list[str] = []
        phrase_tokens: list[list[str]] = []
        for p in related:
            toks = [
                t for t in _WORD_RE.findall(p.lower()) if len(t) > 1 and not t.isdigit() and t not in _STOPWORDS_SET
            ]
            phrase_tokens.append(toks)
            all_tokens.extend(toks)
        seed_tokens = [t for t in _WORD_RE.findall(norm) if len(t) > 1 and t not in _STOPWORDS_SET]
        all_tokens.extend(seed_tokens)

        lemma_map = self.lemmatize_words(all_tokens)
        seed_lemmas = {lemma_map.get(t, t) for t in seed_tokens}

        df_local: dict[str, int] = {}
        ngram_parts: dict[str, tuple[str, ...]] = {}
        for toks in phrase_tokens:
            lemmas = [lemma_map.get(t, t) for t in toks]
            seen_in_phrase: set[str] = set()
            for i in range(len(lemmas) - ngram + 1):
                parts = tuple(lemmas[i : i + ngram])
                if not include_seed and all(p in seed_lemmas for p in parts):
                    continue
                term = " ".join(parts)
                if term not in seen_in_phrase:
                    seen_in_phrase.add(term)
                    df_local[term] = df_local.get(term, 0) + 1
                    ngram_parts[term] = parts

        min_local = 2 if len(related) >= 10 else 1
        candidates = [term for term, cnt in df_local.items() if cnt >= min_local]
        if not candidates:
            candidates = list(df_local.keys())
        if not candidates:
            return {"phrase": norm, "ngram": ngram, "phrases_analyzed": len(related), "results": []}

        unique_lemmas = list(dict.fromkeys(p for term in candidates for p in ngram_parts[term]))
        global_counts: dict[str, int] = {}
        for chunk in _chunks(unique_lemmas):
            rows = self.query_rows(
                """
                SELECT lemma, count() AS global_docs
                FROM lemma_postings
                WHERE lemma IN {lemmas:Array(String)}
                GROUP BY lemma
                """,
                {"lemmas": chunk},
            )
            for r in rows:
                global_counts[str(r["lemma"])] = int(r["global_docs"])

        n_rel = len(related)
        scored: list[dict[str, Any]] = []
        for term in candidates:
            local_cnt = df_local[term]
            parts = ngram_parts[term]
            part_docs = [global_counts.get(p, 1) for p in parts]
            tf = local_cnt / n_rel
            idf = sum(math.log((_APPROX_ACTIVE_CORPUS + 1) / (g + 1)) + 1.0 for g in part_docs) / len(part_docs)
            scored.append(
                {
                    "lemma": term,
                    "score": round(tf * idf, 4),
                    "phrases_count": local_cnt,
                    "share": round(tf, 3),
                    "global_docs": min(part_docs),
                }
            )
        scored.sort(key=lambda x: (float(x["score"]), int(x["phrases_count"])), reverse=True)
        return {"phrase": norm, "ngram": ngram, "phrases_analyzed": n_rel, "results": scored[:limit]}
