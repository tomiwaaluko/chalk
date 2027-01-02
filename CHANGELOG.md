# Changelog

## 2027-01-02 — Restore ingest and prediction cron configs

### Done
- Restored the pre-offseason Railway schedules, Python entrypoints, and failure retry policies in `railway.ingest.json` and `railway.predict.json`.

### Metrics
- Ingest is scheduled for 07:00 UTC with up to two retries; prediction is scheduled for 18:00 UTC with up to one retry.

### Pending
- No live Railway service settings were changed. Production restoration is out of scope.

### Next
- Apply the staging schedules in a separate operations step after the PR merges.

## 2027-01-02 — Slate no longer waits on outside scoreboards

### Done
- `GET /v1/games/today` no longer fetches stats.nba.com, the NBA CDN or ESPN inside the request. It reads only Redis and the database, so the auto-ingest call and its Redis lock are gone.
- The response has a new `slate_status` field: `ok` (games returned), `no_games` (none today or tomorrow, but a later game is stored) or `unavailable` (nothing stored to tell either way).
- The dashboard shows "Couldn't load today's slate" unless the API confirms `no_games`. Before, a failed load was shown as "There are no NBA games scheduled today".
- Dashboard requests now time out: 10s for the slate and health calls, 60s for the rest. A slate timeout is not retried automatically.

### Metrics
- 512 tests passed, 11 skipped; dashboard lint and build pass.
- With an API that never answers, the dashboard showed the error after 10.5s (local preview build).

### Pending
- Only ingest fills the slate now. While it is off, the dashboard shows the could-not-load state.
- A real no-games day also shows could-not-load unless a later game is stored, because ingest stores nothing both when there are no games and when every source fails.

### Next
- Have ingest record successful runs so the API can confirm a no-games day.

## 2026-12-31 — Dependabot PRs merged into `railway`

### Done
- Merged into `railway`: #70 (`f0e228b`), #67 (`f4d53c3`), #61 (`25ef225`), #62 (`887266d`), #63 (`c5ab791`) and #69 (`375f686`).
- Closed: #65 (folded into #67), #66 (python-dateutil conflict) and #68 (importlib-metadata is no longer a dependency; Dependabot closed it).

### Metrics
- Python 3.11 with #70 and #67 combined: 510 tests passed, 11 skipped; ruff and `pip check` clean; the runtime lockfile resolves for Linux.

### Pending
- #60 (TypeScript 7) is still open because of the typescript-eslint peer conflict.
- `main` has not been updated; these merges are on `railway` only.

### Next
- Revisit #60 once typescript-eslint supports TypeScript 7.

## 2026-12-31 — Railway `web` restored in production and staging

### Done
- Set `ALLOWED_ORIGINS` on `web` to the matching `thepaint` origin in each environment (it was `*`, rejected at startup) and redeployed. No app code change.
- Fixed the frontend service name and `ALLOWED_ORIGINS` example in the Railway deployment skill.

### Metrics
- `/v1/health` returns 200 in both environments (`database: ok`, `redis: error`); production player history and predict endpoints answer.

### Pending
- `Redis` is not deployed: caching is off and rate limits are per-process.
- Staging `thepaint` calls `web-staging-4c591`, but staging `web` is `web-staging-5226`.

### Next
- Set `VITE_API_URL` on staging `thepaint` to the staging `web` domain and redeploy it.

## 2026-12-31 — Dependabot PR triage, polars 2.2.0

### Done
- Bumped `polars` 1.42.1 -> 2.2.0 and `polars-runtime-32` 1.42.1 -> 2.2.0 together. polars pins its runtime to the same version, so Dependabot's two separate PRs (#67, #65) could not resolve on their own. #65 was folded into #67 and closed. No Python file in the repo imports polars.
- #66 (python-dateutil 4.0.0) closed: graphene 3.4.3 requires `python-dateutil<3`.
- #70 (minor-and-patch group): lockfiles recompiled so it resolves. `tenacity` stays at 9.1.4 (google-genai 2.10.0 requires `<9.2.0`) and `graphql-core` goes to 3.2.15 rather than 3.3.2 (graphene 3.4.3 requires `<3.3`).
- Requested Dependabot rebases on #60, #61, #62, #63, #68 and #69. Their audit failures were the lightgbm advisory that #71 handles; #60 also has a TypeScript 7 peer conflict with typescript-eslint.

### Metrics
- Python 3.11 with the combined polars lockfile: 510 tests passed, 11 skipped; ruff and `pip check` clean; both lockfiles resolve for Linux.

### Pending
- #60 (TypeScript 7) waits for typescript-eslint to support it.
- The other open PRs from this triage were merged or closed later the same day (see "Dependabot PRs merged into `railway`" above).

### Next
- Recompiling the lockfiles on `railway` drops stale `pytz` and `pandas` marker lines; #70 included that cleanup.

## 2026-12-31 — Season backfill applied, idle services stopped, lightgbm advisory

### Done
- Ran `scripts/backfill_espn_game_logs.py --apply` against production (stats through 2026-12-30).
- Stopped the `mlb-backfill-oneoff` deployments in production and staging (each was deployed although the job is one-off) and set their watch pattern to `manual-redeploy-only/**` so pushes do not restart them. Clear the watch pattern to re-enable.
- CI: `pip-audit` ignores CVE-2026-92786 (lightgbm <= 4.7.0, no fixed release; not reachable, models are only loaded from files in the image).
- CI: bumped `es-toolkit` 1.45.1 -> 1.54.0 in the dashboard lockfile to clear GHSA-mc5p-3gj7-h877 (high, fix available). Install, lint and build pass.

### Metrics
- 496 games, 996 team log rows (inserted or repaired), 10,928 player log rows and 89 players added.
- Production totals: 13,796 games, 165,447 player logs.

### Pending
- 3 player log rows not written: Tyreke Key (ESPN 4279143) and Rafael Castro (ESPN 4684443) have no NBA player ID mapping yet.
- Crons remain disabled; production `web` is still failed.

### Next
- Add the two player IDs to the fallback map and re-run the backfill with `--start 2026-12-23` (the resume state from this run is not in the repo).
- Remove the lightgbm ignore once a fixed release exists.

## 2026-12-20 — PR #25 merge readiness (railway -> main)

