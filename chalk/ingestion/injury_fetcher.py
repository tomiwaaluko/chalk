"""NBA injury ingestion via ESPN and Gemini structured extraction."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import Any

import httpx
import structlog
from nba_api.stats.static import players as nba_static_players
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from chalk.config import settings
from chalk.db.models import Injury, Player
from chalk.exceptions import IngestError

try:
    from google import genai
    from google.genai import types
except ImportError:  # pragma: no cover - exercised when dependency is absent locally
    genai = None
    types = None

log = structlog.get_logger()

ESPN_INJURY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
INJURY_SOURCE = "ESPN/Gemini"
RECOVERY_SOURCE = "ESPN/reconciled"
RECOVERY_NOTE = "No longer listed on the ESPN injury report"
# The window in which readers (roster features, predictions, get_player_status) carry a
# player's last report forward.
INJURY_LOOKBACK_DAYS = 7
MISSING_GEMINI_KEY_MESSAGE = (
    "GEMINI_API_KEY not configured. Skipping injury ingestion.\n"
    "Set this in Railway environment variables and your local .env file.\n"
    "Get a free key at: https://aistudio.google.com/app/apikey"
)
GEMINI_SYSTEM_INSTRUCTION = """You extract NBA injury data into JSON. Return ONLY valid JSON with no
markdown, no backticks, no explanation. Use exactly this schema:
{
  "player_name": "string",
  "status": "Active" | "Questionable" | "Doubtful" | "Out",
  "injury_type": "string or null",
  "return_date": "YYYY-MM-DD or null",
  "notes": "string or null"
}
If return_date is uncertain, use null. Never guess dates."""
GEMINI_MODEL = settings.GEMINI_MODEL

_VALID_STATUSES = {"Active", "Questionable", "Doubtful", "Out"}
_SUFFIX_TOKENS = {"jr", "sr", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"}
# NBA person IDs missing from the pinned nba_api (1.11.4) static player list: the 2026 draft
# class plus two-way / camp signings. Source: nba_api 1.12.0 static data. Add a line here when
# a name hits `player_not_found` (injuries) or `espn_player_unmapped` (ESPN box scores) —
# that avoids bumping the production nba_api pin just to pick up new players.
_HARDCODED_PLAYERS: dict[int, str] = {
    1631174: "Tyler Burton",
    1631215: "Khalifa Diop",
    1631351: "Lucas Williamson",
    1631457: "Alex Morales",
    1641751: "Arthur Kaluma",
    1641759: "Dillon Mitchell",
    1641761: "Grant Nelson",
    1641807: "Norchad Omier",
    1641844: "Tarik Biberović",
    1641869: "Malachi Smith",
    1642284: "Alex Karaban",
    1642350: "Trevon Brazile",
    1642362: "Payton Sandfort",
    1642369: "Michael Ajayi",
    1642380: "Adama Bal",
    1642391: "Ugonna Onyenso",
    1642394: "Baba Miller",
    1642396: "Blake Hinson",
    1642400: "Tristan Enaruna",
    1642468: "Darius Brown II",
    1642490: "Josh Oduro",
    1642504: "Cormac Ryan",
    1642865: "Yaxel Lendeborg",
    1642881: "Bogoljub Marković",
    1642882: "Julian Reese",
    1642889: "Labaron Philon Jr.",
    1642892: "Bennett Stirtz",
    1642912: "Isaiah Evans",
    1642923: "Otega Oweh",
    1642927: "Nate Bittle",
    1642933: "Keshon Gilbert",
    1642942: "Jahmai Mashack",
    1642951: "Sean Pedulla",
    1642955: "Kadary Richmond",
    1642967: "John Poulakidas",
    1643016: "Bez Mbeng",
    1643018: "LJ Cryer",
    1643022: "Jaden Akins",
    1643052: "Chaney Johnson",
    1643060: "Hayden Gray",
    1643133: "Lawson Lovering",
    1643158: "Andersson Garcia",
    1643253: "Toby Okani",
    1643257: "Jayson Kent",
    1643407: "AJ Dybantsa",
    1643408: "Darryn Peterson",
    1643409: "Cameron Boozer",
    1643410: "Caleb Wilson",
    1643411: "Darius Acuff Jr.",
    1643412: "Kingston Flemings",
    1643413: "Keaton Wagler",
    1643414: "Mikel Brown Jr.",
    1643415: "Brayden Burries",
    1643416: "Chris Cenac Jr.",
    1643417: "Nate Ament",
    1643418: "Cameron Carr",
    1643419: "Hannes Steinbach",
    1643509: "Meleek Thomas",
    1643510: "Karim López",
    1643512: "Allen Graves",
    1643515: "Christian Anderson",
    1643516: "Morez Johnson Jr.",
    1643517: "Dailyn Swain",
    1643519: "Jayden Quaintance",
    1643520: "Koa Peat",
    1643530: "Aday Mara",
    1643536: "Ebuka Okorie",
    1643538: "Joshua Jefferson",
    1643539: "Henri Veesaar",
    1643542: "Tarris Reed Jr.",
    1643544: "Zuby Ejiofor",
    1643547: "Sergio de Larrea",
    1643548: "Tyler Bilodeau",
    1643551: "Ja'Kobi Gillespie",
    1643552: "Braden Smith",
    1643553: "Ryan Conwell",
    1643555: "Jaron Pierre Jr.",
    1643558: "Jaden Bradley",
    1643567: "Emanuel Sharp",
    1643568: "Nick Martinelli",
    1643570: "Bruce Thornton",
    1643573: "Kylan Boswell",
    1643576: "Maliq Brown",
    1643588: "Tobi Lawal",
    1643589: "Tyler Nickel",
    1643590: "Felix Okpara",
    1643591: "Tobe Awaka",
    1643593: "Izaiyah Nelson",
    1643595: "Quadir Copeland",
    1643621: "Tre Donaldson",
    1643624: "Bryce Hopkins",
    1643633: "Graham Ike",
    1643637: "Jaylin Sellers",
    1643640: "Ernest Udeh, Jr.",
    1643717: "Josh Dix",
    1643721: "Carson Cooper",
    1643738: "Malik Dia",
    1643758: "AK Okereke",
    1643813: "Alpha Diallo",
    # Not in nba_api 1.12.0 either: 2026-27 two-way signings seen in ESPN box scores.
    # IDs taken from nba.com/player/<id>.
    1642578: "John Ukomadu",
    1643113: "Zack Austin",
    1643265: "Jonas Aidoo",
}


def _normalize_player_name(name: str) -> str:
    """Normalize player names for resilient matching across punctuation/suffix variants."""
    name = unicodedata.normalize("NFKD", name)
    name = "".join(c for c in name if not unicodedata.combining(c))
    cleaned = re.sub(r"[^a-z0-9\s]", "", name.lower())
    tokens = [token for token in cleaned.split() if token not in _SUFFIX_TOKENS]
    return " ".join(tokens)


# Normalized name -> NBA person ID, consulted after the DB and nba_api static lookups miss.
_HARDCODED_PLAYER_ID_FALLBACKS: dict[str, int] = {
    _normalize_player_name(name): player_id for player_id, name in _HARDCODED_PLAYERS.items()
}


@lru_cache(maxsize=1)
def _get_static_player_lookup() -> dict[str, tuple[int, str]]:
    """
    Build a normalized-name -> (player_id, full_name) map from nba_api static players.
    Prefer active players when duplicate normalized names exist.
    """
    lookup: dict[str, tuple[int, str]] = {}
    for player in nba_static_players.get_players():
        normalized = _normalize_player_name(player["full_name"])
        if not normalized:
            continue

        existing = lookup.get(normalized)
        if existing is None or player.get("is_active", False):
            lookup[normalized] = (int(player["id"]), player["full_name"])
    return lookup


def _clean_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_return_date(value: Any) -> date | None:
    text = _clean_optional_text(value)
    if text is None:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _normalize_status(value: Any) -> str:
    if not isinstance(value, str):
        return "Active"
    normalized = value.strip().title()
    return normalized if normalized in _VALID_STATUSES else "Active"


def _parse_gemini_json(text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        log.warning("injury_gemini_json_parse_failed", response=text[:500])
        return None

    if not isinstance(payload, dict):
        log.warning("injury_gemini_json_parse_failed", response=text[:500])
        return None

    return {
        "player_name": _clean_optional_text(payload.get("player_name")),
        "status": _normalize_status(payload.get("status")),
        "injury_type": _clean_optional_text(payload.get("injury_type")),
        "return_date": _parse_return_date(payload.get("return_date")),
        "notes": _clean_optional_text(payload.get("notes")),
    }


def _extract_espn_player_records(data: dict[str, Any]) -> list[dict[str, str]]:
    """Extract raw player injury records from ESPN's nested injury response."""
    records: list[dict[str, str]] = []
    for team_entry in data.get("injuries", []):
        team_data = team_entry.get("team") or {}
        team = (
            team_data.get("displayName")
            or team_data.get("name")
            or team_data.get("abbreviation")
            or ""
        )
        for injury in team_entry.get("injuries", []):
            athlete = injury.get("athlete") or {}
            full_name = athlete.get("displayName") or athlete.get("fullName") or ""
            if not full_name:
                continue

            details = injury.get("details") or {}
            raw_notes = (
                details.get("detail")
                or injury.get("shortComment")
                or injury.get("longComment")
                or injury.get("detail")
                or ""
            )
            records.append(
                {
                    "full_name": full_name,
                    "team": team,
                    "raw_status": str(injury.get("status") or ""),
                    "raw_notes": str(raw_notes or ""),
                }
            )
    return records


