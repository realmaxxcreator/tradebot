# Runbook

## 1. Install
Requirements: 64-bit machine, 8 GB RAM recommended, 10 GB disk, Docker Desktop (or Docker Engine on
Linux), stable internet with Binance reachable: `curl https://fapi.binance.com/fapi/v1/ping` → `{}`.

```bash
cp .env.example .env          # set TB_DB_PASSWORD, TB_DASHBOARD_PASSWORD, TB_BACKUP_PASSPHRASE
docker compose build
docker compose up -d db
docker compose run --rm cli migrate
```
Own computer: Docker Desktop → "Start when you sign in"; OS sleep → Never; laptop lid → do nothing.
Linux server: `./scripts/setup_vps.sh` does Docker, firewall and NTP.

## 2. Run every test
```bash
docker compose run --rm --entrypoint pytest cli -q                       # unit tests (DB tests skip)
set -a; . ./.env; set +a
docker compose exec db createdb -U tradebot tradebot_test                 # once
docker compose run --rm -e TB_TEST_DATABASE_URL=postgresql://tradebot:$TB_DB_PASSWORD@db:5432/tradebot_test \
  --entrypoint pytest cli -q                                              # everything (~6 min)
```

## 3. Data and research
```bash
docker compose run --rm cli download --days 365
docker compose run --rm cli quality              # must print OK per symbol/timeframe
docker compose run --rm cli backfill-derivs
docker compose up -d collector                   # starts M2 data; order-flow/book history begins now
docker compose run --rm cli research             # see docs/RESEARCH.md
```

## 4. Paper trading
Set `TB_ACTIVE_STRATEGY` in `.env` to a CANDIDATE, then:
```bash
docker compose up -d paper watchdog backup dashboard
docker compose logs -f paper
```
Daily: dashboard or `status`. Weekly: `paper-report`. After 30 days: `acceptance`.

## 5. Testnet
1. Log in at https://demo.binance.com, open futures, create an API key (API Management). Use this
   account only for the bot (unknown positions are closed at startup).
2. Account in **one-way** position mode (default). The bot sets 2x leverage and isolated margin itself.
3. `.env`: `TB_TESTNET_API_KEY=…`, `TB_TESTNET_API_SECRET=…`. Never put production keys here.
4. `docker compose --profile testnet up -d testnet` and watch `docker compose logs -f testnet`:
   the first lines must say `reconciliation: ok`.
5. Prove the engine once by hand (record results in the acceptance report):
   - an entry with stop and target visible on the testnet UI;
   - `close BTCUSDT` closes it; `kill --flatten` closes all;
   - stop the container mid-position, close the position on the website, start again → booked as
     `closed_while_offline`;
   - `exec-report` shows slippage, latency, rejections.

## 6. Alerts
Telegram: talk to @BotFather → `/newbot` → token into `TB_TELEGRAM_BOT_TOKEN`; send your bot a
message; open `https://api.telegram.org/bot<token>/getUpdates` → `chat.id` into `TB_TELEGRAM_CHAT_ID`.
You get: startup + reconciliation result, every open/close, risk-limit halts, repeated errors,
missing protection, stale heartbeat/data (watchdog), daily summary.

## 7. Operating controls
| Situation | Command (or dashboard button) |
|---|---|
| Stop new trades | `kill` |
| Stop and close everything | `kill --flatten` |
| Close one position | `close BTCUSDT` |
| Something is very wrong | `emergency` (halt + close all + entries off) |
| Pause one strategy | `pause momentum` / `unpause momentum` |
| Halted after drawdown / weekly loss | understand why, then `reset-risk` |
| Leftover orders | `cancel-orders` |
| Leave testnet | `switch-to-paper`, then `docker compose stop testnet` and `up -d paper` |

## 8. Recovery
- **Crash / reboot**: services restart themselves (`restart: unless-stopped`). On start the trader
  reloads state and reconciles; entries stay off until reconciliation is `ok`.
- **Reconciliation not ok**: `status` shows why. Typical: an order still UNKNOWN (wait one minute, it
  retries), hedge mode on (switch to one-way on the website), API key invalid.
- **Database down**: trader cycles fail and alert; nothing is traded; it resumes when the DB is back.
- **Exchange/network down**: data becomes stale → entries blocked; protective orders on the exchange
  keep testnet positions safe meanwhile.

## 9. Backups
The `backup` service writes `backups/tradebot_*.sql.gz.enc` daily (AES-256, 14 kept).
Restore (into a fresh database):
```bash
set -a; . ./.env; set +a
openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TB_BACKUP_PASSPHRASE -in backups/<file>.sql.gz.enc \
  | gunzip | docker compose exec -T db psql -U tradebot tradebot
```
Restore drill in one command (fresh backup → throwaway database → table count compared → dropped):
```bash
docker compose run --rm --entrypoint sh backup /scripts/restore_drill.sh   # must end with RESTORE DRILL: PASS
```
Alert check: `docker compose run --rm cli alert-test` (must arrive in Telegram).

## 10. Security checklist
- `.env` is never committed (CI checks). Testnet and production keys are separate; production keys do
  not exist in this build.
- On Binance, restrict the API key to your server IP and never enable withdrawals.
- Dashboard: password + bound to 127.0.0.1; reach a server through an SSH tunnel only.
- Logs redact keys and signatures. Operator actions are in `audit_log`.
- CI runs `pip-audit` on the locked dependencies.

## 11. Upgrades
Replace the files, `docker compose build`, `docker compose run --rm cli migrate`,
`docker compose up -d`. Migrations are idempotent and versioned in `schema_migrations`.