### Done
- Merged `origin/main` into `railway`. `main` was 2 commits ahead (`a2c824a` cron disable, `28f92e1` repo cleanup); both were already on `railway` as patch-equivalent commits (`981d527`, `12dc734`), so the merge changes no files. One conflict, `requirements.txt`: `main` deleted the old two-line stub, `railway` later re-created it as the uv lockfile the Dockerfile and CI install from (CHA-7). Kept `railway`'s file.
- Odds API (`chalk/ingestion/odds_fetcher.py`): `_fetch_odds` retries timeouts, transport errors, 429 and any 5xx up to 5 times with exponential backoff and jitter; other 4xx fail at once. Error messages and logs name the endpoint and status only. They used to embed the request URL, which carries `apiKey`.
- Odds API: events that have already tipped off are skipped, and tip-off is checked again after each per-event odds response, so a live line can never overwrite the pre-game line that the Vegas features read (leakage). Player-prop outcomes with no `point` are skipped instead of being stored as a 0.0 line.
- `scripts/railway_ingest.py`: the odds step is skipped with `odds_skipped_missing_api_key` when `ODDS_API_KEY` is unset, instead of failing the cron.
- `upsert_games` (`chalk/ingestion/seed.py`): the insert runs in a savepoint and, on a `uq_game_matchup` violation from a concurrent ingest, re-filters and retries once. The caller's transaction stays usable.
- `upsert_games`: found while testing the above. Rows without a `status` (season-log ingests) inserted the column default, so `COALESCE(EXCLUDED.status, games.status)` reset finished games to `scheduled`. Status is now only updated by rows that carry one.
- Daily box-score fallback (Codex review): the ESPN fallback is now decided per game. `ingest_game_boxscores_cdn` reports the games it could not supply (fetch error, no player rows, or an ESPN event ID it has no feed for) and the new `ingest_game_boxscores_with_fallback` sends exactly those to ESPN. Before, any positive CDN row count skipped ESPN for the whole slate. Both fallback sites in `scripts/railway_ingest.py` use it.
- ESPN daily ingest (Codex review): `ingest_game_boxscores_espn` refreshes `players.team_id` for players already in the table, from each player's most recent stored game, so a trade is picked up and an older game ingested late cannot restore a former team. The backfill's `sync_player_teams` now delegates to the same `sync_player_teams_from_logs`.
- Injury ingest (Codex review): ESPN lists only injured players, so a recovery arrives as an absence from the feed, and the 7-day lookback kept counting the player's last `Out`/`Doubtful` for up to a week. On a non-empty feed, `fetch_and_store_injuries` now writes an `Active` row (source `ESPN/reconciled`) for each player whose latest report in the window is not `Active` and whom the raw feed no longer names. A player still named on the feed is never cleared, even when his Gemini extraction or name match failed. An empty feed, a failed fetch and a missing Gemini key clear nobody. The summary gains a `recovered` count.
- `_get_injury_context`: injury statuses are trimmed and lower-cased before comparison, so `OUT` or ` Out ` count.
- `chalk/mlb/fetcher.py`: a corrupt cache file is treated as a cache miss and rewritten, instead of aborting a whole backfill.
- Migrations: `d4e5f6a7b8c9` downgrade dedupes to the old key before re-creating the old constraint; `e5f6a7b8c9d0` keeps the newest betting line across a canonical game and its duplicates (it used to always keep the canonical game's line, even when stale).
- `scripts/evaluate_baseline.py`: model features missing from the evaluation matrix are logged and returned as `zero_filled_features`; rows dropped by feature errors are counted in `skipped_rows`.
- Handoff scripts: hook installer backs up a foreign hook before overwriting it, the watcher refuses to start twice, the stop script tolerates the process exiting first.
- `.claude/commands/*.md`: all 13 `argument-hint` frontmatter lines are valid YAML now. Template and doc nits from the review.

### Metrics
- Tests: 510 passed + 11 skipped without `CHALK_TEST_POSTGRES_URL` (was 460 + 11); ruff clean. The 11 Postgres-only tests last ran at `7f43393` (511 passed with the URL set), before the injury reconciliation tests were added.
- Throwaway Postgres 16 container: full `alembic upgrade head`, `e5f6` on seeded duplicate games (newest line kept in all 5 cases), downgrade to `c3d4` with per-player rows present, upgrade back to head. `upsert_games` race reproduced with two real sessions: one retry, batch landed, caller's pending row survived.

### Pending
- `chalk - web` (Railway staging deploy) still fails: the staging `ALLOWED_ORIGINS` variable contains `*`, which the API rejects at startup since the security hardening. An operator has to set it in Railway; no code change fixes it.
- Review threads left open on purpose: `evaluate_baseline.py` default season stays `2024-25` (the first season the saved models never saw; `2023-24` is the test season used in model selection).

### Next
- Set `ALLOWED_ORIGINS` on the Railway `web` service in staging (and production before it deploys this code).

## 2026-12-19 — ESPN game-log backfill (catch-up after the ingest outage)

### Done
- New `scripts/backfill_espn_game_logs.py` + `chalk/ingestion/espn_backfill.py`: catches games, team logs and player logs up from ESPN's public API for a date range. Read-only dry run by default; `--apply` writes. Built because stats.nba.com and cdn.nba.com both refuse connections from the dev machine, and the Railway crons stay off.
- Fixed the ESPN box-score parser (`_build_rows_from_espn_boxscore`): real payloads have no team `points` statistic and combine makes/attempts (`"fieldGoalsMade-fieldGoalsAttempted": "44-98"`), so the old code stored 0 points and a 0 three-point rate for every team row. Team points now come from the header score; rebound splits and total turnovers are parsed; `starter` comes from ESPN's flag; `--` minutes (a traded player still listed on his old team's sheet) are skipped.
- New `EspnPlayerResolver`: ESPN names -> NBA person IDs via the `players` table on any team, then nba_api static data, then the hardcoded list. The old lookup required the stored team to match, which breaks after every trade.
- `injury_fetcher._HARDCODED_PLAYERS`: 102 players missing from the pinned nba_api 1.11.4 (2026 draft class, two-ways). LJ Cryer's ID corrected from 1641940 to 1643018.
- `ingest_player_season` refuses to store `team_id` 0 and takes the team from the player's most recent game; `scripts/ingest_recent.py` derives the season from the date instead of a hardcoded `2025-26` and no longer swallows errors.
- `_is_playoff_game_id` only trusts NBA-format IDs.
- Codex review: `EspnPlayerResolver` tries exact names against every source before ignoring suffixes, and never accepts a suffix-stripped match for a retired namesake (a son's stats could otherwise land on his father's ID).
- Codex review: a run that leaves a date incomplete (failed fetch or write, skipped game, unresolved player) records the earliest such date in `.cache/nba_api/espn_backfill_state.json`; the next run without `--start` resumes from it, so later successful dates cannot hide an earlier hole.
- `tests/test_api/test_games.py::test_today_games_no_stale_fallback` compared the route's US Eastern date with the runner's UTC date and failed in CI between midnight and 5 AM UTC; it now uses the route's timezone.

