# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased] - 2026-12-16

### Performance & Operations
- Eliminated browser GPU/CPU spikes and scroll stutter on the Pearl City Admin Web Panel and Login page (Option 2 Eco Ocean mode): removed all `backdrop-filter: blur(...)` layers over animated canvases in `pearl.css` and `login.css` with higher-contrast frosted card surfaces, scaled WebGL ocean buffers down to `0.35x` (admin) / `0.40x` (login) with `powerPreference: 'low-power'`, simplified fragment shaders to `mediump` 2-octave `fbm`, capped `#fx-canvas` at `1x` DPR with O(1) swap-pop particles, capped animation at `24 FPS`, paused `requestAnimationFrame` immediately on hidden tabs (`visibilitychange`) and after `12s`–`15s` idle, rendered a single static frame under `prefers-reduced-motion`, added `webglcontextlost` fallback to CSS ocean gradients, cached login card bounds on resize, and added `?v=2` static asset cache-busting query strings in `admin.html` and `login.html`.
- Accelerated admin page navigation: enabled `Cache-Control: public, max-age=3600` strictly on `GET`/`HEAD` `/static/*` `2xx`/`3xx` responses while preserving `Cache-Control: no-store` on all HTML, API, webhook, and error responses; added a 90-second `verified_until` TTL cache on frozen `Session` records in `admin_web.py` while keeping immediate (0-second) fail-closed `web_admin_subjects` revocation and post-`/logout` TOCTOU rejection.
- Consolidated remote database roundtrips in `core.py`: reduced `AppService.summary()` from 16 queries to 2, combined top-up provider counts in `dashboard_feeds()` from 4 queries to 1, and reduced `sales_report()` from 16 queries to <= 7 for bounded ranges and <= 30-day all-time reports (merging THB/USDT `GatewayTopup` metrics and avoiding redundant grand-total queries when daily rows are untruncated).
- Added 5 TDD regression tests in `tests/test_admin_perf_optimizations.py` and verified 328 passed, 9 PostgreSQL integration tests skipped (`TEST_DATABASE_URL` unset), 0 failed, 87% coverage, Ruff 0 errors, JS `node --check` 0 errors, and parallel Performance + Security/Code subagent reviews with 0 CRITICAL/HIGH issues.

## [Unreleased] - 2026-12-15

### Security
- Enforced strict cross-platform user isolation (`ensure_user`, `purchase`, `create_gateway_topup`, and Store API `/api/v1/store/*` routes) so Telegram and Web accounts cannot collide or overwrite each other's `platform`, returning HTTP `409` on cross-platform conflicts and scoping admin Discord bypass exclusively to Telegram admins.
- Hardened guest checkout (`POST /api/v1/store/guest-checkout`, `GET /api/v1/store/guest-checkout/{id}/status`): validated `customer_ip` via `ipaddress.ip_address`, passed unique `guest_user_id` to the gateway, returned HTTP `409` on duplicate local gateway IDs without leaking other orders, persisted `guest_quantity`, `locked_price_units`, and SHA-256 `guest_token_hash`, and enforced `X-Guest-Token`/`guest_token` verification (`403` on mismatch).
- Added optional `X-Webhook-Signature` (`HMAC-SHA256` with 300-second `X-Webhook-Timestamp` replay window) alongside `X-Webhook-Secret` on `/webhooks/payment-paid`, enforced minimum 16-character webhook/Store API keys in `Settings.validate('web')`, and applied rate limiting to `/webhooks/payment-paid` and all `/api/v1/store/*` endpoints.
- Enabled PostgreSQL Row Level Security (`ENABLE ROW LEVEL SECURITY`) and revoked `PUBLIC`, `anon`, and `authenticated` grants on `gateway_topups` in `migrations/20261215_multi_platform_and_gateway.sql`.
- Guarded `app.state.sessions` with `sessions_lock`, aligned session cookie `max_age` with TTL (`1800s` auth / `600s` anonymous), issued fresh anonymous CSRF tokens on `/login` `401`, and added `|urlencode` to admin search query links.
- Replaced unbounded rate-limit dicts with namespaced bounded `OrderedDict` LRU buckets (5,000 cap), added per-email login throttling, and passed `FORWARDED_ALLOW_IPS` (default `127.0.0.1`) to `uvicorn.run`.
- Hardened ASGI security middleware with `Content-Length > 300_000` pre-checks, `ClientDisconnect` handling (`400`), JSON `413` responses on API/webhook paths, `object-src 'none'` CSP, and HSTS on HTTPS responses.
- Expanded `RedactingFormatter` to mask `slipok_branch_id`, `bank_account_name`, `bank_account_number`, `Bearer` tokens, and `admin_session` cookies; hardened `Settings` validation to reject wildcard `ALLOWED_HOSTS`, invalid URL/ports, whitespace-only required strings, and half-configured gateway credentials.

