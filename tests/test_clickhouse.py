"""Tests for the ClickHouse HTTP client, backend resolver, db config commands, doctor, and stats."""

from __future__ import annotations

import io
import json
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

from rb_bukvarix.core import backend, ch, services
from rb_bukvarix.core.errors import (
    ClickHouseAuthError,
    ClickHouseNotConfigured,
    ClickHouseUnreachable,
    InvalidArguments,
)
from tests.test_cli import invoke, invoke_json, plain


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._data = body.encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_error(code: int, body: str = "") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="http://ch.local:8123/",
        code=code,
        msg=f"HTTP {code}",
        hdrs=Message(),
        fp=io.BytesIO(body.encode("utf-8")),
    )


# --- config & url validation -------------------------------------------------


def test_validate_url_accepts_http_and_https() -> None:
    assert ch.validate_url("http://127.0.0.1:8123/") == "http://127.0.0.1:8123"
    assert ch.validate_url(" https://ch.example.com:8443/ ") == "https://ch.example.com:8443"


@pytest.mark.parametrize("bad", ["", "ftp://host:8123", "127.0.0.1:8123", "http://"])
def test_validate_url_rejects_invalid(bad: str) -> None:
    with pytest.raises(InvalidArguments):
        ch.validate_url(bad)


def test_resolve_config_none_by_default() -> None:
    assert ch.resolve_config() is None
    with pytest.raises(ClickHouseNotConfigured) as exc_info:
        ch.require_config()
    assert exc_info.value.code == "CLICKHOUSE_NOT_CONFIGURED"
    assert exc_info.value.exit_code == 1


def test_resolve_config_env_overrides_user_config(monkeypatch: pytest.MonkeyPatch) -> None:
    services.set_user_clickhouse_config("http://from-config:8123", db="cfgdb", user="cfguser")
    cfg = ch.resolve_config()
    assert cfg is not None
    assert (cfg.url, cfg.db, cfg.user, cfg.source) == ("http://from-config:8123", "cfgdb", "cfguser", "config")

    monkeypatch.setenv("BUKVARIX_CH_URL", "http://from-env:8123/")
    monkeypatch.setenv("BUKVARIX_CH_DB", "envdb")
    monkeypatch.setenv("BUKVARIX_CH_USER", "envuser")
    monkeypatch.setenv("BUKVARIX_CH_PASSWORD", "secret")
    monkeypatch.setenv("BUKVARIX_CH_TIMEOUT", "12.5")

    cfg2 = ch.resolve_config()
    assert cfg2 is not None
    assert cfg2.url == "http://from-env:8123"
    assert cfg2.db == "envdb"
    assert cfg2.user == "envuser"
    assert cfg2.password == "secret"  # noqa: S105 — test fixture value
    assert cfg2.timeout == 12.5
    assert cfg2.source == "env"


@pytest.mark.parametrize("bad_timeout", ["abc", "0", "-5"])
def test_resolve_config_invalid_timeout(monkeypatch: pytest.MonkeyPatch, bad_timeout: str) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")
    monkeypatch.setenv("BUKVARIX_CH_TIMEOUT", bad_timeout)
    with pytest.raises(InvalidArguments):
        ch.resolve_config()


def test_encode_param() -> None:
    assert ch._encode_param(True) == "1"
    assert ch._encode_param(False) == "0"
    assert ch._encode_param(42) == "42"
    assert ch._encode_param(3.5) == "3.5"
    assert ch._encode_param("hello") == "hello"
    assert ch._encode_param(["a'b", "c\\d"]) == "['a\\'b','c\\\\d']"
    assert ch._encode_param([1, 2]) == "[1,2]"


# --- HTTP client -------------------------------------------------------------


def test_client_ping_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ch.ClickHouseConfig("http://127.0.0.1:8123", "sem", "bukvarix", "pw", 10.0, "env")
    client = ch.ClickHouseClient(cfg)

    monkeypatch.setattr(client._opener, "open", lambda req, timeout=None: _FakeResponse("Ok.\n"))
    assert client.ping() is True

    def raise_401(req: object, timeout: object = None) -> None:
        raise _http_error(401)

    monkeypatch.setattr(client._opener, "open", raise_401)
    with pytest.raises(ClickHouseAuthError) as exc_auth:
        client.ping()
    assert exc_auth.value.exit_code == 3

    def raise_500(req: object, timeout: object = None) -> None:
        raise _http_error(500, "internal error")

    monkeypatch.setattr(client._opener, "open", raise_500)
    with pytest.raises(ClickHouseUnreachable) as exc_500:
        client.ping()
    assert exc_500.value.exit_code == 5
    assert exc_500.value.status == 500

    def raise_url_err(req: object, timeout: object = None) -> None:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(client._opener, "open", raise_url_err)
    with pytest.raises(ClickHouseUnreachable) as exc_net:
        client.ping()
    assert exc_net.value.exit_code == 5