### Metrics
- Tests: 428 passed with `CHALK_TEST_POSTGRES_URL` set (417 + 11 skipped without); ruff clean.
- Local Docker Postgres proof, 2026-05-17 .. 2026-12-18: 427 ESPN games, 0 unresolved players, 0 box scores where player points do not add up to team points. Against a production-like start (NBA-ID games, an ESPN-ID game with zero-point team rows, partial player logs, stale `players.team_id`): 421 games inserted, 6 reused, 9,353 player rows and 846 team rows inserted, 2 zero-point rows repaired, the 136 pre-existing player rows byte-identical afterwards. Second run: 0 writes.

### Pending
- **Production is not backfilled.** The Supabase project is paused and unreachable; nothing was written to it. After the restore: dry run, then `--apply` (commands in TODO.md).
- New games are stored under ESPN event IDs (NBA IDs cannot be fetched from here). `_canonicalize_game_rows` already maps a later NBA-ID ingest onto those rows by date and teams.
- `pace`, `off_rtg`, `def_rtg`, `ts_pct` stay 0.0 on ESPN rows, as they do on nba_api rows.
- The NBA Cup championship game is skipped (not a regular-season game in NBA records).

### Next
- Restore Supabase, run the dry run, review the report, run `--apply`.

## 2026-12-19 — Vercel config for the dashboard (not deployed)

### Done
- Added `dashboard/vercel.json`: Vite preset, `npm ci`, `dist` output, and an SPA rewrite to `/index.html` that excludes `/assets/*` so a missing hashed chunk returns 404 instead of HTML.
- Added `dashboard/scripts/check-api-url.mjs`, run only by the Vercel build command. The build fails unless `VITE_API_URL` is a bare `https` origin.
- Replaced the Vite template `dashboard/README.md` with project docs: env vars, Vercel deploy steps (team `tomiwaalukos-projects`, root `dashboard`, production branch `railway`), the `ALLOWED_ORIGINS` change on the Railway API, and what removing the `thepaint` service involves.
- Nothing was deployed. No Vercel project was created or linked, and nothing on Railway changed.

### Metrics
- `npm ci`, `npm run lint` and the Vercel build command pass on `railway` and on PR #37's tree.
- `vercel.json` validates against Vercel's published schema and compiles with `@vercel/routing-utils`.
- Routing checked against both builds: `/dashboard` and unknown paths serve the app, real assets are served as files, missing `/assets/*` returns 404.
- With the API unreachable both builds render without page errors. PR #37 shows an explicit error state; the current board shows "No games scheduled".

### Pending
- Vercel project not created; `ALLOWED_ORIGINS` on `web` not changed; `thepaint` not removed.
- Preview deployments will be blocked by CORS because the API matches exact origins only.

### Next
- When the API is back on, follow "Deploying to Vercel" in `dashboard/README.md`.

## 2026-09-10 — Landing page + board redesign (refero-design)

### Done
- Redesigned both dashboard surfaces (`/` and `/dashboard`) on a market-terminal
  direction: hairline rules instead of card chrome, tabular monospaced figures,
  uppercase micro-labels, one accent used sparingly.
- New shared primitive `components/Rail/ProjectionRail.tsx` — the p10/p25/median/
  p75/p90 distribution rail with the sportsbook line marked. Renders at hero
  scale on the landing page and at row scale inside player cards, so the graphic
  a visitor learns is the one they use on the board.
- Replaced the ad-hoc hex values with purpose-named tokens in `src/index.css`
  (canvas/sunken/surface/hairline/ink/muted/subtle/chalk/edge-up/edge-down).
  Token roles are documented in the stylesheet and must not drift.
- Self-hosted Inter + JetBrains Mono via `@fontsource-variable`. `Inter` was
  previously declared in CSS but never loaded, so the UI had been falling back
  to `system-ui`.
- Landing page rewritten: full-bleed hero rail, proof strip, "read the rail"
  explainer, four-stage method sequence, accuracy table, real board preview.
  Removed the gradient headline, the blur blob, the three-card feature grid, the
  grey-rectangle fake mockup and the dead "See How It Works" button.
- Board: equal-height player cards, accessible tablist with arrow-key nav,
  availability badge now shown only when a player is *not* active, honest
  empty states, `:focus-visible` rings throughout.
- **Copy corrections.** Dropped the unsupported "Vegas-beating accuracy" /
  "beating Vegas on 4/4 stats" claims — points MAE is 4.906 against a ~4.5
  closing-line baseline, and lower is better. Footer credited XGBoost; the
  production pipeline has used LightGBM since Phase 8.
- Props board: removed a duplicated "Model" column that rendered `line` twice;
  it now compares model over-probability against the book's implied probability.
- Design record with the reference lock and decision ledger:
  `docs/design/landing-and-board-redesign.md`.

### Metrics
- `tsc -b`, `eslint`, `vite build`: all clean.
- Playwright pass at 1440x900 and 390x844 against stubbed `/v1` fixtures:
  0 console errors, 0 page errors, 0px horizontal overflow at both widths.
- Contrast on canvas: ink 15.6:1, muted 7.0:1, subtle 5.3:1, accent 5.0:1,
  CTA text on orange 4.97:1 (was 3.7:1 with white).
- Landing bundle 140.2 kB / 45.2 kB gzipped; CSS 34.6 kB / 9.2 kB gzipped.

### Pending
- Odds fetcher is still stubbed, so the props board has no real book lines in
  production. The landing hero rail is labelled "sample projection" for that
  reason.
- Team-total MAE (15.4 vs a target of 8.0) is published on the accuracy table as
  "not yet" and stays there until Phase 8 closes it.
- No visual-regression baseline is committed; the Playwright harness used for
  review lives outside the repo.

### Next
- Wire real sportsbook lines into `PlayerCard` so the rail can show the book
  marker in the product, not only on the landing page.
- Consider promoting the screenshot harness into `dashboard/` as a checked-in
  visual smoke test.

## 2026-07-26 — Security hardening pass