### Fixed
- Closed delivery refund and double-refund vulnerabilities: suppressed auto-refund in `finish_outbox` once `telegram_document` succeeds (transitioning to `delivery_review`), capped cumulative `delivery-refund` ledger credits at `order.total_units`, prevented double/over-refunds in `refund_order`, ordered `telegram_text` before `telegram_document`/summary, skipped document/summary on terminal failed/refunded orders, and recorded `delivered_at` for partial `delivery_review` orders.
- Locked guest checkout price/quantity on `GatewayTopup`, flagged post-payment fulfillment failures as `fulfillment_status='needs_review'` with a Discord alert and HTTP `409 PAID_NEEDS_REVIEW`, kept `GatewayTopup.order_ref` immutable during settlement, returned fresh `balance_units` after auto-fulfill, and standardized `User`-first row-lock ordering in `complete_gateway_topup` and `complete_bank_topup` to eliminate deadlocks.
- Hardened Binance and Gateway payment pollers: handled `payerInfo: null` in `BinancePayClient`, isolated per-row `(DomainError, ValueError)` poison records in `PaymentPoller.poll_once()`, separated `payments_loop` steps so one failing provider never stalls another, added `expire_gateway_topups()`, and reconciled terminal (`EXPIRED`/`CANCELLED`/`FAILED`/`REFUNDED`) and past-expiry `404`/`410` gateway orders.
- Prevented outbox starvation and zombie retries: prioritized Telegram delivery ahead of Discord webhooks in `claim_outbox`, added exponential backoff and permanent `4xx` classification for Discord and permanent Telegram exceptions, capped non-email retries, and logged lease-loss warnings in `OutboxWorker`.
- Included `BankPayment(status='needs_review')` in `list_payments()` and `review_payment()`, added `release_slip_verification()` so transient SlipOK errors (`1010`/network) free reserved daily slots/hashes, normalized Unicode/space slip filenames, surfaced distinct Thai SlipOK error messages, guarded legacy Telegram `'topup'` FSM flows, added compensating upstream gateway cancel and QR photo fallback, handled `cancel_order` HTTP `200` `PAID` races, and capped order resends at 5.
- Hardened Store API and DB integrity: rejected booleans/floats on integer JSON inputs (`_strict_json_int`), enforced `GatewayTopup.platform == 'web'` and allowlisted response fields in `store_topup_status`, added `Order`/`GatewayTopup` monetary `CHECK` constraints, preserved `UNIQUE` indexes in `init_db`, converted `IntegrityError` to `DomainError`, and made `summary()` read-only while excluding `failed`/`refunded` orders from `total_sales_units`.
- Aligned `PaymentGatewayClient` with `NethinatService_AutoPayment` v1.16.2 authentication and whole-baht credit top-up contract: auto-stripped `<SOURCE>:` / `ADMIN:` prefixes from `PAYMENT_GATEWAY_API_KEY` before sending `X-API-Key`, enforced whole-integer Baht validation (`amountMode: "WHOLE_BAHT"`), and defaulted all gateway orders to `orderType: "CREDIT_TOPUP"` so concurrent amount collisions only add whole Baht (`+`) and never discount (`-`).
- Added `PaymentGatewayClient.cancel_order()` and wired Telegram `gwcancel` / `gwcheck` with strict `user_id` ownership verification, gateway cancellation to release the 1-User Active Pending Lock, race-safe `PAID` recovery, and rollback protection when gateway cancel fails transiently.
- Preserved upstream HTTP status codes on `PaymentGatewayError` so HTTP `409 Conflict` active pending locks surface a clear Thai prompt in Telegram and HTTP `409` (instead of `502`) on Store API routes.
- Deferred guest user creation in `POST /api/v1/store/guest-checkout` until after gateway order creation, forwarded `customer_ip` / `X-Customer-IP` with `userId: "guest"` for 1-IP pending reuse without orphan user rows, added immediate idempotent email allocation when webhooks/poller settle a guest checkout order, and skipped redundant upstream status checks when a guest order is already locally `paid`.
- Isolated per-order exceptions inside `GatewayPaymentPoller.poll_once()` so one failing upstream order cannot block reconciliation of other pending top-ups.
- Included `127.0.0.1` and `localhost` automatically in `Settings.allowed_hosts` so internal callbacks to `/webhooks/payment-paid` pass `TrustedHostMiddleware` without requiring manual `ALLOWED_HOSTS` edits.
- Extended `RedactingFormatter` in `logging_utils.py` to redact `payment_gateway_api_key` (both raw and prefix-stripped), `payment_gateway_webhook_secret`, `store_api_key`, and `slipok_api_key`.
- Included paid `GatewayTopup` THB and USDT receipts in `AppService.sales_report()`, added composite index `ix_gateway_topups_status_paid_at`, and updated the Pearl City dashboard credit-flow chart to count `Gateway (ธนาคาร)` and `Gateway (USDT)` requests.
- Updated `docs/WEB_GUEST_CHECKOUT_API.md` to reflect raw gateway key configuration, `customer_ip` forwarding, and whole-baht plus-only amounts.