def test_client_query_rows_and_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ch.ClickHouseConfig("http://127.0.0.1:8123", "sem", "bukvarix", "pw", 10.0, "env")
    client = ch.ClickHouseClient(cfg)

    captured: list[tuple[str, dict[str, str]]] = []

    def fake_open(req, timeout=None):
        captured.append((req.full_url, dict(req.header_items())))
        sql = req.data.decode("utf-8")
        if "system.tables" in sql:
            lines = [
                json.dumps({"name": "phrases", "engine": "MergeTree", "total_rows": 100, "total_bytes": 1024}),
                json.dumps(
                    {"name": "dataset_meta", "engine": "ReplacingMergeTree", "total_rows": 1, "total_bytes": 64}
                ),
            ]
            return _FakeResponse("\n".join(lines) + "\n")
        if "dataset_meta" in sql:
            lines = [
                json.dumps({"key": "schema_version", "value": "2"}),
                json.dumps({"key": "data_date", "value": "2026-12-01"}),
            ]
            return _FakeResponse("\n".join(lines) + "\n")
        return _FakeResponse(json.dumps({"n": 1}) + "\n")

    monkeypatch.setattr(client._opener, "open", fake_open)

    rows = client.query_rows("SELECT {x:UInt32} AS n", {"x": 1})
    assert rows == [{"n": 1}]
    assert "param_x=1" in captured[0][0]
    assert captured[0][1]["X-clickhouse-user"] == "bukvarix"
    assert captured[0][1]["X-clickhouse-key"] == "pw"

    st = client.stats()
    assert st["source"] == "clickhouse"
    assert st["database"] == "sem"
    assert st["total_bytes"] == 1088
    assert st["schema_version"] == "2"
    assert st["data_date"] == "2026-12-01"
    assert len(st["tables"]) == 2


def test_client_query_rows_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ch.ClickHouseConfig("http://127.0.0.1:8123", "sem", "bukvarix", "", 10.0, "env")
    client = ch.ClickHouseClient(cfg)

    monkeypatch.setattr(client._opener, "open", lambda req, timeout=None: (_ for _ in ()).throw(_http_error(403)))
    with pytest.raises(ClickHouseAuthError):
        client.query_rows("SELECT 1")

    monkeypatch.setattr(
        client._opener,
        "open",
        lambda req, timeout=None: (_ for _ in ()).throw(_http_error(400, "Syntax error\nline 2")),
    )
    with pytest.raises(ClickHouseUnreachable) as exc_info:
        client.query_rows("BAD SQL")
    assert "Syntax error" in exc_info.value.message

    monkeypatch.setattr(
        client._opener, "open", lambda req, timeout=None: (_ for _ in ()).throw(TimeoutError("timed out"))
    )
    with pytest.raises(ClickHouseUnreachable):
        client.query_rows("SELECT 1")


# --- backend resolver --------------------------------------------------------


def test_resolve_source(monkeypatch: pytest.MonkeyPatch) -> None:
    assert backend.resolve_source("auto") == "local"
    assert backend.resolve_source("local") == "local"
    assert backend.resolve_source("api") == "api"

    with pytest.raises(InvalidArguments):
        backend.resolve_source("bogus")
    with pytest.raises(InvalidArguments):
        backend.resolve_source("api", allow_api=False)
    with pytest.raises(ClickHouseNotConfigured):
        backend.resolve_source("clickhouse")
    with pytest.raises(ClickHouseNotConfigured):
        backend.resolve_source("ch")
    with pytest.raises(InvalidArguments):
        backend.resolve_source("local", require_clickhouse=True)
    with pytest.raises(ClickHouseNotConfigured):
        backend.resolve_source("auto", require_clickhouse=True)

    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")
    assert backend.resolve_source("auto") == "clickhouse"
    assert backend.resolve_source("ch") == "clickhouse"
    assert backend.resolve_source("clickhouse") == "clickhouse"
    assert backend.resolve_source("auto", require_clickhouse=True) == "clickhouse"
    assert isinstance(backend.clickhouse_client(), ch.ClickHouseClient)