async def _fetch_espn_injuries() -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(ESPN_INJURY_URL)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        raise IngestError(f"Failed to fetch injuries from ESPN API: {exc}") from exc


async def _match_player_id_by_name(session: AsyncSession, player_name: str) -> int | None:
    """Match Gemini's player name to the local players table case-insensitively."""
    result = await session.execute(
        select(Player.player_id).where(func.lower(Player.name) == player_name.lower())
    )
    player_id = result.scalar_one_or_none()
    if player_id is None:
        log.warning("player_not_found", name=player_name)
    return player_id


async def resolve_player_id(session: AsyncSession, display_name: str) -> int | None:
    """Look up player_id by name using DB first, then legacy nba_api static fallback."""
    result = await session.execute(select(Player.player_id).where(Player.name == display_name))
    row = result.scalar_one_or_none()
    if row is not None:
        return row

    normalized_name = _normalize_player_name(display_name)
    static_match = _get_static_player_lookup().get(normalized_name)
    if static_match is not None:
        player_id, matched_name = static_match
        log.info(
            "player_resolved_from_static",
            name=display_name,
            matched_name=matched_name,
            player_id=player_id,
        )
        return player_id

    hardcoded_player_id = _HARDCODED_PLAYER_ID_FALLBACKS.get(normalized_name)
    if hardcoded_player_id is not None:
        log.info(
            "player_resolved_from_hardcoded",
            name=display_name,
            normalized_name=normalized_name,
            player_id=hardcoded_player_id,
        )
        return hardcoded_player_id

    log.warning("player_not_found", name=display_name)
    return None