### Done
- **Rate-limit bypass closed.** `_client_ip` took the last `X-Forwarded-For` entry with the hop count implied rather than stated; it is now driven by a `TRUSTED_PROXY_HOPS` setting (default 1, `0` ignores the header entirely). Getting this wrong fails in both directions - too far left and callers choose their own bucket, too far right and every caller shares one.
- **Correlated fail-open removed.** The limiter allowed every request when Redis was unreachable. Because the ingest stampede lock in `routes/games.py` also defaults to acquired on a Redis error, one outage removed both abuse controls simultaneously. The limiter now degrades to a bounded in-process counter.
- **Error sanitization is no longer bypassable.** Five routes caught `PredictionError` and re-raised `detail=str(e)`, so the sanitizing handler added in CHA-8 never fired on the paths that most commonly raise. Added a `NotFoundError` subclass for messages we author (safe to echo); a bare `PredictionError` now reaches the app-level handler as intended.
- **MLflow and Optuna moved to a `training` extra.** `CLAUDE.md` states MLflow is not deployed in production, yet it was a hard runtime dependency pulling flask, werkzeug, gunicorn, graphene, gitpython and pyarrow into the API image. Runtime lockfile went from **115 to 62 packages**.
- **`ALLOWED_ORIGINS="*"` is now rejected at startup.** Survivable today only because `allow_credentials` defaults to False - two settings in different files with nothing coupling them.
- CSP, HSTS and COOP added to `SecurityHeadersMiddleware`, with `/docs` and `/redoc` exempted so Swagger still renders.
- `DELETE /v1/games/{game_id}/cache` now pattern-validates `game_id` like every other route in that file.
- Ruff's `S` (flake8-bandit) ruleset enabled - it was off, so the linter caught zero security issues and a `# noqa: S311` already existed for a rule that was not enabled. All 14 findings triaged: md5 cache keys marked `usedforsecurity=False`, `urlopen` calls routed through a scheme-checking helper, jitter suppressions justified inline, and a silent `except: pass` in `scripts/ingest_recent.py` now reports failures.
- `docker-compose.yml`: the Fernet key default used `$(...)` inside a YAML value, which Compose does not evaluate - every deployment shared one literal non-key and Airflow's connection encryption was worthless. Now fails closed, as does the Airflow admin password. All published ports bound to `127.0.0.1`.
- `dashboard` is served by `serve` instead of `vite preview` (explicitly not a production server, and `npx` re-resolved the package at container start); dropped the `.up.railway.app` wildcard host.
- `MODEL_DIR` resolved from `__file__` rather than the process working directory.
- The repo's only raw-SQL f-string (`scripts/ingest_recent.py`) is parameterized.
- CI gained `pip-audit`, `npm audit`, and gitleaks secret scanning; added Dependabot targeting `railway`. Nothing checked the pinned dependencies against a CVE feed.
- `SECURITY.md` now states the threat model explicitly - that the API is intentionally unauthenticated and `/docs` is public, and that `models/*.joblib` are pickle-based and loaded at web-process startup.

### Fixed during review
A `ce-security-reviewer` pass on the first draft caught three things that would have broken the build or the local stack, and two that weakened the fixes themselves:

- **`docker-compose.yml` did not parse.** A colon-space inside an unquoted YAML plain scalar (the Fernet error message) made the entire file unreadable - not just the airflow services, but `docker compose up db` too. Values quoted; `docker compose config -q` added to CI.
- **`ruff check .` failed.** The `S` triage covered `chalk/`, `scripts/` and `tests/` but not `alembic/env.py`, which CI does check. The "ruff clean" claim in the first draft of this entry was simply wrong. Fixed by logging the swallowed exception there.
- **Both lockfiles were compiled on Windows without `--universal`**, which pinned `pywin32` unconditionally (uninstallable on the CI runner), dropped `uvloop`, and unpinned `nvidia-nccl-cu12` - a package pip would still install into the image, so it would have been the one unpinned dependency and also the one `pip-audit` never saw. Regenerated with markers.
- **`serve` was a devDependency** while being the dashboard's production start command; Railway prunes dev dependencies, so the frontend would have crash-looped. Moved to `dependencies`.
- **A `TRUSTED_PROXY_HOPS` set higher than the real hop count was worse than the old code** - the attacker picks their own bucket while honest traffic collapses into one. Now bounded (`ge=0, le=4`), the selected entry must parse as an IP, and the peer-fallback path logs once so a misconfiguration is visible.
- **The local-counter overflow reset every caller's count**, making the ceiling resettable by the party it constrains. Now fails closed for new keys instead.
- **`_urlopen_https` did not survive redirects** - urllib follows them by default and the stock handler permits `http` and `ftp` targets. Added a redirect handler that re-checks the scheme per hop, and corrected the docstring, which had overstated the guarantee.

### Fixed after first CI run
The new workflow is the first thing to have ever run this suite on a UTC machine, and it went red immediately. Neither failure was caused by the security changes; both were latent and are fixed here because the new gate is what surfaced them.

- **`test_today_games_no_stale_fallback` is timezone-dependent.** It asserted the response date equalled `date.today()` - the *runner's* local date - while `/v1/games/today` computes the date in `America/New_York`. The two disagree for the four to five hours between 8 PM ET and midnight ET, which is exactly when the first CI run happened. The test now derives the expected date from the same zone the route uses, so it no longer depends on where or when it runs. The three other `date.today()` call sites in that file were doing the same thing as mock data and were changed to match.
- **`pyasn1` 0.6.3 carried PYSEC-2026-3455/3456/3457** (transitive, via `pyasn1-modules` ← `google-auth`), all fixed in 0.6.4. Bumped in both lockfiles. Worth recording that a plain recompile did *not* pick this up - uv treats existing pins in the output file as preferences, so the bump needed `--upgrade-package pyasn1`. A recompile alone is not a dependency update.

### Not changed
- The `pip-audit` step stays a hard failure. Every dependency here is pinned, so a fix is normally a one-line bump; the workflow now documents `--ignore-vuln` as the escape hatch for an advisory with no published fix, so the next person patches the gate rather than deleting it.

### Dashboard dependency audit
With `pip-audit` green, the audit job's failure moved to its next step. `npm audit` reported 8 high-severity advisories in the dashboard, including path traversal and arbitrary file read in vite, all with a non-breaking fix that had simply never been taken. Taken now - lockfile only, no direct dependency moved, lint clean and build passing.

`npm audit --audit-level=high` is replaced by `.github/scripts/audit-gate.mjs`. The flag fails on advisories with no available fix as readily as on ones you are ignoring, and what remains here is exactly that category: `react-router` can only be cleared by the 6 → 7 major, which is a product decision this branch deliberately does not make. The gate blocks on what can be fixed today and prints the rest into the job summary, so the unfixable stay visible rather than pinning the job red forever.