# --- CLI commands: db set-clickhouse / clear-clickhouse / doctor / stats -----


def test_db_set_and_clear_clickhouse() -> None:
    code, payload = invoke_json("db", "set-clickhouse", "http://127.0.0.1:8123", "--db", "sem", "--user", "u1")
    assert code == 0
    assert payload["ok"] is True
    assert payload["clickhouse"] == {"url": "http://127.0.0.1:8123", "db": "sem", "user": "u1"}

    res = invoke("db", "set-clickhouse", "http://127.0.0.1:8123")
    assert res.exit_code == 0
    assert "Set ClickHouse to http://127.0.0.1:8123" in plain(res.stdout)

    code_c1, p_c1 = invoke_json("db", "clear-clickhouse")
    assert code_c1 == 0 and p_c1["cleared"] is True

    code_c2, p_c2 = invoke_json("db", "clear-clickhouse")
    assert code_c2 == 0 and p_c2["cleared"] is False

    res_clear = invoke("db", "clear-clickhouse")
    assert res_clear.exit_code == 0
    assert "No saved ClickHouse configuration" in plain(res_clear.stdout)


def test_doctor_clickhouse_states(monkeypatch: pytest.MonkeyPatch) -> None:
    # Unconfigured: clickhouse check is ok (optional)
    code, data = invoke_json("doctor")
    assert code == 0
    ch_check = next(c for c in data["checks"] if c["name"] == "clickhouse")
    assert ch_check["ok"] is True
    assert "not configured" in ch_check["detail"]

    # Configured & healthy
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")
    monkeypatch.setattr(ch.ClickHouseClient, "ping", lambda self: True)
    code, data = invoke_json("doctor")
    assert code == 0
    ch_check = next(c for c in data["checks"] if c["name"] == "clickhouse")
    assert ch_check["ok"] is True
    assert "http://127.0.0.1:8123" in ch_check["detail"]

    # Configured & unreachable
    monkeypatch.setattr(
        ch.ClickHouseClient,
        "ping",
        lambda self: (_ for _ in ()).throw(ClickHouseUnreachable("refused")),
    )
    code, data = invoke_json("doctor")
    assert code == 0
    ch_check = next(c for c in data["checks"] if c["name"] == "clickhouse")
    assert ch_check["ok"] is False
    assert "refused" in ch_check["detail"]

    # Invalid URL in env
    monkeypatch.setenv("BUKVARIX_CH_URL", "not-a-url")
    code, data = invoke_json("doctor")
    assert code == 0
    ch_check = next(c for c in data["checks"] if c["name"] == "clickhouse")
    assert ch_check["ok"] is False


def test_stats_clickhouse_and_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_DB_PATH", str(tmp_path / "isolated.duckdb"))
    # Local fallback when CH not configured
    code, data = invoke_json("stats")
    assert code == 0
    assert data["keywords_rows"] == 0

    # Explicit --source clickhouse when unconfigured -> structured error
    code, err = invoke_json("stats", "--source", "clickhouse")
    assert code == 1
    assert err["ok"] is False
    assert err["error"]["code"] == "CLICKHOUSE_NOT_CONFIGURED"

    # Mocked ClickHouse stats (JSON + human)
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")
    fake_stats = {
        "source": "clickhouse",
        "url": "http://127.0.0.1:8123",
        "database": "sem",
        "total_bytes": 1024**3,
        "tables": [{"name": "phrases", "engine": "MergeTree", "rows": 1000, "bytes": 1024**3}],
        "schema_version": "2",
        "data_date": "2026-12-01",
    }
    monkeypatch.setattr(ch.ClickHouseClient, "stats", lambda self: fake_stats)
    code, data = invoke_json("stats", "--source", "ch")
    assert code == 0
    assert data["source"] == "clickhouse"
    assert data["schema_version"] == "2"

    human = invoke("stats", "--source", "ch")
    assert human.exit_code == 0
    out = plain(human.stdout)
    assert "ClickHouse: http://127.0.0.1:8123 (db=sem)" in out
    assert "Schema version: 2" in out
    assert "Data date: 2026-12-01" in out
    assert "phrases (MergeTree): 1,000 rows" in out


# --- Stage 3: ClickHouse freq / search / site --------------------------------


