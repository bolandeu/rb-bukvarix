#!/usr/bin/env bash
# Checkpointed ClickHouse v1 -> v2 optimization pipeline for rb-bukvarix.
# Safe to run inside tmux/screen; skips completed steps via .state/ markers.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

CONTAINER="${CH_CONTAINER_NAME:-bukvarix-clickhouse}"
DB="${CLICKHOUSE_DB:-sem}"
USER="${CLICKHOUSE_USER:-bukvarix}"
PASS="${CLICKHOUSE_PASSWORD:?CLICKHOUSE_PASSWORD must be set in .env or environment}"
STATE_DIR="${CH_STATE_DIR:-$SCRIPT_DIR/.state}"
mkdir -p "$STATE_DIR"

ch() {
  docker exec "$CONTAINER" clickhouse-client \
    --user "$USER" \
    --password "$PASS" \
    --database "$DB" \
    --query "$1"
}

step() {
  echo ""
  echo "============================================================"
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
  echo "============================================================"
}

done_flag() { [ -f "$STATE_DIR/$1" ]; }
mark_done() { touch "$STATE_DIR/$1"; }

# ---------------------------------------------------------------------------
# Step 1: dataset_meta table
# ---------------------------------------------------------------------------
if ! done_flag "01_dataset_meta"; then
  step "Step 1/6: Ensure dataset_meta table"
  ch "
    CREATE TABLE IF NOT EXISTS dataset_meta
    (
        key        String,
        value      String,
        updated_at DateTime DEFAULT now()
    )
    ENGINE = ReplacingMergeTree(updated_at)
    ORDER BY key
  "
  mark_done "01_dataset_meta"
else
  echo "[skip] 01_dataset_meta"
fi

# ---------------------------------------------------------------------------
# Step 2: Rebuild phrases -> phrases_v2 (UInt32, lowerUTF8, tokenbf_v1, +buk_msk)
# ---------------------------------------------------------------------------
if ! done_flag "02_phrases_v2"; then
  step "Step 2/6: Rebuild phrases (UInt32, lowerUTF8, drop idx_ngram, merge missing buk_msk)"

  OLD_PHRASES_CNT="$(ch "SELECT count() FROM phrases")"
  echo "Current phrases rows: $OLD_PHRASES_CNT"

  if ! done_flag "02a_phrases_v2_copied"; then
    ch "DROP TABLE IF EXISTS phrases_v2"
    ch "
      CREATE TABLE phrases_v2
      (
          phrase           String,
          freq_world       UInt32,
          freq_world_exact UInt32,
          freq_msk_exact   UInt32,
          INDEX idx_phrase phrase TYPE tokenbf_v1(32768, 3, 0) GRANULARITY 4
      )
      ENGINE = MergeTree
      ORDER BY phrase
      SETTINGS index_granularity = 8192
    "

    echo "[$(date '+%H:%M:%S')] Copying existing phrases into phrases_v2..."
    ch "
      INSERT INTO phrases_v2
      SELECT
          lowerUTF8(phrase) AS phrase,
          toUInt32(freq_world),
          toUInt32(freq_world_exact),
          toUInt32(freq_msk_exact)
      FROM phrases
      SETTINGS max_threads = 16, max_insert_block_size = 1048576
    "
    mark_done "02a_phrases_v2_copied"
  else
    echo "[skip] 02a_phrases_v2_copied (phrases_v2 already populated)"
  fi

  HAS_BUK_MSK="$(ch "SELECT count() FROM system.tables WHERE database = currentDatabase() AND name = 'buk_msk'")"
  if [ "$HAS_BUK_MSK" = "1" ]; then
    echo "[$(date '+%H:%M:%S')] Appending missing Moscow phrases from buk_msk..."
    ch "
      INSERT INTO phrases_v2
      SELECT
          lowerUTF8(b.phrase) AS phrase,
          toUInt32(0) AS freq_world,
          toUInt32(0) AS freq_world_exact,
          toUInt32(b.freq_msk_exact) AS freq_msk_exact
      FROM buk_msk AS b
      LEFT ANTI JOIN phrases AS p ON b.phrase = p.phrase
      SETTINGS join_algorithm = 'grace_hash', grace_hash_join_initial_buckets = 64, max_threads = 16
    "
  fi

  NEW_PHRASES_CNT="$(ch "SELECT count() FROM phrases_v2")"
  NEW_MSK_CNT="$(ch "SELECT countIf(freq_msk_exact > 0) FROM phrases_v2")"
  echo "phrases_v2 rows: $NEW_PHRASES_CNT (msk > 0: $NEW_MSK_CNT)"

  if [ "$NEW_PHRASES_CNT" -lt "$OLD_PHRASES_CNT" ]; then
    echo "ERROR: phrases_v2 has fewer rows ($NEW_PHRASES_CNT) than phrases ($OLD_PHRASES_CNT). Aborting swap." >&2
    exit 1
  fi

  echo "[$(date '+%H:%M:%S')] Swapping phrases <-> phrases_v2..."
  ch "EXCHANGE TABLES phrases AND phrases_v2"
  echo "[$(date '+%H:%M:%S')] Dropping old phrases_v2..."
  ch "DROP TABLE phrases_v2 SYNC"

  mark_done "02_phrases_v2"