Also verified the regenerated lockfile with a real `npm ci` inside `node:20-alpine`. A lockfile written on Windows is not necessarily installable on Linux - the same lesson `requirements.txt` taught earlier in this branch, and it bit all three sibling repos in this security pass.
- Also: `get_redis` built a new connection pool per request; ReDoc's webfonts were blocked by the docs CSP.

### Metrics
- Tests: **334 passed** (was 317). New coverage for XFF hop handling and IP validation, the local-counter fallback, its fail-closed overflow, window rollover, and the `TRUSTED_PROXY_HOPS` bounds.
- Ruff: clean on `ruff check .` with `S` enabled (verified against the same command CI runs).
- Runtime lockfile: 115 -> 64 packages.

### Pending
- Authentication on the public API is deliberately out of scope - it would break the deployed dashboard and is a product decision.
- The in-memory OAuth-style stampede lock and rate-limit fallback remain per-process; both assume a single replica.

### Next
- Decide whether `TRUSTED_PROXY_HOPS=1` matches the live Railway topology, and confirm `ALLOWED_ORIGINS` is set explicitly in the Railway dashboard.

## 2026-07-06 (later) — CHA-8: API error-response hardening

### Done
- Sanitized the app-level 500 handlers in `chalk/api/main.py`: `PredictionError`/`IngestError` now return a generic message + error type and log the real exception server-side (structlog `prediction_error`/`ingest_error` events with request path). Raw exception text (upstream URLs, hostnames, driver errors) no longer reaches anonymous callers. `FeatureError` (422) keeps meaningful input-related detail by design.
- The other two CHA-8 items (constant-time invalidation-token compare, `.env.example` CORS guidance) were already shipped in PR #34.

### Metrics
- Tests: 321 passed (318 + 3 new handler tests asserting no internal detail leaks); ruff clean.

### Pending
- Remaining audit tickets CHA-9…CHA-15.

### Next
- CHA-9 (shared Redis pool + SCAN) — same file neighborhood, natural follow-up.

## 2026-07-06 — Security audit: CI, dependency pinning, API abuse protection

### Done
- Full repo security/quality audit → 11 Linear tickets (CHA-5…CHA-15); implemented the three High-priority ones on `claude/repo-security-audit-ljdr3d`.
- **CI (CHA-6):** `.github/workflows/ci.yml` runs ruff + pytest (backend) and npm lint + build (dashboard) on every PR/push to `railway`/`main`; added `[tool.ruff]` config; fixed all 86 existing lint errors incl. dead cache-read in `props.py` and an eslint error in `dashboard/src/main.tsx`.
- **Dependency pinning (CHA-7):** committed `requirements.txt`/`requirements-dev.txt` lockfiles (uv pip compile); Dockerfile installs from the lockfile, pins `python:3.11.15-slim`, runs as non-root.
- **Abuse protection (CHA-5):** per-IP Redis rate limiting middleware (fail-open, health/docs exempt, stricter limit on inference routes); `nocache` cache bypass now requires the invalidation token (constant-time compare); Redis NX lock prevents `/v1/games/today` auto-ingest stampedes.

### Metrics
- Tests: 318 passed (309 baseline + 9 new rate-limit/nocache tests); ruff: 0 errors; dashboard lint/build: clean.
- All 18 committed model artifacts verified to load under the pinned dependency set; prod lockfile alone boots the API.

### Pending
- `ruff format` normalization deferred (would touch 104 files — separate mechanical PR).
- Docker image build not verifiable in the dev sandbox (no daemon); Railway deploy build is the verification.
- Remaining audit tickets CHA-8…CHA-15 (Medium/Low) unstarted.

### Next
- Merge PR into `railway` after CodeRabbit review; then pick up CHA-8 (error-response hardening) and CHA-9 (shared Redis pool) which touch the same files while context is fresh.

## 2026-07-05 (later) — MLB slice 1 merged & deployed
### Done
- Merged PR #28 (`feature/mlb-expansion` → `railway`, merge `c94b73b`).
- Applied migration `f6a7b8c9d0e1` to **production Supabase**: 5 `mlb_*` tables + 4 indexes created, RLS enabled to match the NBA tables, `alembic_version` advanced to `f6a7b8c9d0e1`. Verified NBA tables intact (154k player logs).
- Captured loop learnings in `docs/solutions/2026-07-05-feature-mlb-expansion.md`.
### Pending
- Operator backfill (`python scripts/mlb_backfill.py`) from an env that can reach statsapi.mlb.com — the tables are live but empty.
### Next
- Promote durable learnings (CLAUDE.md MLB-ingestion subsection, chalk-review checklist additions) as small follow-ups; then the MLB feature-engineering slice.

## 2026-07-05

### Done
- **MLB expansion, slice 1 (data foundation)** on `feature/mlb-expansion` via the new `/chalk-feature` workflow (brainstorm → plan → work → review → ship, five specs in `specs/feature-mlb-expansion/`).
- New additive `chalk/mlb/` package: 5 ORM tables on the shared `Base` (`mlb_teams`, `mlb_players`, `mlb_games`, `mlb_batter_game_logs`, `mlb_pitcher_game_logs`), MLB StatsAPI fetcher (keyless, httpx, disk cache + exponential backoff → `IngestError`), warn-style row-count validation.
- Domain correctness baked into the schema: gamePk identity (doubleheader-safe matchup uniqueness incl. `game_number`), separate batter/pitcher log tables (two-way players get one row in each), `outs_recorded` integer instead of base-3 IP floats, postseason flag from `gameType`, `abstract_state` (upstream Preview/Live/Final) as the canonical finality signal.
- Runners: resumable `scripts/mlb_backfill.py` (2018→present, progress file flushed every 25 games, per-game error isolation, live windows never disk-cached) and cron-ready `scripts/mlb_ingest_daily.py` (exit 0/1 contract mirroring `railway_ingest.py`; not yet wired to a Railway service by design).
- Additive Alembic migration `f6a7b8c9d0e1` (up/down round-trip verified; no existing table touched — safe on shared Supabase).
- Independent 8-angle review (line-by-line, removed-behavior, cross-file, reuse, simplification, efficiency, altitude, conventions) + fixes for all blocking findings.

### Metrics
- Full suite: **301 passed** (baseline 255 → +46 net new); `tests/test_mlb/` = 53 tests; new-module coverage 93% (fetcher 94%, models/validate 100%, backfill 81%, daily 90%).
- 1 known failure: pre-existing timezone flake `test_today_games_no_stale_fallback` (NBA games API test, unrelated to this diff — fails only in the ~4h window after midnight UTC).