def test_ch_freq_batch_and_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ch.ClickHouseConfig("http://127.0.0.1:8123", "sem", "bukvarix", "", 10.0, "env")
    client = ch.ClickHouseClient(cfg)

    def fake_query(self, sql: str, params=None):
        if "FROM phrases" in sql:
            return [{"phrase": "растаможка авто", "freq_msk_exact": 466, "freq_world": 73135, "freq_world_exact": 2492}]
        if "FROM serp" in sql:
            return [{"phrase": "растаможка авто", "results": 1200000}]
        if "system.tables" in sql:
            return [{"name": "dataset_meta"}]
        if "dataset_meta" in sql:
            return [{"value": "2026-12-01"}]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)
    assert client.freq_batch(["  "]) == {"  ": None}
    assert client.data_date() == "2026-12-01"

    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")
    code, payload = invoke_json("freq", "растаможка авто", "нет такой фразы")
    assert code == 0
    assert payload["source"] == "clickhouse"
    assert payload["data_date"] == "2026-12-01"
    r0, r1 = payload["results"]
    assert r0["freq_msk_exact"] == 466
    assert r0["freq_world"] == 73135
    assert r0["has_serp"] is True
    assert r0["results"] == 1200000
    assert r1["phrase"] is None and r1["freq_msk_exact"] == 0 and r1["has_serp"] is False

    human = invoke("freq", "растаможка авто")
    assert human.exit_code == 0
    assert "растаможка авто: 466" in plain(human.stdout)


def test_ch_search_active_and_world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_query(self, sql: str, params=None):
        if "FROM words" in sql:
            return [{"word": "растаможки", "lemma": "растаможка"}, {"word": "авто", "lemma": "авто"}]
        if "FROM phrases_active" in sql and "SELECT count()" in sql:
            return [{"total_count": 2, "total_freq_sum": 2097}]
        if "FROM phrases_active" in sql:
            return [
                {
                    "phrase": "калькулятор растаможки авто",
                    "freq_msk_exact": 1631,
                    "freq_world": 22151,
                    "freq_world_exact": 4918,
                    "has_serp": 1,
                    "results": 500000,
                }
            ]
        if "FROM phrases" in sql and "SELECT count()" in sql:
            return [{"total_count": 10, "total_freq_sum": 5000}]
        if "FROM phrases" in sql and "hasToken" in sql:
            return [{"phrase": "растаможка авто", "freq_msk_exact": 466, "freq_world": 73135, "freq_world_exact": 2492}]
        if "FROM phrases" in sql:
            return [{"phrase": "растаможка авто", "freq_msk_exact": 466, "freq_world": 73135, "freq_world_exact": 2492}]
        if "FROM serp" in sql:
            return [{"phrase": "растаможка авто", "results": 1000}]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)

    # Hot layer (msk) + minus word + filters
    code, data = invoke_json(
        "search", "растаможки авто -бесплатно", "--min-freq", "10", "--min-world", "50", "--has-serp", "--limit", "5"
    )
    assert code == 0
    assert data["source"] == "clickhouse"
    assert data["engine"] == "clickhouse-postings"
    assert data["self"] is None  # excluded word present
    assert data["total_count"] == 2
    assert data["results"][0]["has_serp"] is True

    # World scope + sort + CSV
    csv_out = tmp_path / "world.csv"
    code_w, data_w = invoke_json("search", "растаможка авто", "--scope", "world", "--sort", "world")
    assert code_w == 0
    assert data_w["engine"] == "clickhouse-world"
    assert data_w["self"]["freq_msk_exact"] == 466

    code_csv, data_csv = invoke_json("search", "растаможка авто", "--csv", str(csv_out))
    assert code_csv == 0 and data_csv["rows"] == 1 and csv_out.is_file()

    # --mode rejected on clickhouse
    code_m, err_m = invoke_json("search", "авто", "--mode", "prefix", "--source", "ch")
    assert code_m == 2 and err_m["error"]["code"] == "INVALID_ARGUMENTS"

    # CH-only flag without CH configured -> CLICKHOUSE_NOT_CONFIGURED
    monkeypatch.delenv("BUKVARIX_CH_URL")
    code_nc, err_nc = invoke_json("search", "авто", "--scope", "world")
    assert code_nc == 1 and err_nc["error"]["code"] == "CLICKHOUSE_NOT_CONFIGURED"


