# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Two independent Telegram bots for a VPN-subscription service (Remnawave panel + YooKassa payments), a shared package holding everything both bots need, and a Go backend for the customer website:

- `admin_bot/` — operator-facing aiogram bot: manage Remnawave users/hosts/nodes/squads, promo codes, broadcasts, node/squad monitoring, backups. Entrypoint `admin_bot/main.py`.
- `user_bot/` — customer-facing aiogram bot: signup, subscription purchase via YooKassa, referrals, promo codes, device setup instructions. Two runtime entrypoints against the same codebase: `user_bot/bot.py` (long-polling) and `user_bot/run_webhook.py` (aiohttp server receiving YooKassa payment webhooks at `/webhook-yookassa`).
- `shared/` — installable package (`tgvpn-shared`, imported as `tgvpn_shared`) holding the Postgres repository layer, the Remnawave client, the settings model, and squad-placement logic. See Architecture below.
- `web/` — customer web cabinet, **Go**: JSON API plus the site itself, on one origin. Replaced the FastAPI + static-JS MVP outright. Entrypoint `web/cmd/server`. See `web/README.md`.
- `vpncheck/` — server checker, **Go**, a separate module with Xray compiled in: connects to every server in a subscription the way the app does and writes a log per server, for operators on a server and customers on macOS/Windows. Can send its report into the customer's support ticket with nothing but their subscription link. `vpncheck-app` (`cmd/vpncheck-app` over `internal/app`) is the same check for customers: one page with a link field, the subscription's status from the site, and send/save/copy buttons, in a Wails window on macOS/Windows and the browser on Linux. **vpncheck is published as its own public repository**, github.com/RuNick7/vpn-check (module path `github.com/RuNick7/vpn-check`, MIT): this directory is the source, `vpncheck/publish.sh` copies it there as committed, and that repository's GitHub Actions test on three systems, build the .dmg/.exe and publish releases on a `v*` tag. Everything under `vpncheck/` is therefore public — no hostnames, IPs, keys or notes from this repo's private side go into it. See `vpncheck/README.md`.

The overhaul is running in strictly sequential phases, each tested and deployed before the next begins. Phase 0 (webhook security fix), Phase 1 (SQLite → Postgres, Docker), and Phase 2 (this refactor) are done. Comments referencing "Phase N" mean this sequence.

**Two numbering schemes collide in this repo.** The original master plan's Phase 3 is the Go website and its Phase 4 is a continuous security audit. Separately, the FREE-tier/LTE-quota work shipped later also took the name "Phase 3" (see `docs/phase3-free-lte-rollout.md`), and comments in `migrations/0001_init.up.sql` and `vpn_service._panel_username` call the identity rework "Phase 4". When a comment says "Phase 4", it means the identity rework, not the audit.

## Commands

### Setup
```bash
pip install -r requirements-dev.txt   # runtime deps + editable shared/ + pytest
cp .env.example .env                  # then fill in real values
```

### Running locally (no Docker)
Requires `.env` at repo root and a reachable Postgres (`DATABASE_URL`):
```bash
python run_all.py                 # all three processes, supervised
```
Or one at a time, which is what `run_all.py` shells out to:
```bash
python admin_bot/main.py
python user_bot/bot.py            # polling
python user_bot/run_webhook.py    # YooKassa webhook receiver
```
Each entrypoint calls `settings.require(...)` first, so a missing variable fails immediately with a readable message instead of a traceback from deep inside aiogram.

`run_all.py` uses **child processes, not threads** — both bots name their internal package `app`, so one interpreter can't host both (see the pytest note below). If any child exits, the launcher stops the rest rather than leaving a half-running deployment.

### Full stack via Docker Compose
```bash
docker compose up -d              # postgres + migrate + `bots` (all three in one container)
```
To run the three bots as separate services instead — for restarting or tailing one without touching the others:
```bash
docker compose --profile separate up -d admin_bot user_bot user_bot_webhook
```
**Never run both at once**: two pollers on one Telegram token fight over updates, and both bind the webhook port.

Every image is built with the **repo root** as build context (`docker-compose.yml` sets `context: .`), because each needs to `COPY shared/` alongside the bot directories.

