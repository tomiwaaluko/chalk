# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Chalk** — an NBA Statline Predictor. A machine learning system that predicts NBA player and team statlines for any given matchup. It powers four outputs:
- Player stat predictions (PTS, REB, AST, STL, BLK, TO, 3PM, FG%)
- Team-level game projections (total points, pace, offensive/defensive rating)
- Over/under probability distributions for sports betting
- Fantasy scoring projections (DraftKings, FanDuel, Yahoo)

The architecture overview lives in `docs/OVERVIEW.md`, and phase planning docs live in `docs/roadmap/`.

## Tech Stack

| Layer | Technology |
|---|---|
| Language | Python 3.11+ |
| Database | PostgreSQL 15 + TimescaleDB |
| ORM / Migrations | SQLAlchemy 2.0 + Alembic |
| Data Processing | pandas + polars |
| Feature Pipelines | scikit-learn Pipelines |
| ML Models | XGBoost + LightGBM |
| Probabilistic Output | MAPIE + quantile regression |
| Experiment Tracking | MLflow |
| API | FastAPI (async) |
| Task Scheduling | Railway Cron Jobs (prod) / Apache Airflow (local) |
| Caching | Redis |
| Frontend | React + Recharts |
| Containerization | Docker + Docker Compose |
| Testing | pytest + pytest-asyncio |

## Repo Structure

```
chalk/
├── CLAUDE.md                        ← you are here
├── .agents/
│   └── skills/                      ← repo agent skill files
│       ├── feature-engineering/
│       ├── mlflow-tracking/
│       ├── api-patterns/
│       ├── data-ingestion/
│       └── model-training/
├── alembic/                         ← database migrations
│   └── versions/
├── chalk/
│   ├── __init__.py
│   ├── config.py                    ← settings via pydantic-settings
│   ├── db/
│   │   ├── __init__.py
│   │   ├── session.py               ← async SQLAlchemy engine + session factory
│   │   └── models.py                ← ORM table definitions
│   ├── ingestion/
│   │   ├── __init__.py
│   │   ├── nba_fetcher.py           ← nba_api wrapper with backoff + caching
│   │   ├── odds_fetcher.py          ← Odds API integration
│   │   └── injury_fetcher.py        ← injury report ingestion
│   ├── features/
│   │   ├── __init__.py
│   │   ├── rolling.py               ← rolling window averages
│   │   ├── opponent.py              ← opponent defensive profile features
│   │   ├── situational.py           ← rest days, home/away, context features
│   │   ├── roster.py                ← injury/teammate availability features
│   │   └── pipeline.py              ← master feature pipeline
│   ├── models/
│   │   ├── __init__.py
│   │   ├── base.py                  ← base trainer class
│   │   ├── player.py                ← per-stat player models
│   │   ├── team.py                  ← team total / pace models
│   │   └── registry.py              ← MLflow model registry helpers
│   ├── predictions/
│   │   ├── __init__.py
│   │   ├── player.py                ← player prediction engine
│   │   ├── team.py                  ← team prediction engine
│   │   └── distributions.py         ← quantile → probability distributions
│   ├── betting/
│   │   ├── __init__.py
│   │   └── over_under.py            ← O/U probability + edge calculation
│   ├── fantasy/
│   │   ├── __init__.py
│   │   └── scoring.py               ← DK / FD / Yahoo score computation
│   └── api/
│       ├── __init__.py
│       ├── main.py                  ← FastAPI app entrypoint
│       ├── dependencies.py          ← shared FastAPI dependencies
│       └── routes/
│           ├── players.py
│           ├── teams.py
│           ├── games.py
│           └── health.py
├── airflow/
│   └── dags/
│       ├── daily_ingest.py
│       └── daily_predict.py
├── tests/
│   ├── conftest.py
│   ├── test_features/
│   ├── test_models/
│   └── test_api/
├── scripts/
│   ├── backfill.py                  ← historical data backfill runner
│   └── train_all.py                 ← full model training pipeline
├── docker-compose.yml
├── Dockerfile
├── pyproject.toml
└── .env.example
```