def test_ch_site_single_multi_gap_and_errors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # --source local rejected
    code_loc, err_loc = invoke_json("site", "avito.ru", "--source", "local")
    assert code_loc == 2 and err_loc["error"]["code"] == "INVALID_ARGUMENTS"

    # --gap without CH configured -> CLICKHOUSE_NOT_CONFIGURED
    code_nc, err_nc = invoke_json("site", "avito.ru", "--gap", "auto.ru")
    assert code_nc == 1 and err_nc["error"]["code"] == "CLICKHOUSE_NOT_CONFIGURED"

    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_query(self, sql: str, params=None):
        if "SELECT count() AS total_count" in sql:
            return [{"total_count": 2}]
        if "domain_positions" in sql:
            return [
                {
                    "phrase": "купить авто",
                    "domains_found": 2,
                    "avg_position": 2.5,
                    "domain_positions": [["avito.ru", 2], ["auto.ru", 3]],
                    "freq_msk_exact": 500,
                    "freq_world": 10000,
                    "freq_world_exact": 3000,
                }
            ]
        return [
            {
                "phrase": "купить авто",
                "position": 2,
                "freq_msk_exact": 500,
                "freq_world": 10000,
                "freq_world_exact": 3000,
            }
        ]

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)

    # Single domain
    code1, d1 = invoke_json("site", "avito.ru", "--top-pos", "10", "--limit", "5")
    assert code1 == 0
    assert d1["source"] == "clickhouse"
    assert d1["results"][0]["position"] == 2

    # Multi-domain intersect + gap + CSV
    code2, d2 = invoke_json("site", "avito.ru", "auto.ru", "--mode", "intersect", "--gap", "drom.ru")
    assert code2 == 0
    assert d2["results"][0]["domains_found"] == 2
    assert d2["results"][0]["positions"] == {"avito.ru": 2, "auto.ru": 3}

    csv_out = tmp_path / "site.csv"
    code_csv, d_csv = invoke_json("site", "avito.ru", "auto.ru", "--csv", str(csv_out))
    assert code_csv == 0 and d_csv["rows"] == 1
    assert "position avito.ru" in csv_out.read_text(encoding="utf-8")

    # Human rendering
    h1 = invoke("site", "avito.ru")
    assert h1.exit_code == 0 and "ClickHouse (Москва)" in plain(h1.stdout)
    h2 = invoke("site", "avito.ru", "auto.ru")
    assert h2.exit_code == 0 and "2 3" in plain(h2.stdout)


# --- Stage 4: serp / synonyms / competitors / overlap / expand ---------------


@pytest.mark.parametrize(
    "argv",
    [
        ("serp", "растаможка авто"),
        ("synonyms", "растаможка авто"),
        ("competitors", "растаможка авто"),
        ("overlap", "растаможка авто", "калькулятор растаможки"),
        ("expand", "растаможка авто"),
        ("lsi", "растаможка авто"),
    ],
)
def test_serp_commands_require_clickhouse(argv: tuple[str, ...]) -> None:
    code, err = invoke_json(*argv)
    assert code == 1
    assert err["ok"] is False
    assert err["error"]["code"] == "CLICKHOUSE_NOT_CONFIGURED"


def test_serp_single_and_batch_csv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_query(self, sql: str, params=None):
        if "FROM serp_domains" in sql and "WHERE phrase IN" in sql:
            return [
                {"phrase": "растаможка авто", "position": 1, "domain": "tks.ru"},
                {"phrase": "доставка из китая", "position": 1, "domain": "cdek.ru"},
            ]
        if "FROM serp_domains" in sql:
            return [{"position": 1, "domain": "tks.ru"}, {"position": 2, "domain": "drom.ru"}]
        if "FROM phrases" in sql:
            return [{"phrase": "растаможка авто", "freq_msk_exact": 466, "freq_world": 73135, "freq_world_exact": 2156}]
        if "FROM serp" in sql:
            return [{"phrase": "растаможка авто", "results": 500000}]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)

    code, data = invoke_json("serp", "растаможка авто", "--limit", "10")
    assert code == 0
    assert data["freq_msk_exact"] == 466
    assert data["serp"][0] == {"position": 1, "domain": "tks.ru"}

    human_single = invoke("serp", "растаможка авто")
    assert human_single.exit_code == 0 and "tks.ru" in plain(human_single.stdout)

    # Batch from CSV with 'phrase' column -> CSV compatible with rb-semkit cluster-serp
    in_csv = tmp_path / "clean.csv"
    in_csv.write_text("phrase,freq_msk_exact\nрастаможка авто,466\nдоставка из китая,585\n", encoding="utf-8")
    out_csv = tmp_path / "serp.csv"
    code_b, data_b = invoke_json("serp", "--input", str(in_csv), "--csv", str(out_csv))
    assert code_b == 0 and data_b["rows"] == 2
    assert "phrase,position,domain" in out_csv.read_text(encoding="utf-8")

    # Batch JSON + human
    code_j, data_j = invoke_json("serp", "растаможка авто", "доставка из китая")
    assert code_j == 0 and data_j["rows"] == 2
    human_batch = invoke("serp", "растаможка авто", "доставка из китая")
    assert human_batch.exit_code == 0 and "cdek.ru" in plain(human_batch.stdout)


