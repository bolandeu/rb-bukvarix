-- Bukvarix ClickHouse schema (v2)
-- Designed for portable self-hosted deployments.

CREATE DATABASE IF NOT EXISTS sem;

-- 0. Metadata (schema version, dataset date)
CREATE TABLE IF NOT EXISTS sem.dataset_meta
(
    key        String,
    value      String,
    updated_at DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY key;

-- 1. Full phrase corpus (world + Moscow exact frequency, lowercase)
CREATE TABLE IF NOT EXISTS sem.phrases
(
    phrase           String,
    freq_world       UInt32,
    freq_world_exact UInt32,
    freq_msk_exact   UInt32,
    INDEX idx_phrase phrase TYPE tokenbf_v1(32768, 3, 0) GRANULARITY 4
)
ENGINE = MergeTree
ORDER BY phrase
SETTINGS index_granularity = 8192;

-- 2. Hot layer: phrases with Moscow demand OR SERP data, ordered by frequency rank (phrase_id)
CREATE TABLE IF NOT EXISTS sem.phrases_active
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
SETTINGS index_granularity = 8192;

-- 3. Inverted lemma index over phrases_active for sub-second Wordstat-like search
CREATE TABLE IF NOT EXISTS sem.lemma_postings
(
    lemma     String,
    phrase_id UInt32
)
ENGINE = MergeTree
ORDER BY (lemma, phrase_id)
SETTINGS index_granularity = 8192;

-- 4. SERP summary per phrase
CREATE TABLE IF NOT EXISTS sem.serp
(
    phrase     String,
    freq_world UInt64,
    freq_exact UInt64,
    results    UInt64,
    n_results  UInt8
)
ENGINE = MergeTree
ORDER BY phrase
SETTINGS index_granularity = 8192;

-- 5. SERP domain positions ordered by phrase
CREATE TABLE IF NOT EXISTS sem.serp_domains
(
    phrase   String,
    position UInt8,
    domain   String
)
ENGINE = MergeTree
ORDER BY (phrase, position)
SETTINGS index_granularity = 8192;

-- 6. SERP domain positions ordered by domain (for site, synonyms, expand, gap)
CREATE TABLE IF NOT EXISTS sem.serp_by_domain
(
    domain   String,
    phrase   String,
    position UInt8
)
ENGINE = MergeTree
ORDER BY (domain, phrase)
SETTINGS index_granularity = 8192;

-- 7. Morphology dictionary: word -> lemma
CREATE TABLE IF NOT EXISTS sem.words
(
    word  String,
    lemma String
)
ENGINE = MergeTree
ORDER BY word
SETTINGS index_granularity = 8192;