async def _filter_valid_player_ids(session: AsyncSession, rows: list[dict]) -> list[dict]:
    """Remove rows whose player_id does not exist in the players table."""
    if not rows:
        return rows
    unique_ids = {r["player_id"] for r in rows}
    result = await session.execute(
        select(Player.player_id).where(Player.player_id.in_(unique_ids))
    )
    existing_ids = {row[0] for row in result.fetchall()}
    missing_ids = unique_ids - existing_ids
    if missing_ids:
        for pid in missing_ids:
            log.warning("injury_skipped_missing_player", player_id=pid)
    return [r for r in rows if r["player_id"] in existing_ids]


async def upsert_injuries(session: AsyncSession, rows: list[dict]) -> int:
    """Upsert injury rows. Returns count of rows affected."""
    rows = await _filter_valid_player_ids(session, rows)
    if not rows:
        return 0
    write_rows = [
        {
            "player_id": row["player_id"],
            "report_date": row["report_date"],
            "status": row["status"],
            "injury_type": row.get("injury_type"),
            "return_date": row.get("return_date"),
            "notes": row.get("notes"),
            "source": row["source"],
        }
        for row in rows
    ]

    stmt = pg_insert(Injury).values(write_rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["player_id", "report_date"],
        set_={
            "status": stmt.excluded.status,
            "injury_type": stmt.excluded.injury_type,
            "return_date": stmt.excluded.return_date,
            "notes": stmt.excluded.notes,
            "source": stmt.excluded.source,
        },
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount or 0


async def _recovered_player_rows(
    session: AsyncSession,
    report_date: date,
    records: list[dict[str, str]],
    reported_player_ids: set[int],
) -> list[dict[str, Any]]:
    """Build ``Active`` rows for players who have dropped off the ESPN injury feed.

    ESPN lists only injured players, so a recovery arrives as an absence from the feed.
    Readers carry a player's last report forward for ``INJURY_LOOKBACK_DAYS``; without a
    row recording the recovery, his last ``Out`` would count as current for that long.

    A player is recovered when his latest report in the window is not ``Active`` and
    ``records`` (the raw feed) does not name him. Matching on the raw feed names, not on
    the rows extracted from them, keeps a player injured when he is still listed but his
    Gemini extraction or name match failed in this run.
    """
    listed_names = {_normalize_player_name(record["full_name"]) for record in records}
    result = await session.execute(
        select(Injury.player_id, Player.name, Injury.status)
        .join(Player, Injury.player_id == Player.player_id)
        .where(Injury.report_date <= report_date)
        .where(Injury.report_date >= report_date - timedelta(days=INJURY_LOOKBACK_DAYS))
        .order_by(Injury.player_id, Injury.report_date.desc())
    )
    rows: list[dict[str, Any]] = []
    seen_player_ids: set[int] = set()
    for player_id, name, status in result.all():
        if player_id in seen_player_ids:
            continue
        seen_player_ids.add(player_id)
        if (status or "").strip().lower() == "active":
            continue
        if player_id in reported_player_ids or _normalize_player_name(name) in listed_names:
            continue
        rows.append(
            {
                "player_id": player_id,
                "report_date": report_date,
                "status": "Active",
                "injury_type": None,
                "return_date": None,
                "notes": RECOVERY_NOTE,
                "source": RECOVERY_SOURCE,
            }
        )
    return rows


def _build_gemini_prompt(record: dict[str, str]) -> str:
    return (
        f"Player: {record['full_name']}\n"
        f"Team: {record['team']}\n"
        f"Status: {record['raw_status']}\n"
        f"Notes: {record['raw_notes']}"
    )


async def _extract_with_gemini(client: Any, record: dict[str, str]) -> dict[str, Any] | None:
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        config=types.GenerateContentConfig(
            system_instruction=GEMINI_SYSTEM_INSTRUCTION,
        ),
        contents=_build_gemini_prompt(record),
    )
    text = getattr(response, "text", "") or ""
    extracted = _parse_gemini_json(text)
    if extracted is not None and extracted["player_name"] is None:
        extracted["player_name"] = record["full_name"]
    return extracted