## Database Schema

### Core Tables

```sql
players         (player_id, name, team_id, position, height_inches, weight_lbs, birth_date, is_active)
teams           (team_id, name, abbreviation, conference, division, arena, city)
games           (game_id, date, season, home_team_id, away_team_id, is_playoffs, status)
player_game_logs (log_id, game_id, player_id, team_id, min_played, pts, reb, ast, stl, blk,
                  to_committed, fgm, fga, fg3m, fg3a, ftm, fta, plus_minus, starter)
team_game_logs  (log_id, game_id, team_id, pts, pace, off_rtg, def_rtg, ts_pct, ast,
                  to_committed, oreb, dreb, fg3a_rate, created_at)
injuries        (injury_id, player_id, report_date, game_id, status, description, source)
betting_lines   (line_id, game_id, player_id, sportsbook, market, line, over_odds,
                  under_odds, timestamp)
predictions     (pred_id, game_id, player_id, model_version, as_of_ts, stat, p10, p25,
                  p50, p75, p90, created_at)
```

## The Non-Negotiable Rules

### 1. The as_of_date Leakage Rule — NEVER VIOLATE THIS
Every function that generates features MUST accept an `as_of_date: datetime` parameter.
Features may ONLY use data where `game_date < as_of_date`.
This is the single most important correctness constraint in the entire codebase.
Violating it produces falsely optimistic MAE scores and broken live predictions.

```python
# CORRECT
def get_rolling_avg(player_id: int, stat: str, window: int, as_of_date: datetime) -> float:
    # Only query logs where game_date < as_of_date
    ...

# WRONG — never do this
def get_rolling_avg(player_id: int, stat: str, window: int) -> float:
    # No date gate = data leakage
    ...
```

### 2. Idempotent Ingestion
All ingestion jobs must use upsert (INSERT ... ON CONFLICT DO UPDATE), never plain INSERT.
Re-running any ingestion job must produce the same database state.

### 3. Async All the Way Down
Database access uses asyncpg via SQLAlchemy async sessions.
API endpoints are all async def.
Never use synchronous database calls in the hot path.

### 4. Time-Series Validation Only
Never use random k-fold cross-validation on any sports data.
Always use walk-forward validation: train on seasons N through Y, validate on Y+1.
Training cutoff seasons: 2015–2022. Validation: 2022–23. Test: 2023–24.

### 5. One Model Per Stat
Do not build a multi-output model. Train separate XGBoost regressors for:
pts, reb, ast, stl, blk, to_committed, fg3m — one model per stat.
This enables independent feature sets and easier debugging per stat.

## Architecture Notes

### Data Pipeline
1. **Ingest** raw game logs via nba_api into PostgreSQL (seasons 2015+)
2. **Feature engineering** produces 60+ features per player-game: rolling averages (5/10/20 game), opponent defensive profiles, injury context, usage/role features, situational context
3. **Training** uses time-series walk-forward validation (never leak future data)
4. **Serving** via FastAPI with Redis caching (15-min TTL, refreshed on injury updates)
5. **Scheduling** via Railway Cron Jobs (production): `scripts/railway_ingest.py` at 07:00 UTC, `scripts/railway_predict.py` at 18:00 UTC. Airflow DAGs (`airflow/dags/`) remain for local development only — Airflow is not used in production.

### Key Design Decisions
- XGBoost over deep learning: tabular regression on <1M rows favors gradient boosted trees
- Opportunity Score (projected minutes x usage rate) is the single most predictive feature — must be recalculated at prediction time using current injury news
- Weight recent games 3x vs older games in training to handle role/age changes

### Ingestion Behaviors

**Injury fetcher — three-tier player resolution (`chalk/ingestion/injury_fetcher.py`):**
1. **DB lookup** — query `players` table by normalized name (lowercase, punctuation stripped, Jr./III suffixes removed).
2. **nba_api static fallback** — if DB misses, search `nba_api.stats.static.players` using the same normalization plus Unicode diacritic stripping (`unicodedata.normalize("NFKD", ...)` → ASCII). Logs `player_resolved_from_static` on success.
3. **Hardcoded rookie fallback** — if both lookups miss (e.g. 2025 rookies not yet in the nba_api static list), resolve from `_HARDCODED_PLAYER_ID_FALLBACKS` dict. Extend this dict when new names hit `player_not_found`.