### Pending
- PR into `railway` + CodeRabbit triage; post-merge `alembic upgrade head` on Supabase; operator-run backfill (~19k games at ~1 req/s).
- Verify pitcher win/loss/save/hold are per-game flags on first live ingest (proxy blocked statsapi.mlb.com from the dev environment).

### Next
- Slice 2: MLB feature engineering (rolling windows with the `as_of_date` gate, opposing-pitcher profiles, park factors) on a fresh `feature/` branch; `core/` refactor branch to de-duplicate NBA↔MLB helpers.


## 2026-07-04

### Done
- Added the **Chalk Dev Flow** — agentic, self-correcting Git workflows under `.claude/`, modeled on the Compound Engineering loop (brainstorm → plan → work → review → ship → compound) and adapted to Chalk.
- Restructured to a Windsurf-style two-layer design: **one self-contained slash command per branch type** (the orchestrators) + **reusable phase skills** they invoke.
  - 13 branch-type workflows: `.claude/commands/chalk-{feature,bugfix,hotfix,refactor,perf,experiment,chore,docs,test,style,ci,build,release}.md`.
  - 6 phase skills: `.claude/skills/chalk-{brainstorm,plan,work,review,ship,compound}/SKILL.md`.
  - 5 spec templates in `.claude/templates/` + an index `.claude/README.md`.
- Each workflow is self-contained with `## MCP Integration` (uses whatever MCP servers are connected — trackers, Git hosting, CI, quality gates — no specific one assumed), `## Resuming` (skip completed phases on restart), and `## Steps` with **loop-back error recovery** (later phase fails → return to `chalk-work`/`chalk-plan`) and **loop caps** (stop after 3 no-progress rounds and ask the user).
- Codified the branch-naming convention with the hard rule: all work branches off `railway`, PRs target `railway`, and `main` is touched only by the deliberate `railway → main` promotion inside `/chalk-release`.
- Each run scaffolds `specs/<branch-slug>/` with the five specs: planning, design, implementation (API + DB + security), testing, deployment.
- Added a CI enforcement of the golden branch rule: `.github/workflows/branch-guard.yml` fails PRs into `main` that don't come from `railway`/`release/*`, and PRs into `railway` whose branch lacks an approved `<prefix>/`.

### Metrics
- 13 workflow commands + 6 phase skills + 5 templates + 1 README = 25 markdown files, plus 1 CI workflow.
- No application code touched; test suite unaffected.

### Pending
- Dogfood on a real branch; tune per-type step lists and loop caps from usage.
- **Manual (admin):** make `branch-guard` a required status check on `main` and `railway` via branch protection (steps documented in `.claude/README.md`) — a workflow can't self-require.

### Next
- Run `/chalk-feature` on the next piece of work and refine the phase skills from what surfaces.

---

## 2026-04-16 (Phase 9 AI Injury Agent)

### Done
- Added Gemini-backed NBA injury ingestion from ESPN's public injury endpoint with structured JSON extraction, DB player matching, and upsert summaries.
- Wired Airflow injury refresh tasks to `fetch_and_store_injuries()` and kept compatibility wrappers for existing cron scripts.
- Added `GEMINI_API_KEY` configuration and documentation, plus a standalone manual injury-agent runner.
- Updated player prediction responses and the dashboard `InjuryBadge` to default missing statuses to `Active`.
- Expanded injury fetcher tests for ESPN parsing, Gemini JSON handling, player matching, missing API key behavior, and skip/error paths.

### Pending
- Run the manual script against real ESPN/Gemini credentials after `GEMINI_API_KEY` is configured locally or in Railway.

---

## 2026-04-16 (README + Devpost Draft)

### Done
- Replaced placeholder root `README.md` with a full project README covering overview, features, stack, repo layout, setup, run/test commands, key API routes, guardrails, and production notes
- Added `DEVPOST_DRAFT.md` with a complete submission draft (project story, built-with stack, links, and media checklist)
- Updated Devpost draft wording to first-person solo-project voice and simplified challenge explanations for non-technical readers
- Added `DEVPOST_DRAFT.md` to `.gitignore` so the draft remains local-only
- Updated `TODO.md` session notes and current status to reflect documentation work and remaining Phase 8 tasks
- Added a `Project Visuals` section in `README.md` with embedded architecture, model-metrics, and API-latency images plus short explanatory captions
- Added GitHub community standards files: `CODE_OF_CONDUCT.md`, `CONTRIBUTING.md`, `LICENSE` (MIT), `SECURITY.md`, issue templates, and a pull request template

### Metrics
- Documentation coverage expanded from a 1-line README to a complete onboarding and usage guide
- No runtime code changes; API/model/ingestion behavior remains unchanged

### Pending
- Finish Phase 8 items: edge tracking dashboard, monthly retraining automation, and final benchmark/CLV report
- Validate latest Railway cron runs and resolve remaining data freshness/odds ingestion blockers

### Next
- Implement real odds ingestion in production cron flow
- Build edge tracking visualization/reporting and wire monthly retrain execution
- Add quickstart screenshots/GIF to README for easier first-time onboarding

---

## 2026-04-19 (Playoff Feature & Prediction Context)

### Done
- Added `playoff_round` feature to `chalk/features/situational.py` — derived from game ID position 5 (NBA format `004SSRGGGG` where R=round 1-4), defaults to 1 for unexpected formats, 0 for non-playoff games
- Confirmed `is_playoffs` feature in `get_situational_features` already reads `game.is_playoffs` correctly from DB (set on ingest by previous commit)
- Added `prediction_context` warning log in `chalk/predictions/player.py` when generating predictions for playoff games — logs `season_type=playoff`, `model_trained_on=regular_season`, `accuracy_caveat=true`
- No model weights or training logic changed — context flagging only

### Metrics
- New feature `playoff_round` flows through pipeline automatically (dict merge in `generate_features`)
- Unseen by existing models (will be 0.0 via `_align_features` fallback) — no impact on current predictions

### Pending
- Models have not been retrained with playoff data — playoff_round feature is available but unused by current model weights
- Playoff prediction accuracy may differ from regular-season benchmarks

### Next
- Monitor playoff prediction logs for `prediction_context` warnings
- Consider retraining with historical playoff data once enough 2026 playoff games are ingested

---

## 2026-04-19 (Playoff Game Ingestion Support)