else
  echo "[skip] 02_phrases_v2"
fi

# ---------------------------------------------------------------------------
# Step 3: Build serp_by_domain (ORDER BY domain, phrase)
# ---------------------------------------------------------------------------
if ! done_flag "03_serp_by_domain"; then
  step "Step 3/6: Build serp_by_domain (ORDER BY domain, phrase)"
  ch "DROP TABLE IF EXISTS serp_by_domain_new"
  ch "
    CREATE TABLE serp_by_domain_new
    (
        domain   String,
        phrase   String,
        position UInt8
    )
    ENGINE = MergeTree
    ORDER BY (domain, phrase)
    SETTINGS index_granularity = 8192
  "

  if docker exec "$CONTAINER" test -f /data/serp213_by_domain.parquet; then
    echo "[$(date '+%H:%M:%S')] Loading serp_by_domain from /data/serp213_by_domain.parquet..."
    ch "
      INSERT INTO serp_by_domain_new
      SELECT
          coalesce(domain, '') AS domain,
          lowerUTF8(coalesce(phrase, '')) AS phrase,
          toUInt8(coalesce(position, 0)) AS position
      FROM file('/data/serp213_by_domain.parquet', Parquet)
      WHERE domain IS NOT NULL AND phrase IS NOT NULL
      SETTINGS max_threads = 16, max_insert_block_size = 1048576
    "
  else
    echo "[$(date '+%H:%M:%S')] Building serp_by_domain from serp_domains..."
    ch "
      INSERT INTO serp_by_domain_new
      SELECT domain, lowerUTF8(phrase), position
      FROM serp_domains
      SETTINGS max_threads = 16, max_bytes_before_external_sort = 16000000000
    "
  fi

  SBD_CNT="$(ch "SELECT count() FROM serp_by_domain_new")"
  SD_CNT="$(ch "SELECT count() FROM serp_domains")"
  echo "serp_by_domain_new rows: $SBD_CNT (serp_domains: $SD_CNT)"

  ch "DROP TABLE IF EXISTS serp_by_domain SYNC"
  ch "RENAME TABLE serp_by_domain_new TO serp_by_domain"

  mark_done "03_serp_by_domain"
else
  echo "[skip] 03_serp_by_domain"
fi

# ---------------------------------------------------------------------------
# Step 4: Build hot layer phrases_active (freq_msk_exact > 0 OR has_serp = 1)
# ---------------------------------------------------------------------------
if ! done_flag "04_phrases_active"; then
  step "Step 4/6: Build phrases_active (hot layer, ranked by freq_msk_exact DESC)"
  ch "DROP TABLE IF EXISTS phrases_active_new"
  ch "
    CREATE TABLE phrases_active_new
    (
        phrase_id        UInt32,
        phrase           String,
        freq_world       UInt32,
        freq_world_exact UInt32,
        freq_msk_exact   UInt32,
        has_serp         UInt8,
        results          UInt32,
        INDEX idx_phrase phrase TYPE tokenbf_v1(32768, 3, 0) GRANULARITY 4
    )
    ENGINE = MergeTree
    ORDER BY phrase_id
    SETTINGS index_granularity = 8192
  "

  echo "[$(date '+%H:%M:%S')] Populating phrases_active_new via streaming merge join..."
  ch "
    INSERT INTO phrases_active_new
    SELECT
        toUInt32(rowNumberInAllBlocks() + 1) AS phrase_id,
        phrase,
        freq_world,
        freq_world_exact,
        freq_msk_exact,
        has_serp,
        results
    FROM (
        SELECT
            if(p.phrase != '', p.phrase, s.phrase) AS phrase,
            toUInt32(if(p.phrase != '', p.freq_world, s.freq_world)) AS freq_world,
            toUInt32(if(p.phrase != '', p.freq_world_exact, s.freq_exact)) AS freq_world_exact,
            toUInt32(p.freq_msk_exact) AS freq_msk_exact,
            toUInt8(if(s.phrase != '', 1, 0)) AS has_serp,
            toUInt32(s.results) AS results
        FROM phrases AS p
        FULL OUTER JOIN serp AS s ON p.phrase = s.phrase
        WHERE p.freq_msk_exact > 0 OR s.phrase != ''
        ORDER BY freq_msk_exact DESC, freq_world DESC, phrase ASC
    )
    SETTINGS
        join_algorithm = 'full_sorting_merge',
        max_bytes_before_external_sort = 16000000000,
        max_insert_threads = 1,
        max_threads = 16
  "

  PA_CNT="$(ch "SELECT count() FROM phrases_active_new")"
  echo "phrases_active_new rows: $PA_CNT"

  ch "DROP TABLE IF EXISTS phrases_active SYNC"
  ch "RENAME TABLE phrases_active_new TO phrases_active"

  mark_done "04_phrases_active"