**ScoreboardV2 timeout + CDN fallback:**
`ScoreboardV2` intermittently times out on Railway. A CDN fallback exists that retries via the NBA CDN endpoint. Do not remove this fallback path.

**`validate_row_counts` — warn, don't raise:**
When yesterday's `player_game_logs` count is zero (e.g. stats ingestion was skipped or timed out), `validate_row_counts` emits a `validation_failed_no_player_logs` warning and sets `failed = True` rather than raising a `RuntimeError`. The cron still exits with code `1` after completion.

**ESPN catch-up backfill (`scripts/backfill_espn_game_logs.py`):**
When ingest has been off for a while, or stats.nba.com / cdn.nba.com are unreachable, this script fills games, team logs and player logs for a date range from ESPN. It is a read-only dry run unless `--apply` is passed. ESPN event IDs are not NBA game IDs, so games are matched to stored rows by date and teams and an existing game is reused under its stored ID, never duplicated. It only inserts missing rows (plus repairs zero-point team rows); `--overwrite` replaces existing ones. Players are matched by name through `EspnPlayerResolver`; add missing ones to `_HARDCODED_PLAYERS` in `injury_fetcher.py`.

**Playoff mode (active ~April 19, 2026):**
The system is now operating during the NBA Playoffs. Key differences from regular season:
- Playoff game IDs use prefix `004` (regular season uses `002`). The helper `_is_playoff_game_id()` detects this from the third character of the game ID.
- `ingest_player_season` and `ingest_team_season` fetch both "Regular Season" and "Playoffs" season types so that playoff game logs are captured.
- `ingest_today_scoreboard` (both ScoreboardV2 and CDN fallback) returns playoff games — no season_type filter applied.
- Playoff schedules are irregular (0 games on many days). The `no_games_yesterday` / `no_games_today` log paths handle this gracefully without errors.
- The `is_playoffs` flag on `games` records is set automatically based on the game ID prefix.
- `upsert_games` uses `on_conflict_do_update` so that `is_playoffs` can be corrected on re-ingest.

## Naming Conventions

- Files: `snake_case.py`
- Classes: `PascalCase`
- Functions / variables: `snake_case`
- Constants: `UPPER_SNAKE_CASE`
- DB columns: `snake_case`
- MLflow experiment names: `chalk/{stat}/{model_type}` e.g. `chalk/pts/xgboost`
- MLflow run names: `{player_last_name}_{season}` e.g. `james_2024`
- API routes: `/v1/{resource}/{id}/{action}` e.g. `/v1/players/2544/predict`

## Environment Variables (see .env.example)

```
DATABASE_URL=postgresql+asyncpg://chalk:chalk@localhost:5432/chalk
REDIS_URL=redis://localhost:6379/0
ODDS_API_KEY=
MLFLOW_TRACKING_URI=http://localhost:5000
LOG_LEVEL=INFO
NBA_API_CACHE_DIR=.cache/nba_api
```

## Error Handling Patterns

- Raise custom exceptions from `chalk/exceptions.py`: `IngestError`, `FeatureError`, `PredictionError`
- Never swallow exceptions silently — always log before re-raising
- Use `structlog` for all logging (structured JSON logs)
- Retry logic: exponential backoff with jitter, max 5 retries, for all external API calls

## Testing Standards

- Every public function gets a pytest test
- Feature functions: test that `as_of_date` gate works correctly (no future data leaks)
- Ingestion: test with mocked nba_api responses (never hit real API in tests)
- API: use `httpx.AsyncClient` with the FastAPI test client
- Minimum coverage target: 80%

## Key Reference Numbers