def test_synonyms_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_query(self, sql: str, params=None):
        if "FROM serp_domains" in sql:
            return [{"domain": "tks.ru"}, {"domain": "drom.ru"}, {"domain": "auto.ru"}, {"domain": "avito.ru"}]
        if "FROM serp_by_domain" in sql:
            return [{"phrase": "таможенное оформление авто", "common_domains": 3}]
        if "FROM phrases" in sql:
            return [{"phrase": "таможенное оформление авто", "freq_msk_exact": 300, "freq_world": 9000}]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)

    code, data = invoke_json("synonyms", "растаможка авто", "--min-hits", "3")
    assert code == 0
    assert data["results"][0]["phrase"] == "таможенное оформление авто"
    assert data["results"][0]["overlap_ratio"] == 0.75

    out_csv = tmp_path / "syn.csv"
    assert invoke_json("synonyms", "растаможка авто", "--csv", str(out_csv))[0] == 0
    assert "overlap_ratio" in out_csv.read_text(encoding="utf-8")

    human = invoke("synonyms", "растаможка авто")
    assert human.exit_code == 0 and "таможенное оформление авто" in plain(human.stdout)


def test_competitors_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_query(self, sql: str, params=None):
        if "FROM words" in sql:
            return [{"word": "растаможка", "lemma": "растаможка"}]
        if "FROM phrases_active" in sql and "SELECT count()" in sql:
            return [{"total_count": 1, "total_freq_sum": 466}]
        if "FROM phrases_active" in sql:
            return [
                {
                    "phrase": "растаможка авто",
                    "freq_msk_exact": 466,
                    "freq_world": 73135,
                    "freq_world_exact": 2156,
                    "has_serp": 1,
                    "results": 500000,
                }
            ]
        if "FROM serp_domains" in sql:
            return [
                {"phrase": "растаможка авто", "domain": "tks.ru", "pos": 1},
                {"phrase": "растаможка авто", "domain": "drom.ru", "pos": 4},
            ]
        if "FROM phrases" in sql:
            return [{"phrase": "растаможка авто", "freq_msk_exact": 466, "freq_world": 73135, "freq_world_exact": 2156}]
        if "FROM serp" in sql:
            return [{"phrase": "растаможка авто", "results": 500000}]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)

    code, data = invoke_json("competitors", "растаможка", "--top", "10")
    assert code == 0
    assert data["phrases_analyzed"] == 1
    assert data["results"][0]["domain"] == "tks.ru"
    assert data["results"][0]["top3_count"] == 1

    out_csv = tmp_path / "comp.csv"
    assert invoke_json("competitors", "растаможка", "--csv", str(out_csv))[0] == 0
    assert "total_freq_msk" in out_csv.read_text(encoding="utf-8")

    human = invoke("competitors", "растаможка")
    assert human.exit_code == 0 and "tks.ru" in plain(human.stdout)