### Performance & Operations
- Replaced full-table dashboard and bulk-preview reads with SQL-aggregated `dashboard_feeds()` (PostgreSQL-safe `literal_column("'Asia/Bangkok'")` grouping), `list_available_emails_by_ids()`, bounded `limit=500` admin queries, and removed write side effects from `GET /topups`; added composite indexes `ix_gateway_topups_status_expires_at` and `ix_delivery_outbox_status_available_at`.
- Added FastAPI `lifespan` cleanup for `PaymentGatewayClient` and pooled cookieless `SupabaseAuth` `httpx.Client`, isolated `.close()` calls and SQLAlchemy engine disposal on CLI shutdown, removed unused `itsdangerous` from `pyproject.toml`, and hardened `deploy/` configs (`nginx.conf`, `Dockerfile`, `compose.yaml`, `team-mail@.service`, Screen scripts, and logrotate).
- Verified full suite: 323 passed, 9 PostgreSQL integration tests skipped (`TEST_DATABASE_URL` unset), 0 failed, 87% coverage (including 55 new TDD regression tests), Ruff 0 errors, and `git diff --check` clean.

## [Unreleased] - 2026-10-24

### Fixed
- Fixed misleading Telegram purchase confirmations when an old quick-buy callback replays an existing idempotency key; the bot now says no new order, delivery job, or charge was created and shows the existing order status.
- Fixed PostgreSQL grouping in the partial-delivery sales-report query by reusing the same JSON order-id expression for SELECT and GROUP BY.

### Added
- Added explicit Telegram delivery failure handling for definite first-send rejections: refund only the rejected email count, notify the buyer with order/refund/balance details, and show failed or partial failure in the dashboard/report. Transient or ambiguous errors continue retrying without a refund; resends cannot refund an already delivered order.
- Added an admin sales report with Bangkok date filters, daily and all-time summaries, delivered email and credit totals, refunds, and separate actual bank THB and Binance USDT receipts.
- Added an indexed `orders.delivered_at` timestamp, set after successful delivery, with a one-time backfill for legacy delivered orders. Historical refunded orders without delivery evidence remain excluded from net sales.
- Added a 30-activity-day display cap for all-time reports while retaining full-range totals.

### Fixed
- Fixed the PostgreSQL daily report query by reusing one Bangkok-day expression across `SELECT`, `GROUP BY`, and `ORDER BY`, preventing a grouping error caused by distinct timezone bind parameters.

### Security
- Limited SlipOK verification to five reserved attempts per Telegram ID per Thailand calendar day using persistent database slots, and rejected previously seen image SHA-256 hashes before provider submission.
- Validated image signature and extension locally before reserving quota so invalid files do not consume the daily allowance.

### Telegram
- Rendered the Telegram user ID as a copyable code field in the home message.