- Target PTS MAE: ≤ 5.0 (Vegas baseline ~4.5)
- Target REB MAE: ≤ 2.5
- Target AST MAE: ≤ 2.0
- Target 3PM MAE: ≤ 1.2
- Target Team Total MAE: ≤ 8.0
- API latency target: < 500ms p99
- Training data: 2015–2024 seasons (~9 seasons, ~1.2M player-game rows)
- Active players tracked: top 150 by minutes per game

## Production Deployment

The project runs on Railway (production) with the following service layout:

| Service | Type | URL / Notes |
|---|---|---|
| `web` | Web service | FastAPI API — `web-production-4c591.up.railway.app` |
| `thepaint` | Web service | React frontend — `thepaint-production.up.railway.app` |
| `Redis` | Redis add-on | Shared by all services via `redis.railway.internal:6379` |
| `ingest` | Cron (07:00 UTC) | `railway.ingest.json` → `scripts/railway_ingest.py` |
| `prediction` | Cron (18:00 UTC) | `railway.predict.json` → `scripts/railway_predict.py` |

Database: **Supabase PostgreSQL** via Session Pooler (NOT direct connection — IPv4 incompatible on Railway).

Key production rules:
- **All changes must be pushed to the `railway` branch, not `main`**
- Always use `DOCKERFILE` builder for Python services — Railpack will miss the `chalk` package
- Cron services share the same Docker image as `web` — same Dockerfile, different start command
- Service-to-service calls use Railway private networking: `http://web.railway.internal:8000`
- Redis URL is auto-injected from the Redis service — reference it via `${{Redis.REDIS_URL}}`
- MLflow is NOT deployed in production — model files are committed to git and loaded from disk

See `.agents/skills/railway-deployment/SKILL.md` for full setup details.

## Skills Available

Read these before working on the relevant module:

- `.agents/skills/data-ingestion/SKILL.md` — nba_api patterns, backoff, caching, upserts
- `.agents/skills/feature-engineering/SKILL.md` — rolling windows, as_of_date gate, opponent features
- `.agents/skills/model-training/SKILL.md` — XGBoost setup, walk-forward CV, MLflow logging
- `.agents/skills/mlflow-tracking/SKILL.md` — experiment naming, artifact logging, model registry
- `.agents/skills/api-patterns/SKILL.md` — FastAPI route patterns, response schemas, caching
- `.agents/skills/railway-deployment/SKILL.md` — Railway cron jobs, Supabase connection, private networking
- `.agents/skills/ensemble-tuning/SKILL.md` — Phase 8: Optuna, LightGBM, stacking, CLV tracking

## Development Phases

The project follows 8 phases: (1) Data Infrastructure, (2) Feature Engineering Pipeline, (3) Baseline ML Models, (4) Prediction API, (5) Betting & Fantasy Modules, (6) Dashboard UI, (7) Automation & Monitoring, (8) Ensemble & Tuning.

## Session Rules

After completing any significant change, Claude Code must update `TODO.md` with:
- What was changed and why
- Which files were modified
- Current status of the phase or feature
- Any new issues discovered or deferred

After every session, Claude Code must update `CHANGELOG.md` in the project root with a dated entry using this format:

```
## YYYY-MM-DD
### Done
- bullet points
### Metrics
- bullet points
### Pending
- bullet points
### Next
- bullet points
```

Each entry should summarize:
- What was built or fixed
- Key metrics or results (MAE scores, test counts, latency numbers)
- What's pending or broken
- Next recommended action

## PR Review Flow (CodeRabbit MCP)

After every pull request is created, Claude Code must:

1. **Wait ~60 seconds** for CodeRabbit to complete its automated review
2. **Fetch the review** via `mcp__coderabbitai__get_coderabbit_reviews` using the repo owner, repo name, and PR number
3. **Triage comments** — fix all actionable issues (bugs, security, correctness). Skip nitpicks unless they're fast wins
4. **Commit and push fixes** so the PR diff updates on GitHub
5. **Re-fetch the review** to confirm addressed comments are resolved
6. **Hand off to user** with a summary of what was fixed and what (if anything) was intentionally skipped

This flow is mandatory for every PR, not optional.