### Database migrations
Plain SQL files in `migrations/`, golang-migrate format (`NNNN_name.up.sql` / `.down.sql`). Applied via the `migrate/migrate` Docker image — either `docker compose up migrate`, or directly:
```bash
docker run --rm --network tg_vpn_default -v "$(pwd)/migrations:/migrations" migrate/migrate \
  -path=/migrations -database "postgresql://tgvpn:tgvpn@localhost:5433/tgvpn?sslmode=disable" up
```
(On Windows Git Bash, prefix with `MSYS_NO_PATHCONV=1` or the `-v` path gets mangled.)

### Tests

Most tests need no database. Only `shared/tests/db/` does:
```bash
python -m pytest tests/ user_bot/tests/ shared/tests/ --ignore=shared/tests/db -v   # no Postgres needed
docker compose up -d postgres                                                       # required below
python -m pytest shared/tests/db/ -v
```
The DB tests connect to `127.0.0.1:5433` (the compose service's published port, not the internal `postgres` hostname bots use inside the compose network), and `shared/tests/db/conftest.py` truncates every table before each test — they assume a local/CI database with no real data.

**Do not add `admin_bot` to the same pytest run as `user_bot`/`shared`.** Both bots use `app.*` as their internal top-level package name; each has a `conftest.py` that inserts its own directory onto `sys.path`, and collecting both in one process makes `import app...` resolve ambiguously. Run admin_bot's own suite separately:
```bash
cd admin_bot && python -m pytest tests/ -v
```
The root `tests/` directory holds tests for code that belongs to neither bot (currently `run_all.py`), and must stay free of `admin_bot`/`user_bot` imports for the same reason.

The website is a separate Go module with its own suite, plus a small Node one for
the frontend's pure helpers:
```bash
cd web && go test ./...
cd web && node --test jstest/*.test.mjs
```
(The glob, not the directory: newer Node releases read the argument as a pattern and fail on a bare directory -- seen on Node 23.)
The support store's tests in `internal/api` also run against Postgres when
`TEST_DATABASE_URL` names a disposable database, and skip otherwise.
`web/package.json` exists only to mark `frontend/assets/js` as ES modules so the
Node runner can import the same files the browser loads. There is no build step
and no dependency tree.

vpncheck is its own module too. Its `internal/check` tests start real Xray servers on
127.0.0.1 (REALITY, Hysteria2, ...), so they take a few seconds:
```bash
cd vpncheck && go test ./...
cd vpncheck && ./build.sh        # CLI and app for every platform, and the node agent, into dist/ (the macOS app only on a Mac)
```

## Architecture

### `shared/` — the code both bots use

Anything used by both bots belongs here, not duplicated on each side. Four modules:

**`db/`** — the **only** sanctioned way either bot touches Postgres. New DB access goes through a repository, not ad hoc queries in handler code.

- `pool.py` — one lazily-created asyncpg pool per process, from `DATABASE_URL`.
- `UserRepository` — the `users` table: signup, subscription extension, referrals (`award_referral` is atomic: a referrer is only credited once), admin-side upsert helpers, plus the reminder/nurture-campaign queries.
- `PaymentRepository` — YooKassa payment status. `claim_payment_processing` is an atomic `INSERT ... ON CONFLICT ... WHERE ...` claim that prevents a retried/duplicate webhook delivery from crediting a payment twice.
- `PromoRepository` — promo codes. `try_claim_promo_usage`/`release_promo_usage` atomically claim a code before crediting, and roll back the claim if crediting fails, so a one-time code can't be redeemed by two users racing each other.
- `EventRepository` — click telemetry (`bot_events`).
- `EnforcementRepository` — what the squad monitors did (`enforcement_events`), so the daily report can total a day's blocks and demotions. The monitors used to message the admin chat on every pass that changed anything, which at a five-minute interval is a notification per routine cut-off; only failures interrupt now. A table rather than in-process counters because admin_bot restarts on every deploy.
- `SupportAssistRepository` — answers the support account has sent (`support_assist_examples`), scrubbed of anything personal, and full-text search (Russian) for the ones closest to a new question; see Reply drafts below.
- `AdminOperatorRepository` — admin-panel roles (table `admin_operators`; historically called `users` in admin_bot's own SQLite file — renamed to stop colliding with the customer-identity `users` table).

Repository methods take/return **Unix epoch seconds (`int`)** for timestamp fields even though the underlying columns are `TIMESTAMPTZ` — this matches the arithmetic used throughout both bots' handlers (`now_ts + N * 86400`, `sub_ends > now_ts`, ...). Conversion happens in the SQL itself (`to_timestamp($1)` / `EXTRACT(EPOCH FROM ...)::bigint`), not in Python.

**Identity is `users.id` (UUID), not `telegram_id`.** A person can exist, hold a subscription and pay with no Telegram account at all — that is what the website needs. `shared/tgvpn_shared/identity.py` owns the two decisions this rests on: what a user is called in the panel, and what merging two accounts produces.

- **Panel naming.** New accounts are named `u-<uuid16>` (`panel_username_for`). Accounts created before the rework are named `str(telegram_id)` and are **never renamed** — a bulk rename against a live panel is not worth the risk. `vpn_service.resolve_panel_user` tries the stored `remnawave_uuid`, then `remnawave_username`, then the legacy name, and backfills the first two on a legacy hit, so that path retires one user at a time.
- **Payments** carry both `user_id` (ours) and `telegram_id` in YooKassa metadata. The webhook prefers `user_id`: it is the only handle a website account has, and `get_user_by_uuid` follows `merged_into`, so a payment started before a merge still credits the surviving row.
- **Merging.** `t.me/<bot>?start=link_<token>` is the handshake; `user_bot/handlers/account_link.py` is the bot end. The Telegram-side row survives (because `promo_usage.telegram_id` still references `users(telegram_id)`), and **days add up** — remaining time from both sides, summed onto now. The absorbed row keeps `merged_into` set; its leftover panel profile is expired, or adopted when the survivor had none.

`promo_usage` is keyed by `users.id` too, so a website account can redeem codes — that is what makes gift *links* possible (`settings.gift_link`), alongside the code you paste into the bot. Both routes redeem the same code, so a gift is still single-use. `telegram_id` survives on the row for support to recognise, but nothing keys on it. Still Telegram-only: admin_bot's operator table, which is correct — operators only ever arrive from Telegram.

**`remnawave/`** — one async panel client (`RemnawaveClient`), used by both bots. It handles either auth mode: a static `REMNAWAVE_TOKEN`/`REMNAWAVE_API_KEY` (interchangeable aliases), or `REMNAWAVE_USERNAME`+`REMNAWAVE_PASSWORD` login with a cached token and one automatic re-login on a 401. A 401 against a *static* token is a config error and surfaces instead of retrying. HTTP failures are normalized onto an error hierarchy — catch `UserNotFoundError` rather than matching on message strings.

Note `remnawave_api` (the SDK this project imports, for its request/response models) and `remnawave` (a separate, similarly-named package, **not** a dependency here) are different packages — don't confuse them when reading docs.

**`settings.py`** — one `pydantic-settings` model over the root `.env`, reached via `get_settings()`. Every field is optional; entrypoints assert what they need with `settings.require("user_bot_token", ...)`. `ADMIN_IDS` is deliberately stored as a raw string and split in the `admin_ids` property: typing it as `list[int]` makes pydantic-settings JSON-decode the env value before any validator runs, which crashed the bot on a plain `ADMIN_IDS=1,2`.

**`squads.py`** — which of three squads a user belongs in: **paid** (`PAID_SQUAD_NAME`, default `internal`), **FREE**, **LTE**. None of them is about capacity — they describe entitlement, and load is spread by balancers in front of the nodes. Nothing here creates squads; an operator manages them in the panel, and a missing FREE or paid squad raises `SquadResolutionError` rather than degrading (a missing paid squad means paying customers get nothing, with silence as the only symptom).

Users used to be distributed across `internal-1..N` with a per-squad cap, which also required a workaround that re-read up to 200 users five seconds after creating a squad. All of that is gone.

### admin_bot structure

- **Authorization is a middleware, not a per-handler call.** `app/middlewares/admin_auth.py` is attached to the admin router in `app/handlers/admin/router.py`, on both the `message` and `callback_query` observers. Handlers below it can assume the caller is an admin. Don't add `check_admin_access` calls back into handlers, and if you add a new admin router, include it under that same parent router so it inherits the check.
- **Paginated lists share one implementation.** `app/handlers/admin/pagination.py` owns the nav keyboard, item pickers, page parsing, and the "go to page N" prompt. A list view registers a `PagedView`, which is what lets one shared handler render any of them. Use it rather than hand-rolling prev/next arithmetic.
- `app/handlers/admin/users/` is split by flow (`create`/`edit`/`delete`/`search`/`stats`) over a shared `common.py`.

### user_bot structure

`handlers/setup.py` drives all per-device setup instructions from one `PLATFORMS` table of `PlatformSpec`s plus two generic handlers (`os:*` and `manual_setup:*`). To add a device, add a table entry and a button in `os_keyboard()` — a test asserts those two stay in sync.

`app/services/remnawave/vpn_service.py` is async throughout and awaits the repositories directly.

### web/ structure (Go)

Standard layout: `cmd/server` wires everything, `internal/` holds the pieces — `config` (reads the same root `.env`), `store` (pgxpool, the only route to Postgres), `auth` (magic links, sessions, Telegram HMAC), `account` (coordinates DB + panel), `panel` (narrow Remnawave client), `yookassa`, `pricing`, `quota`, `mailer`, `api`, `static`, `webpush` (Web Push protocol, stdlib only), `push` (what is notified, polled from Postgres). The site is an installable PWA: `frontend/sw.js` and `frontend/manifest.webmanifest` are served from the root (`rootFiles` in `static`), and the worker never touches `/api/` or caches pages. `frontend/` is the site, compiled in with `go:embed`.

Two invariants are enforced structurally rather than by discipline:

- **`store` has no way to update a payment's status.** Only the Python webhook may move a payment out of `pending`, because only it re-fetches the payment from YooKassa first. Go inserts pending rows and reads status; the capability to do more simply does not exist in the package.
- **`store` has no way to write a support answer either.** Operators answer from Telegram through admin_bot; the site creates tickets and the customer's messages and nothing else. See Support tickets below.
- **There is no session-signing secret.** Sessions are opaque random tokens stored *hashed* in Postgres, so the old `JWT_SECRET=change_me` failure mode has nothing to default to. Magic-link tokens are likewise stored hashed and never returned in an API response.

- **The frontend has no inline script or style, anywhere.** `internal/static` sends a Content-Security-Policy with no `unsafe-inline` for either, so an inline `<script>`, `<style>` or `style=` attribute would silently not run — in production only. Tests in `cmd/server` assert both halves: that the policy stays strict and that the markup stays free of them. Per-element styling that genuinely varies (a progress bar's width) is written through the CSSOM from JavaScript, which `style-src` does not police.
- **The icon sprite is inlined into pages at start-up, not linked.** Chromium and WebKit do not resolve `<use href="external.svg#id">` at all and report nothing; Firefox does, which is what makes it easy to ship broken. `assets/img/icons.svg` stays the single source and `internal/static.inlineSprite` puts it into each page in place of an `<!--icon-sprite-->` marker, stripping its comments on the way.

`internal/pricing` and `internal/quota` duplicate Python logic (`user_bot/handlers/constants.py`, `utils.py`, `shared/tgvpn_shared/lte_quota.py`) because Go cannot import it. Their tests pin the values against the Python ones — edit one side alone and they fail. Same for `internal/account/deviceid.go`, which must produce the same device token as `user_bot/handlers/devices.py`.

### Support tickets

A signed-in customer -- subscribed or not -- opens a ticket at `/app/support`: subject, message, up to three files (pictures, video, PDF, text). admin_bot forwards it to every `ADMIN_IDS` chat, and an admin answers by **replying** to any of the ticket's messages there. Everything is behind `SUPPORT_ENABLED`, one key for both halves.

- **The two sides meet only in Postgres.** The site writes `support_tickets`/`support_messages`/`support_attachments`; `admin_bot/app/scheduler/jobs/support_outbox.py` polls every few seconds for rows with `delivered_at IS NULL` and delivers them. The site holds no admin bot token. `support_messages.delivered_at` is the outbox in both directions: a customer message reaching the admins, an admin answer announced to the customer through user_bot.
- **`support_telegram_messages` is the reply mechanism.** It maps `(chat_id, telegram_message_id)` to a ticket; the reply handler (`app/handlers/admin/support.py`, first under the admin router so it inherits the auth middleware and wins over half-finished forms) looks the replied-to message up there. It also makes delivery resumable: each part is recorded as it lands, and a retry sends only what is missing.
- **Attachment bytes live apart**, in `support_attachment_data`, so the daily dump sent over Telegram (50 MB limit) can exclude them with `--exclude-table-data` and still restore consistently. A missing bytes row is the one meaning of "file gone", whether purged after 90 idle days or lost to a restore.
- **Merging accounts moves tickets to the survivor** (`UserRepository.apply_merge`); sessions follow the merge, so tickets left on the absorbed row would vanish from the cabinet.
- Deploying needs nginx to accept uploads: `docs/support-tickets-rollout.md`.

**Reply drafts for the support account (@KairaSupp) are separate from tickets** and behind `SUPPORT_ASSIST_ENABLED`. The support account is a plain Telegram account; it connects admin_bot as its Telegram Business chatbot (Business Mode on in @BotFather, Premium on the account). admin_bot then receives every message in its private chats, waits `SUPPORT_ASSIST_DEBOUNCE_SECONDS` of quiet, asks `codex exec` for a draft, and shows it to every `ADMIN_IDS` chat; «Отправить» or a reply to the card sends it from the support account. Code: `app/services/support_assist.py` (state, prompt, Codex), `app/handlers/support_assist.py` (two routers), instructions and facts in `app/services/support_assist_prompt.md`.

- **Codex, not an API key:** the operator's ChatGPT plan, through OpenAI's own Codex CLI (`openai-codex-cli-bin`, pinned in requirements.txt). Sign in once per volume: `docker compose exec -u codex -e CODEX_HOME=/codex bots codex login --device-auth`; the sign-in lives in the `codex-home` volume.
- **The prompt carries a stranger's text, and Codex can run commands.** So it runs as the `codex` OS account (created in both Dockerfiles), with an environment built from scratch (never the bots', which holds every secret), in an empty temp directory, read-only sandbox, `--ephemeral`; a draft that matches a secret pattern is not shown. Keep all four if you touch the runner.
- **Only the configured account is trusted** (`SUPPORT_ASSIST_OWNER`, default the username in `SUPPORT_URL`): any Premium user can connect any bot with Business Mode on.
- The Business router sits **outside** the admin router (its updates come from customers, and the access check would answer them «Доступ запрещен»); the buttons and card replies sit **inside** it. Registering the Business router is what adds the Business update types to polling, so it is included only when enabled.
- **Without Premium there is no Business**, so there is a second way in: an admin forwards a customer's messages from the support account to admin_bot (`on_forward`, keys `fwd:<admin chat>`). The draft comes back to that admin only, in a `<pre>` block with «📋 Скопировать» (copy-text buttons hold at most 256 characters); a bot cannot write from someone's account, so the admin sends it from the support account and presses «✅ Отправил». A customer who hides their account in forwards gets a negative pseudo-id and no subscription facts. Only the support account has those chats, so it is the one forwarding, and it is not an admin: `support_account_router` (before the admin router) lets it forward and press the buttons of its own forward cards, nothing else. Set `SUPPORT_ASSIST_OWNER` to its numeric id in production — a username can change hands.
- **Drafts learn from answers that went out** (no model is trained): every sent draft, «✅ Отправил», or the admin's own text instead (reply to the card; `edited`) is saved to `support_assist_examples` after `scrub()` strips subscription links, configs, ids, emails, phones, foreign @handles and the customer's name. The closest `SUPPORT_ASSIST_EXAMPLES` (default 4; 0 turns saving and lookup off) go into the next prompt as examples, after the facts and before the conversation. «📌 В базу» on a sent card pins one as the reference answer; pinned rows rank first and survive the cap (2000 newest unpinned kept).
- Drafts and conversation history are in memory: a restart forgets them (the answer library is in Postgres).

**Server-check reports (vpncheck) ride on tickets, and only when the customer sends one.** The customer pastes their subscription link into vpncheck-app and presses «Отправить в поддержку» (`vpncheck -send` on the command line); that press is the consent, and nothing leaves their computer before it. An operator can ask for one with «🩺 Запросить логи» on a ticket card, which writes the instructions into the ticket as that operator's answer (`app/services/diagnostics.py`), so they travel like any answer. Both the button and user_bot's «🩺 Проверить серверы» stay hidden until `VPNCHECK_DOWNLOAD_URL` is set; it names the site's `/check` page, which links the files on the public repository's latest release (`web/frontend/assets/js/checker.js`, whose names a jstest pins against `vpncheck/build.sh`).

- **The subscription link is the whole authorisation.** `POST /api/vpncheck/status` and `/api/vpncheck/report` take no session: the site takes the short UUID (the link's last segment) out of the link, never fetches the link itself, asks the panel whose account that is (`panel.UserByShortUUID`) and maps it to our user by `remnawave_uuid`, `remnawave_username`, then legacy `str(telegram_id)`, following `merged_into` (`store.UserByPanelAccount`). Whoever holds the link already uses that VPN, and neither endpoint gives back more than the status their own app shows; nothing reads a ticket back. Both are rate-limited per address, and a report needs `SUPPORT_ENABLED`.
- **Status comes from our records, not the panel's date**, which with the free tier on is ten years out for everyone: `active`/`free`/`expired`/`none` plus `renew_url` (`WEB_BASE_URL/app/plans`). The app stops before checking an expired subscription and shows «Продлить» instead.
- **A report lands as the customer's own message** in their latest open ticket, or opens «Проверка серверов» (`store.AttachVpncheckReport`), so the existing outbox delivers it. Only a text file starting with `support.ReportHeader` is taken, the site cuts the subscription's identifier out once more (`support.ScrubReport`) in case an old build left it in, and `vpncheck_reports` counts a few per customer a day, through the ticket's owner so a merge carries the count.
- **The nodes' side comes from `vpncheck-agent`** (`vpncheck/cmd/vpncheck-agent`, one per node), because the panel's API exposes no Xray logs. Each run sends every server one request to `vpncheck-<run>-<NN>.invalid`; the node's access log records it with the user and address, and `vpncheck/internal/nodelog` finds that user's lines from there. `admin_bot/app/scheduler/jobs/node_logs.py` asks every agent in `NODE_LOG_AGENTS` once the report is delivered (`vpncheck_reports.node_logs_at`) and replies to the card with a file -- admin chats only, never the ticket, since the lines hold the customer's address. Agents are reached over TLS with a pinned self-signed certificate and a bearer token. `app/services/node_logs.py` parses the report's "Время на ноде (UTC)" and "Метка в логе ноды" lines, which `TestNodeWindowAndMarker` in `internal/report` pins on the Go side. An operator's own run asks the same agents directly (`vpncheck/operator.go` over `internal/nodes`, enabled by `-env`/`-agents`) for the daily check; a customer's run never does.
- Redaction is vpncheck's job, before anything is written: `internal/redact` and `internal/report` guarantee no UUID, key, short ID, password, subscription token or local address reaches a file.

### Payments

YooKassa. `user_bot/payments/yookassa_client.py` creates payments; `user_bot/payments/webhook.py` receives the success callback. The Go site can also create payments, with identical metadata — the webhook is the single consumer either way. **The webhook has no signature of its own from YooKassa** — the only trustworthy signal is a server-to-server re-fetch of the payment by ID (`fetch_payment`). The handler must never credit a subscription/gift code based on the raw request body (`event`/`status`/`metadata`) alone, only on a verified fetch's own result — this was a real, previously-shipped vulnerability (forgeable free subscriptions), not a hypothetical one, so don't reintroduce a code path that trusts the request body. `user_bot/tests/test_webhook_security.py` guards both halves of it.
