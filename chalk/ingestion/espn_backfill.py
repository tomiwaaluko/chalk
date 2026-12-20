"""Backfill games, team logs and player logs for a date range from ESPN's public API.

This is the catch-up path for when stats.nba.com and cdn.nba.com are unreachable (they block
many networks) and the daily cron has been off: ESPN's scoreboard lists every game for a US
Eastern calendar date and its summary endpoint carries the full box score.

Two things make ESPN data awkward, and most of this module exists to handle them:

* ESPN event IDs are not NBA game IDs. A game is therefore identified by its date and the
  two teams, never by ID alone: if the database already holds that matchup - under an NBA ID
  or an ESPN ID - rows are attached to the stored ID and no second game row is created.
* ESPN athlete IDs are not NBA person IDs. Players are matched by name
  (``EspnPlayerResolver``); anyone who cannot be matched is reported, not guessed.

Writes only fill gaps: existing player rows are left alone, existing team rows are only
rewritten when they hold 0 points (the signature of the old ESPN parser bug), and game rows
keep their date and teams. ``overwrite=True`` replaces existing log rows with ESPN's numbers.
Everything is an ``INSERT ... ON CONFLICT``, so a re-run converges on the same state.

A run that leaves a date incomplete (a failed fetch or write, a skipped game, an unresolved
player) records the earliest such date in a small state file next to the ESPN cache. The
next run without an explicit start resumes from there, so later successful dates never hide
an earlier hole. A later run only clears that record when its range covered the pending date.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from chalk.config import settings
from chalk.db.models import Game, Player, PlayerGameLog, Team, TeamGameLog
from chalk.exceptions import IngestError
from chalk.ingestion.nba_fetcher import (
    BATCH_SIZE,
    ESPN_SCOREBOARD_URL,
    ESPN_SUMMARY_URL,
    EspnPlayerResolver,
    _build_rows_from_espn_boxscore,
    _fetch_espn_url,
    _is_nba_game_id,
    _season_from_date,
    _team_id_from_any_abbr,
)
from chalk.ingestion.seed import seed_teams

log = structlog.get_logger()

US_EASTERN = ZoneInfo("America/New_York")

# ESPN season types worth storing. 1 = preseason and 4 = off-season are skipped.
SEASON_TYPE_REGULAR = 2
SEASON_TYPE_PLAYOFFS = 3
SEASON_TYPE_PLAY_IN = 5
INGESTIBLE_SEASON_TYPES = {SEASON_TYPE_REGULAR, SEASON_TYPE_PLAYOFFS, SEASON_TYPE_PLAY_IN}

# The NBA Cup championship game does not count in regular-season records: the NBA files it
# under its own game-ID series and leaves it out of the regular-season game logs this
# database is otherwise built from. ESPN lists it as a regular-season event, so it is
# recognised by its note and skipped to keep per-season stats comparable across seasons.
_CUP_CHAMPIONSHIP_NOTE = re.compile("cup championship", re.IGNORECASE)

FINAL_STATUS = "final"
# A resolved player whose last stored game is older than this is listed for a human look:
# it is either a genuine comeback or a name collision with a retired player.
STALE_PLAYER_DAYS = 500
MIN_PLAYERS_PER_TEAM = 5

# The upserts' conflict targets. Each needs a unique index on exactly these columns.
REQUIRED_UNIQUE_KEYS = (
    ("player_game_logs", ("game_id", "player_id")),
    ("team_game_logs", ("game_id", "team_id")),
)

_TEAM_LOG_UPDATE_COLUMNS = (
    "game_date", "season", "pts", "pace", "off_rtg", "def_rtg", "ts_pct",
    "ast", "to_committed", "oreb", "dreb", "fg3a_rate",
)
_PLAYER_LOG_UPDATE_COLUMNS = (
    "team_id", "game_date", "season", "min_played", "pts", "reb", "ast", "stl", "blk",
    "to_committed", "fg3m", "fg3a", "fgm", "fga", "ftm", "fta", "plus_minus", "starter",
)


# --------------------------------------------------------------------------- ESPN side


@dataclass(frozen=True)
class EspnGame:
    """One ESPN scoreboard event, reduced to what the backfill needs."""

    event_id: str
    game_date: date  # US Eastern calendar date - the convention NBA game dates use
    season: str
    season_type: int
    home_team_id: int
    away_team_id: int
    home_score: int | None
    away_score: int | None
    completed: bool
    note: str = ""

    @property
    def is_playoffs(self) -> bool:
        return self.season_type == SEASON_TYPE_PLAYOFFS

    @property
    def teams(self) -> frozenset[int]:
        return frozenset((self.home_team_id, self.away_team_id))


def _season_label(season_year: int) -> str:
    """ESPN names a season by its ending year: 2027 -> "2026-27"."""
    return f"{season_year - 1}-{season_year % 100:02d}"


def _eastern_date(timestamp: str | None, fallback: date) -> date:
    """US Eastern calendar date of an ESPN UTC timestamp such as ``2026-12-17T00:00Z``."""
    if not timestamp:
        return fallback
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        return fallback
    return parsed.astimezone(US_EASTERN).date()


def _score(competitor: dict) -> int | None:
    try:
        return int(competitor.get("score"))
    except (TypeError, ValueError):
        return None


def parse_scoreboard(payload: dict, query_date: date) -> tuple[list[EspnGame], Counter]:
    """Parse an ESPN scoreboard payload into games plus a count of skipped events by reason.

    ``query_date`` is the ``dates=`` value that produced the payload. It is only a fallback:
    the stored date is derived from each event's own timestamp, converted to US Eastern.
    """
    games: list[EspnGame] = []
    skipped: Counter = Counter()
    for event in payload.get("events", []):
        competition = (event.get("competitions") or [{}])[0]
        season = event.get("season") or {}
        try:
            season_type = int(season.get("type"))
        except (TypeError, ValueError):
            skipped["unknown_season_type"] += 1
            continue
        if season_type not in INGESTIBLE_SEASON_TYPES:
            skipped["preseason_or_offseason"] += 1
            continue

        competitors = competition.get("competitors") or []
        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if not home or not away:
            skipped["missing_competitor"] += 1
            continue
        home_team_id = _team_id_from_any_abbr((home.get("team") or {}).get("abbreviation", ""))
        away_team_id = _team_id_from_any_abbr((away.get("team") or {}).get("abbreviation", ""))
        if not home_team_id or not away_team_id or home_team_id == away_team_id:
            # All-Star and exhibition events use teams that are not NBA franchises.
            skipped["non_franchise_teams"] += 1
            continue

        game_date = _eastern_date(event.get("date"), query_date)
        try:
            season_label = _season_label(int(season.get("year")))
        except (TypeError, ValueError):
            season_label = _season_from_date(game_date)

        status_type = (competition.get("status") or {}).get("type") or {}
        notes = [n.get("headline", "") for n in competition.get("notes") or [] if n.get("headline")]
        if season_type == SEASON_TYPE_REGULAR and any(_CUP_CHAMPIONSHIP_NOTE.search(n) for n in notes):
            skipped["nba_cup_championship"] += 1
            continue
        games.append(EspnGame(
            event_id=str(event["id"]),
            game_date=game_date,
            season=season_label,
            season_type=season_type,
            home_team_id=home_team_id,
            away_team_id=away_team_id,
            home_score=_score(home),
            away_score=_score(away),
            completed=bool(status_type.get("completed")),
            note="; ".join(notes),
        ))
    return games, skipped


def _cache_file(kind: str, key: str) -> Path:
    safe_key = re.sub(r"[^0-9A-Za-z_-]", "", key)
    return Path(settings.NBA_API_CACHE_DIR) / kind / f"{safe_key}.json"


def _read_cache(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_cache(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    except OSError as exc:  # a read-only cache dir must not stop the run
        log.warning("espn_cache_write_failed", path=str(path), error=str(exc))


def _trim_scoreboard(payload: dict) -> dict:
    """Keep only the scoreboard fields ``parse_scoreboard`` reads (payloads are ~100 KB)."""
    events = []
    for event in payload.get("events", []):
        competition = (event.get("competitions") or [{}])[0]
        events.append({
            "id": event.get("id"),
            "date": event.get("date"),
            "name": event.get("name"),
            "season": event.get("season"),
            "competitions": [{
                "competitors": [
                    {
                        "homeAway": c.get("homeAway"),
                        "score": c.get("score"),
                        "team": {"abbreviation": (c.get("team") or {}).get("abbreviation")},
                    }
                    for c in competition.get("competitors") or []
                ],
                "status": {"type": (competition.get("status") or {}).get("type")},
                "notes": competition.get("notes"),
                "neutralSite": competition.get("neutralSite"),
            }],
        })
    return {"events": events}


def _trim_summary(payload: dict) -> dict:
    """Keep the box score and the header scores; drop plays, odds, news (~1 MB a game)."""
    header = payload.get("header") or {}
    return {
        "boxscore": {
            "teams": (payload.get("boxscore") or {}).get("teams", []),
            "players": (payload.get("boxscore") or {}).get("players", []),
        },
        "header": {
            "id": header.get("id"),
            "season": header.get("season"),
            "competitions": [
                {
                    "competitors": [
                        {
                            "homeAway": c.get("homeAway"),
                            "score": c.get("score"),
                            "team": {"abbreviation": (c.get("team") or {}).get("abbreviation")},
                        }
                        for c in competition.get("competitors") or []
                    ],
                    "status": {"type": (competition.get("status") or {}).get("type")},
                }
                for competition in header.get("competitions") or []
            ],
        },
    }


def _summary_is_final(payload: dict) -> bool:
    competitions = (payload.get("header") or {}).get("competitions") or [{}]
    return bool(((competitions[0].get("status") or {}).get("type") or {}).get("completed"))


async def fetch_scoreboard(game_date: date, today: date) -> dict:
    """Fetch (or read from the disk cache) the ESPN scoreboard for one US Eastern date."""
    cache = _cache_file("espn_scoreboard", f"{game_date:%Y%m%d}")
    cached = _read_cache(cache)
    if cached is not None:
        return cached
    payload = _trim_scoreboard(
        await _fetch_espn_url(f"{ESPN_SCOREBOARD_URL}?dates={game_date:%Y%m%d}&limit=100")
    )
    # A slate can still change for a day or two (late finishes, stat corrections).
    if game_date < today - timedelta(days=2):
        _write_cache(cache, payload)
    return payload


async def fetch_summary(event_id: str) -> dict:
    """Fetch (or read from the disk cache) the trimmed ESPN summary for one event."""
    cache = _cache_file("espn_summary", event_id)
    cached = _read_cache(cache)
    if cached is not None:
        return cached
    payload = _trim_summary(await _fetch_espn_url(f"{ESPN_SUMMARY_URL}?event={event_id}"))
    if _summary_is_final(payload):
        _write_cache(cache, payload)
    return payload


# --------------------------------------------------------------------------- resume state


def _state_file() -> Path:
    return Path(settings.NBA_API_CACHE_DIR) / "espn_backfill_state.json"


def target_key(engine: AsyncEngine) -> str:
    """Stable, non-reversible key for the database a run targets (no credentials stored)."""
    url = engine.url
    raw = f"{url.host}|{url.port}|{url.database}|{url.username}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def read_resume_date(key: str) -> date | None:
    """Earliest date an earlier run against this database left incomplete, if any."""
    try:
        return date.fromisoformat((_read_cache(_state_file()) or {})[key])
    except (KeyError, TypeError, ValueError):
        return None


def write_resume_date(key: str, value: date | None) -> bool:
    """Record (or, with None, clear) the resume date. False when the file cannot be written."""
    path = _state_file()
    state = _read_cache(path) or {}
    if value is None:
        if key not in state:
            return True
        del state[key]
    else:
        state[key] = value.isoformat()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("espn_backfill_state_write_failed", path=str(path), error=str(exc))
        return False
    return True


def next_resume_date(
    prior: date | None, start: date, end: date, earliest_incomplete: date | None,
) -> date | None:
    """Resume date to record after a run over ``[start, end]``.

    A pending hole is cleared only when this run's range covered that date.
    Dates before ``start`` or after ``end`` stay recorded.
    """
    candidates = [d for d in (earliest_incomplete,) if d is not None]
    if prior is not None and (prior < start or prior > end):
        candidates.append(prior)
    return min(candidates) if candidates else None


# --------------------------------------------------------------------------- database side


@dataclass
class ExistingGame:
    game_id: str
    date: date
    season: str
    home_team_id: int
    away_team_id: int
    is_playoffs: bool
    status: str | None
    team_points: dict[int, int] = field(default_factory=dict)  # team_id -> stored pts
    player_ids: set[int] = field(default_factory=set)

    @property
    def teams(self) -> frozenset[int]:
        return frozenset((self.home_team_id, self.away_team_id))


@dataclass
class DbState:
    games: list[ExistingGame]
    team_ids: set[int]
    resolver: EspnPlayerResolver
    unique_keys: set[tuple[str, frozenset[str]]]  # (table, columns) of every unique index


async def open_read_only(engine: AsyncEngine) -> AsyncConnection:
    """Open a connection whose transactions are READ ONLY, and prove it before returning."""
    conn = await engine.connect()
    try:
        conn = await conn.execution_options(postgresql_readonly=True)
        mode = (await conn.execute(text("SHOW transaction_read_only"))).scalar()
        if mode != "on":
            raise IngestError("Refusing to continue: the read-only connection is not read-only")
    except BaseException:
        await conn.close()
        raise
    return conn


async def latest_player_log_date(conn: AsyncConnection) -> date | None:
    return (await conn.execute(select(func.max(PlayerGameLog.game_date)))).scalar()


async def load_db_state(conn: AsyncConnection, start: date, end: date) -> DbState:
    """Read everything the plan needs: games around the range, their logs, and the players."""
    window = (start - timedelta(days=1), end + timedelta(days=1))
    games: dict[str, ExistingGame] = {}
    result = await conn.execute(
        select(
            Game.game_id, Game.date, Game.season, Game.home_team_id, Game.away_team_id,
            Game.is_playoffs, Game.status,
        ).where(Game.date.between(*window))
    )
    for row in result.all():
        games[row.game_id] = ExistingGame(
            game_id=row.game_id, date=row.date, season=row.season,
            home_team_id=row.home_team_id, away_team_id=row.away_team_id,
            is_playoffs=bool(row.is_playoffs), status=row.status,
        )

    result = await conn.execute(
        select(TeamGameLog.game_id, TeamGameLog.team_id, TeamGameLog.pts)
        .join(Game, Game.game_id == TeamGameLog.game_id)
        .where(Game.date.between(*window))
    )
    for game_id, team_id, pts in result.all():
        games[game_id].team_points[team_id] = pts

    result = await conn.execute(
        select(PlayerGameLog.game_id, PlayerGameLog.player_id)
        .join(Game, Game.game_id == PlayerGameLog.game_id)
        .where(Game.date.between(*window))
    )
    for game_id, player_id in result.all():
        games[game_id].player_ids.add(player_id)

    team_ids = {row[0] for row in (await conn.execute(select(Team.team_id))).all()}
    players = (await conn.execute(select(Player.player_id, Player.team_id, Player.name))).all()
    last_games = dict(
        (await conn.execute(
            select(PlayerGameLog.player_id, func.max(PlayerGameLog.game_date))
            .group_by(PlayerGameLog.player_id)
        )).all()
    )
    # ON CONFLICT (cols) needs a non-partial unique index on exactly those columns. Look at
    # the columns, not the constraint names: names differ between databases.
    unique_keys = {
        (table, frozenset(columns))
        for table, columns in (await conn.execute(text(
            "SELECT c.relname, array_agg(a.attname::text) "
            "FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indrelid "
            "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
            "WHERE i.indisunique AND i.indpred IS NULL "
            "AND i.indrelid IN ('player_game_logs'::regclass, 'team_game_logs'::regclass) "
            "GROUP BY i.indexrelid, c.relname"
        ))).all()
    }
    return DbState(
        games=list(games.values()),
        team_ids=team_ids,
        resolver=EspnPlayerResolver([tuple(p) for p in players], last_games),
        unique_keys=unique_keys,
    )


_SEASON_TABLES = {
    "games_by_season": (
        ("season", "games", "playoff", "nba_ids", "other_ids", "first", "last"),
        """
        SELECT season, count(*),
               count(*) FILTER (WHERE is_playoffs),
               count(*) FILTER (WHERE game_id ~ '^00[0-9]{8}$'),
               count(*) FILTER (WHERE game_id !~ '^00[0-9]{8}$'),
               min(date), max(date)
        FROM games GROUP BY season ORDER BY season
        """,
    ),
    "player_logs_by_season": (
        ("season", "rows", "games", "players", "first", "last"),
        """
        SELECT season, count(*), count(DISTINCT game_id), count(DISTINCT player_id),
               min(game_date), max(game_date)
        FROM player_game_logs GROUP BY season ORDER BY season
        """,
    ),
    "team_logs_by_season": (
        ("season", "rows", "games", "zero_pts", "first", "last"),
        """
        SELECT season, count(*), count(DISTINCT game_id), count(*) FILTER (WHERE pts = 0),
               min(game_date), max(game_date)
        FROM team_game_logs GROUP BY season ORDER BY season
        """,
    ),
}

# Each query returns one number; 0 is healthy for all of them. Checks that say "scoped" look
# only at the seasons the run touches, so they stay cheap on the full production tables.
_INTEGRITY_CHECKS = {
    "duplicate game rows for one date + team pair (scoped)": """
        SELECT count(*) FROM (
            SELECT 1 FROM games WHERE season = ANY(:seasons)
            GROUP BY date, least(home_team_id, away_team_id), greatest(home_team_id, away_team_id)
            HAVING count(*) > 1) x
    """,
    "team with two games on one date (scoped)": """
        SELECT count(*) FROM (
            SELECT d, t FROM (
                SELECT date d, home_team_id t FROM games WHERE season = ANY(:seasons)
                UNION ALL
                SELECT date, away_team_id FROM games WHERE season = ANY(:seasons)) y
            GROUP BY d, t HAVING count(*) > 1) x
    """,
    "player with two logs on one date (scoped)": """
        SELECT count(*) FROM (
            SELECT 1 FROM player_game_logs WHERE season = ANY(:seasons)
            GROUP BY player_id, game_date HAVING count(*) > 1) x
    """,
    "team with two logs on one date (scoped)": """
        SELECT count(*) FROM (
            SELECT 1 FROM team_game_logs WHERE season = ANY(:seasons)
            GROUP BY team_id, game_date HAVING count(*) > 1) x
    """,
    "games whose team-log count is not 2 (scoped, games with any team log)": """
        SELECT count(*) FROM (
            SELECT 1 FROM team_game_logs WHERE season = ANY(:seasons)
            GROUP BY game_id HAVING count(*) <> 2) x
    """,
    "zero-point team logs (scoped)": """
        SELECT count(*) FROM team_game_logs WHERE season = ANY(:seasons) AND pts = 0
    """,
    "player logs on a team that did not play that game (scoped)": """
        SELECT count(*) FROM player_game_logs l JOIN games g ON g.game_id = l.game_id
        WHERE l.season = ANY(:seasons) AND l.team_id NOT IN (g.home_team_id, g.away_team_id)
    """,
    "played games without player logs (scoped)": """
        SELECT count(*) FROM games g
        WHERE g.season = ANY(:seasons) AND g.date < :today
          AND NOT EXISTS (SELECT 1 FROM player_game_logs l WHERE l.game_id = g.game_id)
    """,
    "played games without team logs (scoped)": """
        SELECT count(*) FROM games g
        WHERE g.season = ANY(:seasons) AND g.date < :today
          AND NOT EXISTS (SELECT 1 FROM team_game_logs l WHERE l.game_id = g.game_id)
    """,
    "games with home = away (scoped)": """
        SELECT count(*) FROM games WHERE season = ANY(:seasons) AND home_team_id = away_team_id
    """,
    "team_id = 0: players": "SELECT count(*) FROM players WHERE team_id = 0",
    "team_id = 0: player logs": "SELECT count(*) FROM player_game_logs WHERE team_id = 0",
    "team_id = 0: team logs": "SELECT count(*) FROM team_game_logs WHERE team_id = 0",
    "team_id = 0: games": "SELECT count(*) FROM games WHERE home_team_id = 0 OR away_team_id = 0",
    "players whose name is a bare number": "SELECT count(*) FROM players WHERE name ~ '^[0-9]+$'",
}


async def take_snapshot(conn: AsyncConnection, seasons: list[str], today: date) -> dict:
    """Read-only summary of the tables this backfill touches, for before/after comparison."""
    snapshot: dict = {"tables": {}, "integrity": {}}
    for name, (headers, sql) in _SEASON_TABLES.items():
        rows = (await conn.execute(text(sql))).all()
        snapshot["tables"][name] = {"headers": list(headers), "rows": [list(r) for r in rows]}
    for name, sql in _INTEGRITY_CHECKS.items():
        params = {}
        if ":seasons" in sql:
            params["seasons"] = seasons
        if ":today" in sql:
            params["today"] = today
        snapshot["integrity"][name] = (await conn.execute(text(sql), params)).scalar()
    snapshot["latest"] = {
        "games (played, date < today)": (await conn.execute(
            select(func.max(Game.date)).where(Game.date < today)
        )).scalar(),
        "player_game_logs": (await conn.execute(select(func.max(PlayerGameLog.game_date)))).scalar(),
        "team_game_logs": (await conn.execute(select(func.max(TeamGameLog.game_date)))).scalar(),
    }
    snapshot["totals"] = {
        "games": (await conn.execute(select(func.count()).select_from(Game))).scalar(),
        "players": (await conn.execute(select(func.count()).select_from(Player))).scalar(),
        "player_game_logs": (await conn.execute(select(func.count()).select_from(PlayerGameLog))).scalar(),
        "team_game_logs": (await conn.execute(select(func.count()).select_from(TeamGameLog))).scalar(),
    }
    return snapshot


# --------------------------------------------------------------------------- planning


@dataclass
class GamePlan:
    espn: EspnGame
    game_id: str  # the ID rows are stored under: the existing row's, else the ESPN event ID
    game_date: date
    existing: ExistingGame | None = None
    matched_by: str = "new"  # new | game_id | date_and_teams
    skip_reason: str | None = None  # set -> nothing is written for this game
    notes: list[str] = field(default_factory=list)
    meta_changes: dict[str, tuple] = field(default_factory=dict)
    team_rows: list[dict] = field(default_factory=list)
    player_rows: list[dict] = field(default_factory=list)
    unresolved: list[dict] = field(default_factory=list)
    boxscore_loaded: bool = False

    @property
    def is_new_game(self) -> bool:
        return self.existing is None

    def new_team_rows(self) -> list[dict]:
        stored = self.existing.team_points if self.existing else {}
        return [r for r in self.team_rows if r["team_id"] not in stored]

    def repair_team_rows(self) -> list[dict]:
        """Stored team rows with 0 points that ESPN can correct."""
        stored = self.existing.team_points if self.existing else {}
        return [r for r in self.team_rows if stored.get(r["team_id"]) == 0 and r["pts"] > 0]

    def kept_team_rows(self) -> list[dict]:
        stored = self.existing.team_points if self.existing else {}
        return [r for r in self.team_rows if stored.get(r["team_id"], 0) > 0]

    def new_player_rows(self) -> list[dict]:
        stored = self.existing.player_ids if self.existing else set()
        return [r for r in self.player_rows if r["player_id"] not in stored]

    def kept_player_rows(self) -> list[dict]:
        stored = self.existing.player_ids if self.existing else set()
        return [r for r in self.player_rows if r["player_id"] in stored]


def _prefer_existing(candidates: list[ExistingGame]) -> ExistingGame:
    """Among stored rows for one matchup, prefer the NBA-ID row, then the one with more logs."""
    return max(
        candidates,
        key=lambda g: (_is_nba_game_id(g.game_id), len(g.player_ids), len(g.team_points), g.game_id),
    )


def plan_games(
    espn_games: list[EspnGame],
    existing_games: list[ExistingGame],
    start: date,
    end: date,
) -> list[GamePlan]:
    """Decide, for every completed ESPN game in [start, end], which stored game it is.

    ``espn_games`` should also cover the day before ``start`` and the day after ``end``: a
    stored game one day off only counts as a date conflict when ESPN has no game of its own
    for that stored date and team pair (otherwise it is simply a back-to-back).
    """
    by_id = {g.game_id: g for g in existing_games}
    by_matchup: dict[tuple[date, frozenset[int]], list[ExistingGame]] = defaultdict(list)
    for game in existing_games:
        by_matchup[(game.date, game.teams)].append(game)
    espn_matchups = {(g.game_date, g.teams) for g in espn_games}

    plans: list[GamePlan] = []
    claimed: dict[str, str] = {}  # stored game_id -> ESPN event that claimed it
    in_range = sorted(
        (g for g in espn_games if g.completed and start <= g.game_date <= end),
        key=lambda g: (g.game_date, g.event_id),
    )
    for game in in_range:
        plan = GamePlan(espn=game, game_id=game.event_id, game_date=game.game_date)
        plans.append(plan)

        existing = by_id.get(game.event_id)
        if existing is not None and existing.teams != game.teams:
            plan.skip_reason = "stored row with this ID is a different matchup"
            continue
        if existing is not None:
            plan.matched_by = "game_id"
        else:
            candidates = by_matchup.get((game.game_date, game.teams), [])
            if candidates:
                existing = _prefer_existing(candidates)
                plan.matched_by = "date_and_teams"
                if len(candidates) > 1:
                    others = sorted(c.game_id for c in candidates if c is not existing)
                    plan.notes.append(f"matchup already stored more than once (also {', '.join(others)})")
            else:
                shifted = [
                    c
                    for offset in (-1, 1)
                    for c in by_matchup.get((game.game_date + timedelta(days=offset), game.teams), [])
                    if (c.date, c.teams) not in espn_matchups
                ]
                if shifted:
                    stored = ", ".join(f"{c.game_id} on {c.date}" for c in shifted)
                    plan.skip_reason = f"same teams already stored one day off ({stored})"
                    continue

        if existing is None:
            continue
        if existing.game_id in claimed:
            plan.skip_reason = f"stored game {existing.game_id} already matched ESPN event {claimed[existing.game_id]}"
            continue
        claimed[existing.game_id] = game.event_id
        plan.existing = existing
        plan.game_id = existing.game_id
        plan.game_date = existing.date
        if existing.date != game.game_date:
            plan.notes.append(f"stored date {existing.date} differs from ESPN date {game.game_date}")
        if (existing.home_team_id, existing.away_team_id) != (game.home_team_id, game.away_team_id):
            plan.notes.append("stored home/away is the reverse of ESPN's (left as stored)")
        if (existing.status or "").lower() != FINAL_STATUS:
            plan.meta_changes["status"] = (existing.status, FINAL_STATUS)
        if existing.season != game.season:
            plan.meta_changes["season"] = (existing.season, game.season)
        if existing.is_playoffs != game.is_playoffs:
            plan.meta_changes["is_playoffs"] = (existing.is_playoffs, game.is_playoffs)
    return plans


def attach_boxscore(plan: GamePlan, payload: dict, resolver: EspnPlayerResolver) -> None:
    """Build the rows for one game and refuse the game when the box score is not trustworthy."""
    game = plan.espn
    team_rows, player_rows = _build_rows_from_espn_boxscore(
        payload, plan.game_id, plan.game_date, game.season, resolver, plan.unresolved,
    )
    plan.boxscore_loaded = True

    if {r["team_id"] for r in team_rows} != set(game.teams) or len(team_rows) != 2:
        plan.skip_reason = "box score does not contain exactly the two scoreboard teams"
        return
    expected = {game.home_team_id: game.home_score, game.away_team_id: game.away_score}
    for row in team_rows:
        if row["pts"] <= 0:
            plan.skip_reason = "box score has no team points"
            return
        if expected[row["team_id"]] is not None and row["pts"] != expected[row["team_id"]]:
            plan.skip_reason = (
                f"team points {row['pts']} disagree with scoreboard score {expected[row['team_id']]}"
            )
            return

    player_ids = [r["player_id"] for r in player_rows]
    repeated = sorted(pid for pid, n in Counter(player_ids).items() if n > 1)
    if repeated:
        plan.skip_reason = f"two box-score names resolved to the same player ID ({repeated})"
        return

    for row in team_rows:
        team_id = row["team_id"]
        listed = sum(1 for r in player_rows if r["team_id"] == team_id)
        missing = [u for u in plan.unresolved if u["team_id"] == team_id]
        if listed + len(missing) < MIN_PLAYERS_PER_TEAM:
            plan.skip_reason = f"box score lists only {listed + len(missing)} players for team {team_id}"
            return
        player_points = sum(r["pts"] for r in player_rows if r["team_id"] == team_id)
        player_points += sum(u["pts"] for u in missing)
        if player_points != row["pts"]:
            plan.notes.append(
                f"player points ({player_points}) do not add up to team points ({row['pts']}) for team {team_id}"
            )

    plan.team_rows = team_rows
    plan.player_rows = player_rows


def drop_double_booked(plans: list[GamePlan], existing_games: list[ExistingGame]) -> list[dict]:
    """Remove player rows that would put one player in two games on the same date.

    Nobody plays twice in a day, so a second row is a source quirk (or a wrong name match).
    The row with the most minutes is kept; a row is also dropped when the player already has
    a stored log in a different game that day. Returns what was dropped, for the report.
    """
    stored: dict[tuple[int, date], str] = {}
    for game in existing_games:
        for player_id in game.player_ids:
            stored[(player_id, game.date)] = game.game_id

    by_player_day: dict[tuple[int, date], list[tuple[GamePlan, dict]]] = defaultdict(list)
    for plan in plans:
        if plan.skip_reason is None:
            for row in plan.player_rows:
                by_player_day[(row["player_id"], plan.game_date)].append((plan, row))

    dropped: list[dict] = []
    for (player_id, game_date), entries in by_player_day.items():
        stored_game = stored.get((player_id, game_date))
        if stored_game is not None:
            keep = [(plan, row) for plan, row in entries if plan.game_id == stored_game]
        elif len(entries) == 1:
            continue
        else:
            most = max(row["min_played"] for _, row in entries)
            keep = [(plan, row) for plan, row in entries if row["min_played"] == most]
            if len(keep) > 1:  # a tie cannot be settled: write neither
                keep = []
        for plan, row in entries:
            if any(row is kept for _, kept in keep):
                continue
            plan.player_rows.remove(row)
            dropped.append({
                "player_id": player_id, "game_date": game_date, "game_id": plan.game_id,
                "team_id": row["team_id"], "minutes": row["min_played"], "pts": row["pts"],
            })
    return dropped


# --------------------------------------------------------------------------- writing


def _game_upsert(plan: GamePlan):
    """Insert the game, or - when it exists - refresh only status, season and playoff flag.

    The stored date and teams are never rewritten: they are what identified the game.
    """
    game, existing = plan.espn, plan.existing
    stmt = pg_insert(Game).values(
        game_id=plan.game_id,
        date=plan.game_date,
        season=game.season,
        home_team_id=existing.home_team_id if existing else game.home_team_id,
        away_team_id=existing.away_team_id if existing else game.away_team_id,
        is_playoffs=game.is_playoffs,
        status=FINAL_STATUS,
    )
    return stmt.on_conflict_do_update(
        index_elements=["game_id"],
        set_={
            "season": stmt.excluded.season,
            "is_playoffs": stmt.excluded.is_playoffs,
            "status": stmt.excluded.status,
        },
    )


async def _write_team_logs(conn: AsyncConnection, rows: list[dict], overwrite: bool) -> int:
    written = 0
    for i in range(0, len(rows), BATCH_SIZE):
        stmt = pg_insert(TeamGameLog).values(rows[i : i + BATCH_SIZE])
        stmt = stmt.on_conflict_do_update(
            index_elements=["game_id", "team_id"],
            set_={column: stmt.excluded[column] for column in _TEAM_LOG_UPDATE_COLUMNS},
            # Default: only repair rows the old ESPN parser left at 0 points.
            where=None if overwrite else (TeamGameLog.pts == 0),
        )
        written += (await conn.execute(stmt)).rowcount
    return written


async def _write_player_logs(conn: AsyncConnection, rows: list[dict], overwrite: bool) -> int:
    written = 0
    for i in range(0, len(rows), BATCH_SIZE):
        stmt = pg_insert(PlayerGameLog).values(rows[i : i + BATCH_SIZE])
        if overwrite:
            updates = {column: stmt.excluded[column] for column in _PLAYER_LOG_UPDATE_COLUMNS}
            updates["updated_at"] = func.now()
            stmt = stmt.on_conflict_do_update(index_elements=["game_id", "player_id"], set_=updates)
        else:
            stmt = stmt.on_conflict_do_nothing(index_elements=["game_id", "player_id"])
        written += (await conn.execute(stmt)).rowcount
    return written


@dataclass
class ApplyResult:
    games_inserted: int = 0
    games_refreshed: int = 0
    players_inserted: int = 0
    team_rows_written: int = 0
    player_rows_written: int = 0
    player_teams_updated: int = 0
    failed_dates: dict[str, str] = field(default_factory=dict)


async def apply_plans(
    engine: AsyncEngine,
    plans: list[GamePlan],
    resolver: EspnPlayerResolver,
    overwrite: bool = False,
) -> ApplyResult:
    """Write the planned rows, one transaction per game date so progress survives a failure."""
    result = ApplyResult()
    by_date: dict[date, list[GamePlan]] = defaultdict(list)
    for plan in plans:
        if plan.skip_reason is None and plan.boxscore_loaded:
            by_date[plan.game_date].append(plan)

    inserted_players: set[int] = set()
    touched_players: set[int] = set()
    for game_date in sorted(by_date):
        day = by_date[game_date]
        new_players: dict[int, dict] = {}
        for plan in day:
            for row in plan.player_rows:
                player_id = row["player_id"]
                if resolver.known_in_db(player_id) or player_id in inserted_players:
                    continue
                new_players.setdefault(player_id, {
                    "player_id": player_id,
                    "name": resolver.display_name(player_id),
                    "team_id": row["team_id"],
                    "position": "N/A",
                    "is_active": True,
                })
        team_rows = [r for plan in day for r in plan.team_rows]
        player_rows = [r for plan in day for r in plan.player_rows]
        try:
            async with engine.begin() as conn:
                if new_players:
                    stmt = pg_insert(Player).values(list(new_players.values()))
                    stmt = stmt.on_conflict_do_nothing(index_elements=["player_id"])
                    day_players = (await conn.execute(stmt)).rowcount
                else:
                    day_players = 0
                for plan in day:
                    if plan.is_new_game or plan.meta_changes:
                        await conn.execute(_game_upsert(plan))
                day_team_rows = await _write_team_logs(conn, team_rows, overwrite)
                day_player_rows = await _write_player_logs(conn, player_rows, overwrite)
        except Exception as exc:  # one bad date must not abandon the rest of the range
            result.failed_dates[str(game_date)] = redact(str(exc))[:300]
            log.error("backfill_date_failed", date=str(game_date), error=redact(str(exc))[:300])
            continue
        inserted_players.update(new_players)
        touched_players.update(r["player_id"] for r in player_rows)
        result.players_inserted += day_players
        result.games_inserted += sum(1 for plan in day if plan.is_new_game)
        result.games_refreshed += sum(1 for plan in day if not plan.is_new_game and plan.meta_changes)
        result.team_rows_written += day_team_rows
        result.player_rows_written += day_player_rows

    if touched_players:
        try:
            result.player_teams_updated = await sync_player_teams(engine, sorted(touched_players))
        except Exception as exc:
            result.failed_dates["player team sync"] = redact(str(exc))[:300]
            log.error("backfill_team_sync_failed", error=redact(str(exc))[:300])
    return result


async def sync_player_teams(engine: AsyncEngine, player_ids: list[int]) -> int:
    """Point ``players.team_id`` at the team of each player's most recent stored game.

    Derived from the logs, not from the order games were written in, so re-running any
    sub-range gives the same answer.
    """
    updated = 0
    async with engine.begin() as conn:
        for i in range(0, len(player_ids), BATCH_SIZE):
            batch = player_ids[i : i + BATCH_SIZE]
            latest = (await conn.execute(
                select(PlayerGameLog.player_id, PlayerGameLog.team_id)
                .where(PlayerGameLog.player_id.in_(batch))
                .distinct(PlayerGameLog.player_id)
                .order_by(
                    PlayerGameLog.player_id,
                    PlayerGameLog.game_date.desc(),
                    PlayerGameLog.log_id.desc(),
                )
            )).all()
            latest_team = dict(latest)
            current = (await conn.execute(
                select(Player.player_id, Player.name, Player.team_id, Player.position)
                .where(Player.player_id.in_(batch))
            )).all()
            changed = [
                {
                    "player_id": player_id,
                    "name": name,
                    "team_id": latest_team[player_id],
                    "position": position,
                }
                for player_id, name, team_id, position in current
                if player_id in latest_team and latest_team[player_id] not in (0, team_id)
            ]
            if not changed:
                continue
            stmt = pg_insert(Player).values(changed)
            stmt = stmt.on_conflict_do_update(
                index_elements=["player_id"], set_={"team_id": stmt.excluded.team_id},
            )
            updated += (await conn.execute(stmt)).rowcount
    return updated


# --------------------------------------------------------------------------- orchestration


@dataclass
class BackfillOptions:
    start: date | None = None  # None -> a few days before the latest stored player log
    end: date | None = None  # None -> yesterday, US Eastern
    apply: bool = False
    overwrite: bool = False
    fetch_boxscores: bool = True
    seed_teams: bool = False
    concurrency: int = 4
    overlap_days: int = 3


@dataclass
class BackfillReport:
    mode: str
    start: date
    end: date
    seasons: list[str]
    before: dict
    after: dict | None = None
    plans: list[GamePlan] = field(default_factory=list)
    skipped_events: Counter = field(default_factory=Counter)
    failed_dates: dict[str, str] = field(default_factory=dict)
    failed_boxscores: dict[str, str] = field(default_factory=dict)
    applied: ApplyResult | None = None
    missing_team_ids: list[int] = field(default_factory=list)
    missing_constraints: list[str] = field(default_factory=list)
    new_players: list[tuple[int, str]] = field(default_factory=list)
    stale_players: list[tuple[int, str, date]] = field(default_factory=list)
    team_moves: int = 0
    double_booked: list[dict] = field(default_factory=list)
    resumed_from: date | None = None  # default start pulled back to an earlier incomplete date
    pending_resume: date | None = None  # incomplete date recorded by an earlier run
    resume_from: date | None = None  # what the next run without a start will resume from
    resume_saved: bool = True
    aborted: str | None = None
    boxscores_fetched: bool = True

    @property
    def skipped_plans(self) -> list[GamePlan]:
        return [p for p in self.plans if p.skip_reason]

    @property
    def unresolved(self) -> list[dict]:
        return [u for p in self.plans for u in p.unresolved]

    @property
    def has_issues(self) -> bool:
        apply_failures = bool(self.applied and self.applied.failed_dates)
        return bool(
            self.aborted or self.failed_dates or self.failed_boxscores or self.skipped_plans
            or self.unresolved or apply_failures or self.missing_team_ids or self.missing_constraints
            or self.double_booked
        )


def incomplete_dates(report: BackfillReport) -> list[date]:
    """Game dates in the run's range that did not end up fully written."""
    dates: set[date] = set()
    for day in report.failed_dates:
        try:
            failed = date.fromisoformat(day)
        except ValueError:
            continue
        if report.start <= failed <= report.end:  # context days are not ingested
            dates.add(failed)
    by_event = {plan.espn.event_id: plan for plan in report.plans}
    for event_id in report.failed_boxscores:
        if event_id in by_event:
            dates.add(min(by_event[event_id].game_date, by_event[event_id].espn.game_date))
    for plan in report.skipped_plans:
        dates.add(min(plan.game_date, plan.espn.game_date))
    for entry in report.unresolved:
        dates.add(entry["game_date"])
    if report.applied:
        for key in report.applied.failed_dates:
            try:
                dates.add(date.fromisoformat(key))
            except ValueError:  # the closing player-team sync: redo the whole range
                dates.add(report.start)
    return sorted(dates)