### User experience
- Rebranded the Telegram home message and admin dashboard as Nethinat Mail Service.
- Formatted bank account number and transfer amount as Telegram copyable code fields and removed the SlipOK provider name from customer-facing transfer instructions.

### Telegram bank top-ups
- Added optional `BANK_NAME` configuration and display it in bank transfer instructions so users can identify the recipient bank before transferring.
- Changed the default bank conversion to 34.50 THB per credit and added an audited, confirmation-based rate editor in the admin dashboard; existing top-up requests retain their stored credit amount.

### Bank transfer top-ups
- Added a bounded SlipOK client and private-chat bank transfer flow that displays configured recipient details, randomized satang amount, and expected credit.
- Added a separate PostgreSQL bank top-up/payment ledger path; it checks the exact amount, transaction timestamp, and unique SlipOK transaction reference before atomically crediting the wallet.
- Enforced the 150 THB minimum, 33.50 THB per credit conversion, 15-minute payment window, image size/type limits, and no-credit behavior for unverified/ambiguous slips.
- Added bank payments to admin top-up history and successful top-up dashboard totals; preserved the existing Binance flow.
- Added environment configuration and setup instructions; recipient account details remain only in ignored local/server `.env` files.
- Live bank payments remain disabled until SlipOK API key and branch ID are configured on the VPS and verified with the matching recipient account.

### Admin web and notifications
- Suppressed Discord purchase and refund notifications for owner/admin Telegram IDs while retaining normal order delivery and status updates.
- Displayed admin timestamps in Thailand time, translated audit actions/details and record statuses, and formatted credit amounts for readability.
- Expired top-up requests automatically in the payment worker and admin top-up page; retained payment matching for transfers timestamped within the original request window.
- Replaced the dashboard's pending top-up card with a count of successfully credited payments.

### Telegram
- Added the Telegram display name beside the user ID in the `/start` and `/menu` home message.
- Reduced purchase-path latency by allowing Telegram to skip loading email bodies during the purchase transaction; the durable worker still loads and delivers them normally.

### Admin web
- Formatted fixed-point unit values in admin tables as readable credit or USDT amounts without changing stored database values.

### Operations
- Changed Discord order events to omit pending notifications, report success only after all email delivery parts complete, and report failed/refunded orders; top-up and order messages now include the Telegram display name and ID.
- Updated `bot-manager.bat` to use a configurable known_hosts file, require strict SSH host-key verification on every action, and explain how to select the Windows profile's known_hosts when launched from a separate runtime.
- Simplified Telegram admin credit adjustments to accept only a Telegram ID and amount, either in one message or as two prompts; positive amounts add credit, negative amounts deduct it, with an automatic audit reason and the existing confirmation/balance guard retained.
- Fixed the VPS `SUPABASE_URL` base to the project origin after the admin login showed a generic auth failure; verified Supabase Auth health/settings return HTTP 200 and email sign-in is enabled.
- Published the admin dashboard at the VPS public IP over HTTPS using Nginx on ports 80/443 and a short-lived IP certificate with Certbot auto-renewal and an Nginx reload hook; kept app port 8001 loopback-only and port 8000 unchanged.
- Verified external HTTP redirects to HTTPS and HTTPS GET returns 200 with a trusted certificate; confirmed the Certbot renewal timer and all bot services are active.
- Completed VPS setup after the owner populated `.env`; initialized Supabase schema and enabled the bot, worker, and web Screen services at boot.
- Set the VPS web URL/allowed-host values to loopback-only operation and verified the login page; documented SSH tunnel access for deployments without a domain.
- Ran the same VPS command sequence as `bot-manager.bat` menu 5: fast-forward pull, locked dependency install, app install, DB initialization, unit enablement, and restart of all services.
- Protected the VPS `.env` with owner-only permissions; preserved the existing trading service on port 8000 while the admin web listens on loopback port 8001.
- Ran the full local suite: 145 passed and six PostgreSQL integration tests skipped because `TEST_DATABASE_URL` was not configured. No real payment or Discord test message was sent.

### Fixed
- Kept Binance transaction IDs up to the API's 256-character limit intact through manual review, wallet ledger references and notification deduplication; added a one-time PostgreSQL migration for existing databases.
- Preserved each login rate-limit bucket's own expiry so unrelated requests cannot clear a longer login window.
- Made database initialization atomic across table creation, RLS enablement and public grant revocation.

