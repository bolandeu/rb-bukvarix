# Importing raw dumps into ClickHouse

This guide explains how to populate a fresh ClickHouse database (schema `v2`, see `sql/01_schema.sql`) from raw TSV/Parquet keyword and SERP dumps, then build the hot layer and inverted lemma index.

## Expected source files

Place your dump files in the host directory configured by `CH_IMPORT_DIR` in `.env` (mounted read-only inside the container at `/data`):

| Dataset | Format (no header, tab-separated) | Target table |
|---|---|---|
| World keywords | `phrase`, `freq_world`, `freq_world_exact` | `phrases` |
| Regional Moscow keywords | `phrase`, `freq_msk_exact` | `buk_msk` (temporary, merged into `phrases`) |
| Moscow SERP domains | `phrase`, `freq_world`, `freq_exact`, `results`, `position`, `domain` | `serp`, `serp_domains`, `serp_by_domain` |
| Morphology dictionary | `word`, `lemma` | `words` |

## 1. Start ClickHouse

```bash
cp .env.example .env
# edit .env: set CH_DATA_DIR, CH_LOG_DIR, CH_IMPORT_DIR, CLICKHOUSE_PASSWORD
docker compose up -d
```

On first start, `sql/01_schema.sql` initializes all v2 tables automatically.

## 2. Load base tables

Set shell variables from `.env` and run `clickhouse-client` inside the container:

```bash
set -a; source .env; set +a
ch() {
  docker exec "$CH_CONTAINER_NAME" clickhouse-client \
    --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --database "$CLICKHOUSE_DB" \
    --query "$1"
}
```

### 2.1 Morphology (`words`)

```bash
ch "
INSERT INTO words
SELECT word, lemma
FROM file('/data/buk_words.parquet', Parquet)
"
```

### 2.2 SERP positions (`serp_domains`) and SERP summary (`serp`)

From TSV (`SERP213.tsv`) or pre-converted Parquet (`serp213_by_phrase.parquet`):

```bash
# Positions ordered by phrase
ch "
INSERT INTO serp_domains
SELECT lowerUTF8(phrase), toUInt8(position), trimBoth(domain)
FROM file('/data/SERP213.tsv', TabSeparatedRaw,
          'phrase String, freq_world UInt64, freq_exact UInt64, results UInt64, position UInt8, domain String')
SETTINGS max_threads = 16, max_insert_block_size = 1048576
"

# Per-phrase SERP summary
ch "
INSERT INTO serp
SELECT
    lowerUTF8(phrase) AS phrase,
    any(freq_world),
    any(freq_exact),
    any(results),
    toUInt8(count())
FROM file('/data/SERP213.tsv', TabSeparatedRaw,
          'phrase String, freq_world UInt64, freq_exact UInt64, results UInt64, position UInt8, domain String')
GROUP BY phrase
SETTINGS max_threads = 16, max_bytes_before_external_group_by = 16000000000
"
```

### 2.3 Regional Moscow frequencies (`buk_msk`) + full corpus (`phrases`)

```bash
ch "
CREATE TABLE IF NOT EXISTS buk_msk (phrase String, freq_msk_exact UInt64)
ENGINE = MergeTree ORDER BY phrase
"
ch "
INSERT INTO buk_msk
SELECT lowerUTF8(phrase), freq_msk_exact
FROM file('/data/buk_msk.parquet', Parquet)
"
ch "
CREATE OR REPLACE DICTIONARY buk_dict (phrase String, freq_msk_exact UInt64)
PRIMARY KEY phrase
SOURCE(CLICKHOUSE(TABLE 'buk_msk' DB '$CLICKHOUSE_DB' USER '$CLICKHOUSE_USER' PASSWORD '$CLICKHOUSE_PASSWORD' HOST 'localhost' PORT 9000))
LAYOUT(HASHED()) LIFETIME(0)
"
ch "
INSERT INTO phrases
SELECT
    lowerUTF8(phrase),
    toUInt32(freq_world),
    toUInt32(freq_world_exact),
    toUInt32(dictGetOrDefault('${CLICKHOUSE_DB}.buk_dict', 'freq_msk_exact', lowerUTF8(phrase), toUInt64(0)))
FROM file('/data/keywords.tsv', TabSeparatedRaw, 'phrase String, freq_world UInt64, freq_world_exact UInt64')
SETTINGS max_threads = 16, max_insert_block_size = 1048576
"
```

## 3. Build derived tables and indexes (`optimize.sh`)

Run the checkpointed optimization pipeline inside `tmux` so it survives SSH disconnects. It merges any Moscow phrases missing from the world dump, builds `serp_by_domain`, `phrases_active`, and `lemma_postings`, writes `schema_version = 2` to `dataset_meta`, and runs `EXPLAIN` verification:

```bash
chmod +x optimize.sh
tmux new-session -d -s bukvarix-ch './optimize.sh 2>&1 | tee -a optimize.log'
```

## 4. Clean up temporary import objects

After verifying row counts and queries (`bukvarix stats`, `bukvarix freq`, `bukvarix search`, `bukvarix serp`), drop the temporary dictionary and staging table:

```bash
ch "DROP DICTIONARY IF EXISTS buk_dict"
ch "DROP TABLE IF EXISTS buk_msk SYNC"
```

Optional: record the dump date in `dataset_meta`:

```bash
ch "INSERT INTO dataset_meta (key, value) VALUES ('data_date', 'YYYY-MM-DD')"
```