else
  echo "[skip] 04_phrases_active"
fi

# ---------------------------------------------------------------------------
# Step 5: Build lemma_postings over phrases_active using words_dict
# ---------------------------------------------------------------------------
if ! done_flag "05_lemma_postings"; then
  step "Step 5/6: Build lemma_postings over phrases_active"

  ch "
    CREATE OR REPLACE DICTIONARY words_dict
    (
        word  String,
        lemma String
    )
    PRIMARY KEY word
    SOURCE(CLICKHOUSE(
        TABLE 'words'
        DB '$DB'
        USER '$USER'
        PASSWORD '$PASS'
        HOST 'localhost'
        PORT 9000
    ))
    LAYOUT(HASHED())
    LIFETIME(0)
  "

  ch "DROP TABLE IF EXISTS lemma_postings_new"
  ch "
    CREATE TABLE lemma_postings_new
    (
        lemma     String,
        phrase_id UInt32
    )
    ENGINE = MergeTree
    ORDER BY (lemma, phrase_id)
    SETTINGS index_granularity = 8192
  "

  echo "[$(date '+%H:%M:%S')] Building lemma_postings_new..."
  ch "
    INSERT INTO lemma_postings_new
    SELECT
        lemma,
        phrase_id
    FROM (
        SELECT
            phrase_id,
            arrayDistinct(
                arrayMap(
                    w -> dictGetOrDefault('${DB}.words_dict', 'lemma', w, w),
                    extractAll(phrase, '[a-zа-яё0-9]+')
                )
            ) AS lemmas
        FROM phrases_active
    )
    ARRAY JOIN lemmas AS lemma
    WHERE length(lemma) > 0
    SETTINGS
        max_threads = 16,
        max_bytes_before_external_sort = 16000000000,
        max_insert_block_size = 1048576
  "

  LP_CNT="$(ch "SELECT count() FROM lemma_postings_new")"
  echo "lemma_postings_new rows: $LP_CNT"

  ch "DROP TABLE IF EXISTS lemma_postings SYNC"
  ch "RENAME TABLE lemma_postings_new TO lemma_postings"

  mark_done "05_lemma_postings"
else
  echo "[skip] 05_lemma_postings"
fi

# ---------------------------------------------------------------------------
# Step 6: Update metadata & verify
# ---------------------------------------------------------------------------
step "Step 6/6: Update dataset_meta and verify"

ch "
  INSERT INTO dataset_meta (key, value) VALUES
    ('schema_version', '2')
"

echo ""
echo "--- Table sizes ---"
ch "
  SELECT
      name,
      engine,
      total_rows,
      formatReadableSize(total_bytes) AS size
  FROM system.tables
  WHERE database = currentDatabase()
  ORDER BY total_bytes DESC
  FORMAT PrettyCompact
"

echo ""
echo "--- EXPLAIN: hasToken on phrases ---"
ch "EXPLAIN indexes = 1 SELECT count() FROM phrases WHERE hasToken(phrase, 'растаможка') AND hasToken(phrase, 'авто')"

echo ""
echo "--- Benchmark: lemma_postings + phrases_active ---"
ch "
  SELECT p.phrase, p.freq_msk_exact, p.freq_world, p.has_serp
  FROM phrases_active AS p
  WHERE p.phrase_id IN (
      SELECT phrase_id
      FROM lemma_postings
      WHERE lemma IN ('растаможка', 'авто')
      GROUP BY phrase_id
      HAVING count() = 2
  )
  ORDER BY p.freq_msk_exact DESC
  LIMIT 5
  FORMAT PrettyCompact
"

echo ""
echo "--- Benchmark: serp_by_domain ---"
ch "
  SELECT domain, count() AS phrases_cnt
  FROM serp_by_domain
  WHERE domain = 'avito.ru'
  GROUP BY domain
  FORMAT PrettyCompact
"

mark_done "06_finalize"
echo ""
echo "[$(date '+%Y-%m-%d %H:%M:%S')] ALL STEPS COMPLETED SUCCESSFULLY."