def redact(message: str) -> str:
    """Strip anything URL-shaped (connection strings) from an error message."""
    return re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", "<redacted-url>", message)


def seasons_in_range(start: date, end: date) -> list[str]:
    seasons = {_season_from_date(end)}
    day = start
    while day <= end:
        seasons.add(_season_from_date(day))
        day += timedelta(days=28)
    return sorted(seasons)


def _progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def merge_scoreboard_games(games: dict[str, EspnGame], parsed: list[EspnGame]) -> None:
    """Add one day's games to the crawl result, keyed by event ID.

    A postponed game can show up twice - unfinished under its original date and final under
    the date it was played. The finished copy wins whichever day is read first.
    """
    for game in parsed:
        known = games.get(game.event_id)
        if known is None or (game.completed and not known.completed):
            games[game.event_id] = game


async def _crawl_scoreboards(
    start: date, end: date, today: date, concurrency: int, report: BackfillReport,
) -> list[EspnGame]:
    semaphore = asyncio.Semaphore(concurrency)
    days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
    games: dict[str, EspnGame] = {}

    async def one(day: date) -> None:
        async with semaphore:
            try:
                payload = await fetch_scoreboard(day, today)
            except Exception as exc:
                report.failed_dates[str(day)] = redact(str(exc))[:200]
                return
        parsed, skipped = parse_scoreboard(payload, day)
        report.skipped_events.update(skipped)
        merge_scoreboard_games(games, parsed)

    await asyncio.gather(*(one(day) for day in days))
    return list(games.values())