### Done
- `ingest_player_season` now fetches both "Regular Season" and "Playoffs" season types — previously hardcoded to Regular Season only, which excluded all playoff game logs
- `ingest_team_season` now fetches both season types as well
- Added `_is_playoff_game_id()` helper — detects playoff games from game ID prefix (`004` = playoffs, `002` = regular season)
- `ingest_today_scoreboard` now sets `is_playoffs` on game records based on game ID prefix (ScoreboardV2 and CDN fallback both return playoff games without filtering)
- `upsert_games` changed from `on_conflict_do_nothing` to `on_conflict_do_update` so `is_playoffs` flag can be corrected on re-ingest
- All game record creation paths (`ingest_today_scoreboard`, `ingest_player_season`, `ingest_team_season`) now include `is_playoffs` in game rows
- Confirmed no-games paths (`no_games_yesterday`, `no_games_today`, `validate_row_counts` with 0 games) already handle irregular playoff schedules gracefully
- Updated CLAUDE.md with playoff mode documentation

### Metrics
- No ML/prediction logic changed — ingestion-only fix
- Playoff game logs will now appear in `player_game_logs` and `team_game_logs` tables

### Pending
- Existing games already in DB still have `is_playoffs=False` — will be corrected on next re-ingest
- Models were trained on regular-season data only; playoff prediction accuracy may differ

### Next
- Monitor first playoff ingest run to confirm playoff game logs are captured
- Consider whether models need playoff-specific retraining or adjustments

---

## 2026-04-16 (Browser Headers + CDN Fallback)

### Done
- Added CDN fallback for ScoreboardV2: when stats.nba.com times out, fetches from `cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json` (no auth, no bot detection)
- Reduced default timeout from 60s to 30s (`NBA_API_TIMEOUT` setting) and retries from 5 to 3 (`NBA_API_MAX_RETRIES` setting) — configurable via env vars
- Both settings added to `chalk/config.py` as pydantic-settings fields
- Browser-like headers (`NBA_HEADERS`) with Sec-Fetch-* and x-nba-stats-* were already present; kept as-is
- Pre-request jitter (0.5–1.5s) already present in `_fetch_with_backoff`; kept as-is

### Metrics
- Worst-case per-endpoint failure time: ~1.5 min (was ~5 min with 60s × 5 retries)
- CDN fallback adds a reliable scoreboard seeding path that bypasses stats.nba.com entirely

### Pending
- Circuit breaker for player ingestion loop not yet on this branch (was in reverted commits)

### Next
- Re-apply circuit breaker pattern to `scripts/railway_ingest.py` to cap total cron runtime
- Monitor next ingest run for CDN fallback usage via `scoreboard_cdn_fallback_used` log event

---

## 2026-04-14 (Vite Allowed Hosts Fix)

### Done
- Updated `dashboard/vite.config.ts` to allow Railway staging and preview hostnames in both `server.allowedHosts` and `preview.allowedHosts`
- Added `thepaint-staging.up.railway.app` and `.up.railway.app` wildcard alongside the existing production host
- Fixes "Blocked request. This host is not allowed." error on `thepaint-staging.up.railway.app`

### Metrics
- No functional changes — host allowlist only

### Pending
- None

### Next
- Verify staging environment loads without blocked-host errors after deploy

---

## 2026-04-14 (Dashboard Player Name Display Fix)

### Done
- Fixed `PlayerCard`, `PropsBoard`, and `FantasyBoard` components to display `player_name` with a `|| String(player_id)` fallback when name is missing or empty
- Root cause: old ingest code stored `str(player_id)` as player name when no name was available; components now degrade gracefully instead of rendering blank headers
- Changes: `dashboard/src/components/PlayerCard/PlayerCard.tsx`, `PropsBoard/PropsBoard.tsx`, `FantasyBoard/FantasyBoard.tsx`

### Metrics
- No logic or styling changes — display-only fix

### Pending
- DB backfill needed: players ingested before `nba_fetcher.py` header/proxy fix still have numeric string names in the `players` table

### Next
- Backfill `players.name` using `nba_api.stats.static.players` lookup for any rows where `name` is all digits

---

## 2026-04-14 (Injury Ingest FK Crash Fix)

### Done
- Added `_filter_valid_player_ids()` to `chalk/ingestion/injury_fetcher.py` — queries `players` table before bulk upsert and drops rows whose `player_id` has no FK match
- Prevents `ForeignKeyViolationError` crash when hardcoded/static-resolved player IDs (e.g. LJ Cryer=1641940, Adama Bal=1642380) don't exist in `players`
- Added 2 tests for the FK filter (missing-player filtering, empty-input passthrough)
- Updated CLAUDE.md with production deployment notes (railway branch policy, Airflow local-only, injury fetcher tiers, ScoreboardV2 CDN fallback, validate_row_counts warn behavior)

### Metrics
- 9/9 injury fetcher tests pass

### Pending
- Players resolved from static/hardcoded fallback still won't have injury data tracked until they exist in `players` table

### Next
- Consider auto-inserting minimal `players` rows for fallback-resolved IDs so their injuries are captured

---

## 2026-04-14 (Railway Ingest Validation Crash Guard)

### Done
- Updated `scripts/railway_ingest.py::validate_row_counts` so `log_count == 0` now emits `validation_failed_no_player_logs` as a warning and returns, instead of raising a `RuntimeError` that crashes the service.
- Marked the ingest run as failed (`failed = True`) in that warning path so the cron still exits with status code `1` after completion.

### Metrics
- Validation behavior changed from exception-based crash to warning + failure flag for missing yesterday `player_game_logs`.

### Pending
- Verify the next Railway ingest cron run reports the warning and exits non-zero without mid-run service crash when stats ingestion is skipped/timeouts occur.

### Next
- Monitor `validation_failed_no_player_logs` frequency and pair with ScoreboardV2 timeout telemetry to reduce missed-stat ingest windows.

---

## 2026-04-14 (Injury Unicode + Rookie Fallback Fix)

### Done
- Updated `chalk/ingestion/injury_fetcher.py::_normalize_player_name` to strip Unicode diacritics via `unicodedata.normalize("NFKD", ...)` before punctuation/suffix cleanup, so names like `Dončić`, `Vučević`, and `Jović` normalize to ASCII equivalents.
- Added hardcoded rookie fallback IDs for unresolved 2025 names currently missing from `nba_api` static list resolution (`LJ Cryer`, `Adama Bal`) after DB + static lookup miss.
- Added resolver test coverage for diacritic-insensitive static matching (`Luka Dončić` vs `Luka Doncic`) and hardcoded rookie fallback behavior.