def test_overlap_and_expand_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_overlap_query(self, sql: str, params=None):
        return [
            {"phrase": "p1", "domain": "a.ru"},
            {"phrase": "p1", "domain": "b.ru"},
            {"phrase": "p1", "domain": "c.ru"},
            {"phrase": "p2", "domain": "a.ru"},
            {"phrase": "p2", "domain": "b.ru"},
            {"phrase": "p3", "domain": "z.ru"},
        ]

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_overlap_query)
    code, data = invoke_json("overlap", "p1", "p2", "p3")
    assert code == 0
    by_pair = {(p["phrase_a"], p["phrase_b"]): p for p in data["pairs"]}
    assert by_pair[("p1", "p2")]["verdict"] == "same_intent"
    assert by_pair[("p1", "p3")]["verdict"] == "different"

    human_ov = invoke("overlap", "p1", "p2")
    assert human_ov.exit_code == 0 and "same_intent" in plain(human_ov.stdout)

    def fake_expand_query(self, sql: str, params=None):
        if "FROM serp_domains" in sql:
            return [
                {"position": 1, "domain": "dzen.ru"},  # excluded by default
                {"position": 2, "domain": "tks.ru"},
                {"position": 3, "domain": "tamozhnya.ru"},
            ]
        if "FROM serp_by_domain" in sql:
            return [
                {"phrase": "таможенный брокер", "domain_hits": 2, "avg_position": 2.5},
                {"phrase": "растаможка бесплатно", "domain_hits": 2, "avg_position": 3.0},
            ]
        if "FROM phrases" in sql:
            return [
                {"phrase": "таможенный брокер", "freq_msk_exact": 800, "freq_world": 15000, "freq_world_exact": 4000}
            ]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_expand_query)
    code_e, data_e = invoke_json("expand", "растаможка авто", "--drop", "бесплатно")
    assert code_e == 0
    assert data_e["anchor_domains"] == ["tks.ru", "tamozhnya.ru"]
    assert [r["phrase"] for r in data_e["results"]] == ["таможенный брокер"]

    out_csv = tmp_path / "exp.csv"
    assert invoke_json("expand", "растаможка авто", "--drop", "бесплатно", "--csv", str(out_csv))[0] == 0
    assert "таможенный брокер" in out_csv.read_text(encoding="utf-8")

    human_ex = invoke("expand", "растаможка авто", "--drop", "бесплатно")
    assert human_ex.exit_code == 0 and "таможенный брокер" in plain(human_ex.stdout)


def test_lsi_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    def fake_query(self, sql: str, params=None):
        if "FROM serp_domains" in sql:
            return [{"domain": "tks.ru"}, {"domain": "calcus.ru"}]
        if "FROM serp_by_domain" in sql:
            return [
                {"phrase": "таможенный калькулятор авто", "common_domains": 2},
                {"phrase": "пошлина на растаможку авто", "common_domains": 2},
            ]
        if "FROM phrases" in sql:
            return [
                {"phrase": "таможенный калькулятор авто", "freq_msk_exact": 500, "freq_world": 10000},
                {"phrase": "пошлина на растаможку авто", "freq_msk_exact": 200, "freq_world": 4000},
            ]
        if "FROM words" in sql:
            return [
                {"word": "растаможка", "lemma": "растаможка"},
                {"word": "растаможку", "lemma": "растаможка"},
                {"word": "авто", "lemma": "авто"},
                {"word": "пошлина", "lemma": "пошлина"},
                {"word": "таможенный", "lemma": "таможенный"},
                {"word": "калькулятор", "lemma": "калькулятор"},
            ]
        if "FROM lemma_postings" in sql:
            return [
                {"lemma": "пошлина", "global_docs": 5000},
                {"lemma": "таможенный", "global_docs": 20000},
                {"lemma": "калькулятор", "global_docs": 500000},
            ]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_query)

    code, data = invoke_json("lsi", "растаможка авто", "--limit", "10")
    assert code == 0
    lemmas = [r["lemma"] for r in data["results"]]
    assert "растаможка" not in lemmas  # seed lemma excluded by default
    assert lemmas[0] == "пошлина"  # highest IDF (rarest globally)

    out_csv = tmp_path / "lsi.csv"
    assert invoke_json("lsi", "растаможка авто", "--csv", str(out_csv))[0] == 0
    assert "global_docs" in out_csv.read_text(encoding="utf-8")

    human = invoke("lsi", "растаможка авто")
    assert human.exit_code == 0 and "пошлина" in plain(human.stdout)

    # Bigrams + 4-grams
    code_bi, data_bi = invoke_json("lsi", "растаможка авто", "--ngram", "2", "--limit", "10")
    assert code_bi == 0 and data_bi["ngram"] == 2
    assert any(" " in r["lemma"] for r in data_bi["results"])

    code_4, data_4 = invoke_json("lsi", "растаможка авто", "--ngram", "4", "--limit", "10")
    assert code_4 == 0 and data_4["ngram"] == 4