async def _load_boxscores(
    plans: list[GamePlan], resolver: EspnPlayerResolver, concurrency: int, report: BackfillReport,
) -> None:
    semaphore = asyncio.Semaphore(concurrency)
    todo = [p for p in plans if p.skip_reason is None]
    done = 0

    async def one(plan: GamePlan) -> None:
        nonlocal done
        async with semaphore:
            try:
                payload = await fetch_summary(plan.espn.event_id)
            except Exception as exc:
                report.failed_boxscores[plan.espn.event_id] = redact(str(exc))[:200]
                payload = None
        if payload is not None:
            try:
                attach_boxscore(plan, payload, resolver)
            except Exception as exc:  # an unexpected payload shape must not end the run
                plan.skip_reason = f"box score could not be parsed ({type(exc).__name__}: {exc})"[:200]
        done += 1
        if done % 50 == 0 or done == len(todo):
            _progress(f"  box scores: {done}/{len(todo)}")

    await asyncio.gather(*(one(plan) for plan in todo))


def _summarise_players(report: BackfillReport, resolver: EspnPlayerResolver) -> None:
    """Fill the report's player sections: new players, comebacks to eyeball, team moves."""
    first_seen: dict[int, GamePlan] = {}
    latest_team: dict[int, tuple[date, int]] = {}
    for plan in sorted(report.plans, key=lambda p: p.game_date):
        if plan.skip_reason:
            continue
        for row in plan.player_rows:
            player_id = row["player_id"]
            first_seen.setdefault(player_id, plan)
            latest_team[player_id] = (plan.game_date, row["team_id"])

    for player_id, plan in first_seen.items():
        if not resolver.known_in_db(player_id):
            report.new_players.append((player_id, resolver.display_name(player_id)))
            continue
        last_game = resolver.last_game_date(player_id)
        if last_game and (plan.game_date - last_game).days > STALE_PLAYER_DAYS:
            report.stale_players.append((player_id, resolver.display_name(player_id), last_game))
    for player_id, (game_date, team_id) in latest_team.items():
        last_game = resolver.last_game_date(player_id)
        if not resolver.known_in_db(player_id) or (last_game and last_game > game_date):
            continue
        if resolver.db_team_id(player_id) != team_id:
            report.team_moves += 1
    report.new_players.sort()
    report.stale_players.sort()