### Metrics
- `pytest tests/test_ingestion/test_injury_fetcher.py -v` passed: 7/7 tests.

### Pending
- Monitor production ingest logs for any additional 2025 rookies still hitting `player_not_found`.

### Next
- Extend `_HARDCODED_PLAYER_ID_FALLBACKS` if new rookies appear before `nba_api` static data catches up.

---

## 2026-04-14 (Injury Ingest Name Resolution Fix)

### Done
- Restored fallback player resolution in `chalk/ingestion/injury_fetcher.py` using `nba_api.stats.static.players` when direct DB name match fails.
- Added normalized name matching (lowercase, punctuation stripped, Jr./III-style suffix removal) to resolve variants such as `Jimmy Butler III`, `T.J. McConnell`, and `Day'Ron Sharpe`.
- Added `player_resolved_from_static` logging when static fallback resolves a player; `player_not_found` now only logs after both DB and static lookup fail.
- Follow-up refinement: clarified `resolve_player_id` no-match return to explicit `None` and strengthened fallback tests to patch `nba_static_players.get_players` (exercising real lookup-building + cache behavior).
- Added/updated tests in `tests/test_ingestion/test_injury_fetcher.py` for DB-first resolution, static fallback resolution, and no-match behavior.

### Metrics
- `pytest tests/test_ingestion/test_injury_fetcher.py -v` passed: 6/6 tests.

### Pending
- Validate the next production ingest run to confirm `player_not_found` noise is eliminated for known NBA players.

### Next
- If any remaining misses appear in production logs, extend normalization rules for additional edge-case suffix/name patterns.

---

## 2026-04-14

### Done
- Reverted the `railway` branch back to commit `3b88695d0d1f31f07e03415216e9af09eebb5dd5` (security hardening baseline) due to post-deploy crashes.
- Rolled back all subsequent API, ingestion, dashboard, model, script, and test changes introduced after that commit.

### Metrics
- Attempted `git revert --no-commit 3b88695d0d1f31f07e03415216e9af09eebb5dd5..HEAD`; it failed on a merge commit requiring mainline selection.
- Completed equivalent merge-aware no-commit reverts for the same range, resulting in a single rollback commit target.

### Pending
- Validate Railway redeploy and run production smoke checks after push.

### Next
- Isolate the post-deploy crash root cause from reverted commits and reintroduce fixes incrementally.

---

## 2026-03-16 (Session 8)

### Done
- Implemented Optuna hyperparameter search with walk-forward CV and MedianPruner trial pruning (`chalk/models/tuning.py`)
- Built LGBMStatModel as drop-in LightGBM alternative to BaseStatModel (`chalk/models/lgbm.py`)
- Built StackedEnsemble meta-learner blending XGBoost + LightGBM + historical median via Ridge regression (`chalk/models/ensemble.py`)
- Created full Phase 8 training pipeline script (`scripts/train_ensemble.py`) with `--tune-only`, `--skip-tune`, `--n-trials` options
- Extended model registry with `save/load_lgbm_model` and `save/load_ensemble_model` functions
- Added 14 new tests: 6 LightGBM, 3 Optuna tuning, 5 stacking ensemble
- Ran full Optuna tuning (50 trials per stat per model type = 400 total trials) on real data
- Updated prediction pipeline to use LightGBM as primary model for pts/reb/ast/fg3m (`chalk/predictions/player.py`)

### Metrics
- 198 tests passing (14 new Phase 8 + 184 existing), 1 pre-existing scaffold test failure (Supabase URL vs local URL assertion)
- Optuna best CV MAEs: pts_lgbm=4.9745, reb_lgbm=2.0807, ast_lgbm=1.4393, fg3m_lgbm=0.8608
- LightGBM test MAEs: pts=4.906 (+0.7%), reb=1.995 (+1.2%), ast=1.454 (+1.1%), fg3m=0.907 (+3.5%)
- Stacking ensemble did NOT improve over standalone LightGBM — XGB and LGBM too correlated
- LightGBM now the primary model in production prediction pipeline

### Pending
- Edge tracking dashboard not yet built
- Monthly retraining job not yet created
- Same blockers from previous session (stale dashboard data, stubbed odds fetcher)

### Next
- Build edge tracking dashboard (model edge vs. closing line)
- Create monthly retraining script (`scripts/retrain_monthly.py`)
- Explore feature engineering improvements to push PTS/REB/AST past 2% threshold

---

## 2026-03-16

### Done
- Added Railway deployment configuration (`railway.json`, `railway.ingest.json`, `railway.predict.json`)
- Wrote standalone cron scripts (`scripts/railway_ingest.py`, `scripts/railway_predict.py`) that replicate Airflow DAG logic without Airflow dependency
- Confirmed TimescaleDB features are NOT used in migrations — Supabase (plain PostgreSQL) is fully compatible
- Confirmed model `.joblib` files are committed to git and baked into the Docker image — no ephemeral storage issue
- Set up `ingest` and `prediction` cron services on Railway (7 AM UTC and 6 PM UTC daily)
- Fixed builder from Railpack to Dockerfile on both cron services
- Clarified Supabase connection: Session Pooler (port 5432) is correct for asyncpg; Direct Connection is IPv4-incompatible on Railway
- Added `railway-deployment` skill to `.agents/skills/`
- Added `ensemble-tuning` skill to `.agents/skills/` for Phase 8
- Updated CLAUDE.md tech stack and added Production Deployment section
- Added Session Rules section to CLAUDE.md

### Metrics
- Cron services deployed and confirmed running (crash = script error, not infra issue)
- `web` API health check: `{"status":"ok","checks":{"database":"ok","redis":"ok"}}`
- Dashboard still showing stale 3/8 data — DB gap not yet resolved

### Pending
- Cron services still crashing (`No module named 'chalk'` was root cause — fixed by switching to Dockerfile builder, but latest run needs verification)
- Dashboard showing games from 2026-03-08 — needs backfill of 3/9 through 3/15
- Odds fetcher (`fetch_odds_lines`) is stubbed — does not actually fetch odds
- MLflow not deployed in production — experiment tracking disabled in prod
- Phase 8 (Ensemble & Tuning) not started

### Next
- Verify cron services succeed on next scheduled run (ingest at 07:00 UTC, predict at 18:00 UTC)
- Run one-time backfill to populate missing game data from 3/9–3/15
- Implement actual odds fetching in `scripts/railway_ingest.py` / `chalk/ingestion/odds_fetcher.py`
- Begin Phase 8: Optuna hyperparameter search starting with `pts` model
