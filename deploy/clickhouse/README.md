# ClickHouse deployment for `rb-bukvarix`

Portable Docker Compose stack and schema/migration scripts for self-hosting the ClickHouse backend of `rb-bukvarix` on any Linux/macOS server.

## Quick start

1. Copy `.env.example` to `.env` and set your own storage paths, memory limit, and password:
   ```bash
   cp .env.example .env
   $EDITOR .env
   ```
2. Start ClickHouse:
   ```bash
   docker compose up -d
   ```
3. (Optional) To expose ClickHouse on a private VPN/Tailscale interface instead of `127.0.0.1`, set `CH_BIND_HOST=<private-vpn-ip>` in `.env` (never bind `0.0.0.0` on a public server). Note: rootless Docker does not allow binding the same host port on two interfaces simultaneously.
4. To import raw TSV/Parquet dumps into a fresh database, follow [IMPORT.md](IMPORT.md).
5. To upgrade an existing v1 database (`phrases`, `serp`, `serp_domains`, `words`, optional `buk_msk`) to the optimized v2 schema (`UInt32` frequencies, `tokenbf_v1`, `serp_by_domain`, `phrases_active`, `lemma_postings`):
   ```bash
   chmod +x optimize.sh
   tmux new-session -d -s bukvarix-ch './optimize.sh 2>&1 | tee -a optimize.log'
   ```

## Migrating to another server

1. Stop the container (`docker compose down`).
2. Copy `CH_DATA_DIR` to the new server.
3. Copy `deploy/clickhouse/`, create a new `.env` pointing `CH_DATA_DIR` to the copied data, and run `docker compose up -d`.
4. Update the client URL via `BUKVARIX_CH_URL` or `bukvarix db set-clickhouse <url>`.