async def run_backfill(engine: AsyncEngine, options: BackfillOptions) -> BackfillReport:
    """Plan the backfill against the live database and, when ``options.apply``, write it."""
    today = datetime.now(US_EASTERN).date()
    end = options.end or today - timedelta(days=1)

    state_key = target_key(engine)
    pending = read_resume_date(state_key)
    resumed_from = None
    conn = await open_read_only(engine)
    try:
        start = options.start
        if start is None:
            latest = await latest_player_log_date(conn)
            if latest is None:
                raise IngestError("No player logs stored yet: pass an explicit start date")
            start = latest - timedelta(days=options.overlap_days)
            # The latest stored log says where the last run stopped, not that everything
            # before it was written: go back to the earliest date left incomplete.
            if pending is not None and pending < start:
                start = resumed_from = pending
        if start > end:
            raise IngestError(f"Start {start} is after end {end}: nothing to backfill")
        seasons = seasons_in_range(start, end)
        before = await take_snapshot(conn, seasons, today)
        state = await load_db_state(conn, start, end)
    finally:
        await conn.close()

    report = BackfillReport(
        mode="apply" if options.apply else "dry-run",
        start=start, end=end, seasons=seasons, before=before,
        boxscores_fetched=options.fetch_boxscores or options.apply,
        resumed_from=resumed_from, pending_resume=pending, resume_from=pending,
    )
    _progress(f"ESPN scoreboards {start - timedelta(days=1)} .. {end + timedelta(days=1)}")
    espn_games = await _crawl_scoreboards(
        start - timedelta(days=1), end + timedelta(days=1), today, options.concurrency, report,
    )
    report.plans = plan_games(espn_games, state.games, start, end)
    if report.boxscores_fetched:
        await _load_boxscores(report.plans, state.resolver, options.concurrency, report)
        report.double_booked = drop_double_booked(report.plans, state.games)
        _summarise_players(report, state.resolver)

    needed_teams = {t for p in report.plans for t in p.espn.teams}
    report.missing_team_ids = sorted(needed_teams - state.team_ids)
    report.missing_constraints = [
        f"{table}({', '.join(columns)})"
        for table, columns in REQUIRED_UNIQUE_KEYS
        if (table, frozenset(columns)) not in state.unique_keys
    ]

    if not options.apply:
        return report
    if report.missing_constraints:
        report.aborted = (
            "no unique index on " + "; ".join(report.missing_constraints)
            + " (the upserts depend on it; adding one is a migration, not this script's job)"
        )
        return report
    if report.missing_team_ids and not options.seed_teams:
        report.aborted = f"teams table lacks {len(report.missing_team_ids)} team(s); re-run with --seed-teams"
        return report
    if options.seed_teams and report.missing_team_ids:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await seed_teams(session)
        report.missing_team_ids = []

    report.applied = await apply_plans(engine, report.plans, state.resolver, options.overwrite)
    earliest_incomplete = min(incomplete_dates(report), default=None)
    report.resume_from = next_resume_date(pending, start, end, earliest_incomplete)
    report.resume_saved = write_resume_date(state_key, report.resume_from)
    conn = await open_read_only(engine)
    try:
        report.after = await take_snapshot(conn, seasons, today)
    finally:
        await conn.close()
    return report