async def fetch_and_store_injuries(db: AsyncSession) -> dict:
    """Fetch ESPN injuries, extract structured fields with Gemini, and upsert them."""
    if settings.gemini_api_key is None:
        log.info(MISSING_GEMINI_KEY_MESSAGE)
        return {"processed": 0, "inserted": 0, "skipped": 0, "errors": 0, "recovered": 0}
    if genai is None or types is None:
        raise IngestError("google-genai is not installed")

    # TODO: Set GEMINI_API_KEY in .env (local) and Railway env vars (production)
    # Get a free key at: https://aistudio.google.com/app/apikey
    client = genai.Client(api_key=settings.gemini_api_key)

    data = await _fetch_espn_injuries()
    records = _extract_espn_player_records(data)
    rows: list[dict[str, Any]] = []
    summary = {"processed": len(records), "inserted": 0, "skipped": 0, "errors": 0, "recovered": 0}
    report_date = date.today()

    for record in records:
        try:
            extracted = await _extract_with_gemini(client, record)
            await asyncio.sleep(0.5)
            if extracted is None:
                summary["skipped"] += 1
                continue

            player_id = await _match_player_id_by_name(db, extracted["player_name"])
            if player_id is None:
                summary["skipped"] += 1
                continue

            notes = extracted["notes"]
            rows.append(
                {
                    "player_id": player_id,
                    "report_date": report_date,
                    "status": extracted["status"],
                    "injury_type": extracted["injury_type"],
                    "return_date": extracted["return_date"],
                    "notes": notes,
                    "source": INJURY_SOURCE,
                }
            )
        except Exception as exc:
            summary["errors"] += 1
            log.warning(
                "injury_player_extract_failed",
                player=record.get("full_name"),
                error=str(exc),
            )

    summary["inserted"] = await upsert_injuries(db, rows)
    # An empty feed is more likely a bad response than a league with no injuries, so it
    # clears nobody; the lookback window expires stale reports on its own.
    if records:
        recovered_rows = await _recovered_player_rows(
            db, report_date, records, {row["player_id"] for row in rows}
        )
        if recovered_rows:
            summary["recovered"] = await upsert_injuries(db, recovered_rows)
            log.info("injury_recovered_players_reconciled", players=summary["recovered"])
    return summary


async def ingest_injuries(session: AsyncSession) -> int:
    """Compatibility wrapper for older DAGs and Railway scripts."""
    summary = await fetch_and_store_injuries(session)
    return int(summary["inserted"])


async def get_player_status(session: AsyncSession, player_id: int, game_date: date) -> str:
    """Return most recent injury status for a player on or before game_date (7-day window)."""
    result = await session.execute(
        select(Injury.status)
        .where(Injury.player_id == player_id, Injury.report_date <= game_date)
        .where(Injury.report_date >= game_date - timedelta(days=INJURY_LOOKBACK_DAYS))
        .order_by(Injury.report_date.desc())
        .limit(1)
    )
    status = result.scalar_one_or_none()
    if inspect.isawaitable(status):
        status = await status
    return status if isinstance(status, str) and status else "Active"