def test_v0610_filters_and_batch_search(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BUKVARIX_CH_URL", "http://127.0.0.1:8123")

    drop_file = tmp_path / "minus.txt"
    drop_file.write_text("# comment\nбесплатно\nскачать\n", encoding="utf-8")
    queries_file = tmp_path / "queries.txt"
    queries_file.write_text("растаможка авто\nдоставка из китая\n", encoding="utf-8")

    captured_params: list[dict] = []

    def fake_search_query(self, sql: str, params=None):
        if params:
            captured_params.append(dict(params))
        if "FROM words" in sql:
            return [{"word": w, "lemma": w} for w in (params or {}).get("words", [])]
        if "FROM phrases_active" in sql and "SELECT count()" in sql:
            return [{"total_count": 1, "total_freq_sum": 466}]
        if "FROM phrases_active" in sql:
            return [
                {
                    "phrase": "растаможка авто",
                    "freq_msk_exact": 466,
                    "freq_world": 73135,
                    "freq_world_exact": 2156,
                    "has_serp": 1,
                    "results": 1000,
                }
            ]
        if "FROM phrases" in sql:
            return [{"phrase": "растаможка авто", "freq_msk_exact": 466, "freq_world": 73135, "freq_world_exact": 2156}]
        if "FROM serp" in sql:
            return [{"phrase": "растаможка авто", "results": 1000}]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_search_query)

    # search --drop-file + --input batch + CSV
    out_csv = tmp_path / "batch.csv"
    code, data = invoke_json("search", "--input", str(queries_file), "--drop-file", str(drop_file), "--limit", "10")
    assert code == 0
    assert data["queries"] == ["растаможка авто", "доставка из китая"]
    assert len(data["results"]) == 1  # deduplicated
    assert any("бесплатно" in p.get("excl_lemmas", []) for p in captured_params)

    code_c, data_c = invoke_json("search", "--input", str(queries_file), "--csv", str(out_csv))
    assert code_c == 0 and data_c["rows"] == 1 and out_csv.is_file()

    # site --gap multi-domain + --min-pos
    site_params: list[dict] = []

    def fake_site_query(self, sql: str, params=None):
        if params:
            site_params.append(dict(params))
        if "SELECT count() AS total_count" in sql:
            return [{"total_count": 1}]
        return [
            {"phrase": "купить авто", "position": 5, "freq_msk_exact": 100, "freq_world": 500, "freq_world_exact": 200}
        ]

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_site_query)
    code_s, data_s = invoke_json("site", "avito.ru", "--gap", "auto.ru,drom.ru", "--min-pos", "4", "--top-pos", "10")
    assert code_s == 0
    assert data_s["gap"] == ["auto.ru", "drom.ru"]
    assert data_s["min_pos"] == 4
    assert any(p.get("gap_domains") == ["auto.ru", "drom.ru"] and p.get("min_pos") == 4 for p in site_params)

    # competitors --exclude-domains
    def fake_comp_query(self, sql: str, params=None):
        if "FROM serp_domains" in sql:
            return [
                {"phrase": "растаможка авто", "domain": "tks.ru", "pos": 1},
                {"phrase": "растаможка авто", "domain": "alta.ru", "pos": 2},
            ]
        return fake_search_query(self, sql, params)

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_comp_query)
    code_comp, data_comp = invoke_json("competitors", "растаможка авто", "--exclude-domains", "tks.ru")
    assert code_comp == 0
    assert [r["domain"] for r in data_comp["results"]] == ["alta.ru"]

    # expand --drop-file
    def fake_expand_query(self, sql: str, params=None):
        if "FROM serp_domains" in sql:
            return [{"position": 1, "domain": "tks.ru"}, {"position": 2, "domain": "alta.ru"}]
        if "FROM serp_by_domain" in sql:
            return [
                {"phrase": "таможенный брокер", "domain_hits": 2, "avg_position": 2.0},
                {"phrase": "скачать декларацию", "domain_hits": 2, "avg_position": 3.0},
            ]
        if "FROM phrases" in sql:
            return [
                {"phrase": "таможенный брокер", "freq_msk_exact": 800, "freq_world": 15000, "freq_world_exact": 4000}
            ]
        return []

    monkeypatch.setattr(ch.ClickHouseClient, "query_rows", fake_expand_query)
    code_ex, data_ex = invoke_json("expand", "растаможка авто", "--drop-file", str(drop_file))
    assert code_ex == 0
    assert [r["phrase"] for r in data_ex["results"]] == ["таможенный брокер"]