### Performance
- Batched email inventory imports, allowed concurrent purchases to share the price read lock, and removed duplicate order completion work and quadratic payment-history accumulation.
- Replaced Telegram summary reads with focused price and stock queries and moved user/email search filtering into SQL.
- Added the versioned PostgreSQL column-width migration and VPS manager to the explicitly allowed source release archive.
- Added a Windows manager action that fast-forward pulls `main`, installs locked dependencies, runs idempotent DB initialization, and restarts all three VPS services over SSH.
- Installed VPS prerequisites, cloned the repository, provisioned Python 3.11 and dependencies, and registered boot units; services remain disabled until the owner supplies `.env` credentials.
- Updated VPS setup instructions to use Git checkout and a Python 3.11 runtime so the Windows `git pull` updater works with the deployment.

### Changed
- Switched the documented VPS run path from Docker Compose to three GNU Screen sessions for the bot, worker, and web; added systemd start/status/log/stop/restart guidance for boot startup and process recovery.
- Updated setup, operations, README, project plan, and validation notes to match the Screen-based VPS workflow.
- Added a systemd template to launch and supervise the three Screen sessions at boot and restart them if their processes exit.
- Moved the admin web listener and Nginx upstream to localhost port 8001 to avoid the user's existing service on port 8000; added bounded log rotation and graceful Screen stop handling.
- Replaced credential-bearing values in `.env.example` with empty fields/placeholders, expanded local-tool ignores, and excluded Python egg-info from release archives before GitHub publication.
- Added log and local Codex workspace exclusions, documented the repository description in README, and removed unrelated machine-specific changelog notes before publication.
- Added a Windows batch manager for checking, starting, stopping, restarting, and viewing logs for the VPS bot, worker, and web services, plus Screen session listing and SSH access.
- Excluded `.env.example` from Git so credential placeholders and configuration examples are not published with the repository.
- Updated public setup docs to create `.env` directly and list required settings without relying on the excluded `.env.example`.

### Implemented
- Added the public Thai Telegram bot with instant 0.30-credit purchases, bulk confirmation, TXT plus copyable text delivery, history/resend and protected admin import/credit/delete actions.
- Added PostgreSQL transactional inventory, exact integer wallet ledger, permanent unique payment reservations, refunds, manual exception review, persistent pricing and audit records. Production schema denies anonymous/API roles by default with RLS.
- Added the Supabase-authenticated admin website with CSRF protection, credit confirmation, stale-balance checks, individual/bulk soft deletion and management history.
- Added read-only signed Binance Pay reconciliation, late-payment handling, durable checkpoints, two Discord webhook channels and outbox retries with ownership leases.
- Added runtime configuration, secret-redacting logging, dependency lock, Docker/Nginx deployment templates and Thai setup/operations documentation.
- Verified 141 automated tests including six real PostgreSQL concurrency/RLS cases; combined coverage 92.24%, Ruff and dependency consistency checks passed. Dependency vulnerability audit found no known vulnerabilities after upgrading the isolated pip tool.
- No production accounts were configured, no real payments/messages were sent, and no VPS deployment was performed; see `docs/VALIDATION.md` for remaining live checks.

### Changed
- Revised `plan.md` to allow public Telegram registration, set 0.30 credit per domain email and 1 USDT = 1 credit, and specify automatic Binance UID top-ups using unique randomized amounts with 3–4 decimal places.
- Replaced the local SQLite proposal with external Supabase Free PostgreSQL and a dedicated admin website for credit and email management; added separate Discord top-up/order webhooks, bulk text plus one TXT file, API key setup guidance, and late-payment/idempotency requirements.
- Updated `PROJECT_PLAN.md` to reflect the confirmed requirements and revised phases. Changes remain documentation only.

### Added
- Added `plan.md` for review of an internal Telegram email allocation bot, including one-click allocation, credit accounting, admin-only email import, Binance UID top-ups, free database options, and VPS operations.
- Added `PROJECT_PLAN.md` with planning status and implementation approval gates. This update contains documentation only; no bot implementation, database, live payment integration, or deployment was created.