# --------------------------------------------------------------------------- reporting


def _table(headers: list[str], rows: list[list]) -> list[str]:
    cells = [[str(h) for h in headers]] + [["" if v is None else str(v) for v in row] for row in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]
    lines = ["  " + "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in cells]
    lines.insert(1, "  " + "  ".join("-" * w for w in widths))
    return lines


def _season_rows(snapshot: dict, name: str, seasons: list[str]) -> list[list]:
    """Rows for the touched seasons plus the season before them, for context."""
    rows = snapshot["tables"][name]["rows"]
    first = min(seasons)
    earlier = [r for r in rows if r[0] < first][-1:]
    return earlier + [r for r in rows if r[0] >= first]


def render_report(report: BackfillReport) -> str:
    """Human-readable report: what the database holds, what ESPN has, what changes."""
    plans = report.plans
    usable = [p for p in plans if p.skip_reason is None]
    out: list[str] = []
    add = out.append

    add(f"ESPN game-log backfill - {report.mode.upper()}")
    add(f"range {report.start} .. {report.end}   seasons {', '.join(report.seasons)}")
    if report.mode == "dry-run":
        add("READ ONLY: nothing was written. Re-run with --apply to write.")
    if report.resumed_from:
        add(f"start pulled back to {report.resumed_from}: an earlier run left that date incomplete")
    elif report.pending_resume and (
        report.pending_resume < report.start or report.pending_resume > report.end
    ):
        add(f"note: {report.pending_resume} is still incomplete from an earlier run and is outside this range")
    if report.aborted:
        add(f"ABORTED before writing: {report.aborted}")

    add("")
    add("== database before ==")
    for label, value in report.before["latest"].items():
        add(f"  latest {label}: {value}")
    for name in _SEASON_TABLES:
        add(f"  {name}")
        out.extend("  " + line for line in _table(
            report.before["tables"][name]["headers"], _season_rows(report.before, name, report.seasons),
        ))

    add("")
    add("== ESPN ==")
    by_type = Counter(p.espn.season_type for p in plans)
    add(
        f"  completed games in range: {len(plans)}"
        f" (regular {by_type[SEASON_TYPE_REGULAR]}, playoffs {by_type[SEASON_TYPE_PLAYOFFS]},"
        f" play-in {by_type[SEASON_TYPE_PLAY_IN]})"
    )
    if plans:
        add(f"  first {min(p.espn.game_date for p in plans)}, last {max(p.espn.game_date for p in plans)}")
    if report.skipped_events:
        add("  events ignored: " + ", ".join(f"{k}={v}" for k, v in sorted(report.skipped_events.items())))

    add("")
    add("== plan ==" if report.mode == "dry-run" or report.aborted else "== plan (as computed before writing) ==")
    matched = [p for p in usable if p.existing is not None]
    nba_matched = sum(1 for p in matched if _is_nba_game_id(p.game_id))
    add(f"  games already stored: {len(matched)} ({nba_matched} under NBA IDs, {len(matched) - nba_matched} under other IDs)")
    add(f"  games to insert (stored under the ESPN event ID): {sum(1 for p in usable if p.is_new_game)}")
    add(f"  stored games whose status/season/playoff flag would be refreshed: {sum(1 for p in matched if p.meta_changes)}")
    if report.boxscores_fetched:
        add(f"  team log rows to insert: {sum(len(p.new_team_rows()) for p in usable)}")
        add(f"  zero-point team log rows to repair: {sum(len(p.repair_team_rows()) for p in usable)}")
        add(f"  team log rows already stored, left alone: {sum(len(p.kept_team_rows()) for p in usable)}")
        add(f"  player log rows to insert: {sum(len(p.new_player_rows()) for p in usable)}")
        add(f"  player log rows already stored, left alone: {sum(len(p.kept_player_rows()) for p in usable)}")
        add(f"  players to add to the players table: {len(report.new_players)}")
        add(f"  players whose team_id would move to their latest team: {report.team_moves}")
    else:
        add("  (box scores not fetched: row counts and player resolution were not checked)")

    if report.applied:
        a = report.applied
        add("")
        add("== written ==")
        add(f"  games inserted: {a.games_inserted}   games refreshed: {a.games_refreshed}")
        add(f"  players inserted: {a.players_inserted}   player team_id updates: {a.player_teams_updated}")
        add(f"  team log rows inserted or repaired: {a.team_rows_written}")
        add(f"  player log rows inserted: {a.player_rows_written}")

    add("")
    add("== problems ==")
    problems = 0
    if report.missing_constraints:
        problems += 1
        add(f"  no unique index on: {'; '.join(report.missing_constraints)} (--apply will refuse)")
    if report.missing_team_ids:
        problems += 1
        add(f"  team IDs missing from the teams table: {report.missing_team_ids}")
    for day, error in sorted(report.failed_dates.items()):
        problems += 1
        add(f"  scoreboard fetch failed for {day}: {error}")
    for event_id, error in sorted(report.failed_boxscores.items()):
        problems += 1
        add(f"  box score fetch failed for ESPN event {event_id}: {error}")
    for plan in report.skipped_plans:
        problems += 1
        add(f"  SKIPPED {plan.espn.game_date} ESPN event {plan.espn.event_id}: {plan.skip_reason}")
    if report.applied:
        for day, error in sorted(report.applied.failed_dates.items()):
            problems += 1
            add(f"  WRITE FAILED for {day}: {error}")
    for entry in report.double_booked:
        problems += 1
        add(
            f"  DROPPED second same-day row: player {entry['player_id']} on {entry['game_date']}"
            f" in game {entry['game_id']} ({entry['minutes']:g} min, {entry['pts']} pts)"
        )
    unresolved: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for entry in report.unresolved:
        unresolved[(entry["name"], entry["espn_athlete_id"])].append(entry)
    if unresolved:
        problems += 1
        add(f"  unresolved players (their rows are NOT written): {len(unresolved)} players, {len(report.unresolved)} rows")
        rows = [
            [name, athlete_id, len(entries), round(sum(e["minutes"] for e in entries)),
             min(e["game_date"] for e in entries), max(e["game_date"] for e in entries)]
            for (name, athlete_id), entries in sorted(unresolved.items(), key=lambda kv: -len(kv[1]))
        ]
        out.extend("  " + line for line in _table(
            ["ESPN name", "ESPN id", "games", "minutes", "first", "last"], rows,
        ))
    if not problems:
        add("  none")
    if report.applied and report.resume_from:
        if report.resume_saved:
            add(f"  the next run without --start resumes from {report.resume_from}")
        else:
            add(f"  could not record the resume point: pass --start {report.resume_from} on the next run")

    notes = [(p, note) for p in usable for note in p.notes]
    if notes or report.stale_players:
        add("")
        add("== worth a look ==")
        for plan, note in notes[:40]:
            add(f"  {plan.espn.game_date} {plan.game_id}: {note}")
        if len(notes) > 40:
            add(f"  ... and {len(notes) - 40} more")
        for player_id, name, last_game in report.stale_players:
            add(f"  {name} ({player_id}) last played {last_game}: comeback, or a name collision?")

    if report.new_players:
        add("")
        add(f"== new players ({len(report.new_players)}) ==")
        names = [f"{name} ({player_id})" for player_id, name in report.new_players]
        for i in range(0, len(names), 4):
            add("  " + ", ".join(names[i : i + 4]))

    add("")
    after = report.after
    add("== integrity checks (0 is healthy) ==" if after is None else "== integrity checks, before -> after (0 is healthy) ==")
    for name, value in report.before["integrity"].items():
        add(f"  {value:>6}  {name}" if after is None else f"  {value:>6} -> {after['integrity'][name]:<6}  {name}")

    if after is not None:
        add("")
        add("== database after ==")
        for label, value in after["latest"].items():
            add(f"  latest {label}: {report.before['latest'][label]} -> {value}")
        for label, value in after["totals"].items():
            previous = report.before["totals"][label]
            add(f"  {label}: {previous} -> {value} ({value - previous:+d})")
        for name in _SEASON_TABLES:
            add(f"  {name}")
            out.extend("  " + line for line in _table(
                after["tables"][name]["headers"], _season_rows(after, name, report.seasons),
            ))
    return "\n".join(out)


def report_to_json(report: BackfillReport) -> dict:
    """Machine-readable form of the report (dates as ISO strings)."""

    def plain(value):
        if isinstance(value, (date, datetime)):
            return value.isoformat()
        if isinstance(value, dict):
            return {str(k): plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [plain(v) for v in value]
        return value

    return plain({
        "mode": report.mode,
        "start": report.start,
        "end": report.end,
        "seasons": report.seasons,
        "aborted": report.aborted,
        "before": report.before,
        "after": report.after,
        "skipped_events": dict(report.skipped_events),
        "failed_dates": report.failed_dates,
        "failed_boxscores": report.failed_boxscores,
        "missing_team_ids": report.missing_team_ids,
        "missing_constraints": report.missing_constraints,
        "new_players": report.new_players,
        "stale_players": report.stale_players,
        "team_moves": report.team_moves,
        "double_booked": report.double_booked,
        "resumed_from": report.resumed_from,
        "resume_from": report.resume_from,
        "unresolved": report.unresolved,
        "applied": vars(report.applied) if report.applied else None,
        "games": [
            {
                "espn_event_id": p.espn.event_id,
                "game_id": p.game_id,
                "date": p.game_date,
                "season": p.espn.season,
                "is_playoffs": p.espn.is_playoffs,
                "matched_by": p.matched_by,
                "skip_reason": p.skip_reason,
                "notes": p.notes,
                "meta_changes": p.meta_changes,
                "new_team_rows": len(p.new_team_rows()),
                "repair_team_rows": len(p.repair_team_rows()),
                "new_player_rows": len(p.new_player_rows()),
                "unresolved": len(p.unresolved),
            }
            for p in report.plans
        ],
    })
