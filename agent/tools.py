"""Tools available to the LangGraph agent.

Mandatory:
  query_warehouse — read-only SELECT against the Supabase DWH.

Bonus (extra tool for grading):
  polymarket_live — fetch real-time market state from Polymarket Gamma API
                    (covers data not yet in the DWH, e.g. most recent hour).
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

import psycopg
import requests
from langchain_core.tools import tool

# ────────────────────────────────────────────────────────────────────
# Tool 1 — query_warehouse (mandatory)
# ────────────────────────────────────────────────────────────────────
_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|"
    r"COMMIT|ROLLBACK|VACUUM|MERGE|CALL|DO|COPY|REINDEX)\b",
    re.IGNORECASE,
)
_SELECT_START = re.compile(r"^\s*(WITH|SELECT)\b", re.IGNORECASE)
_MAX_ROWS = 100
_STATEMENT_TIMEOUT = "15s"


@tool
def query_warehouse(sql: str) -> str:
    """Execute a read-only SQL query against the Polymarket data warehouse.

    The query MUST start with SELECT or WITH. DDL/DML statements are blocked.
    Results are capped at 100 rows. Use the `polymarket` schema prefix on every
    table (e.g. `polymarket.dim_event`).

    Args:
        sql: A SQL SELECT query as a string.

    Returns:
        JSON string with 'columns', 'rows', 'row_count', and 'truncated' fields.
        On error, returns JSON with an 'error' field.
    """
    if not _SELECT_START.match(sql):
        return json.dumps({"error": "Query must start with SELECT or WITH (CTE)."})
    if _FORBIDDEN.search(sql):
        return json.dumps({"error": "DDL / DML statements are not allowed. Only SELECT."})

    db_url = os.environ.get("SUPABASE_DB_URL")
    if not db_url:
        return json.dumps({"error": "SUPABASE_DB_URL is not set in environment."})

    try:
        with psycopg.connect(db_url, prepare_threshold=None) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET statement_timeout = '{_STATEMENT_TIMEOUT}'")
                cur.execute(sql)
                if cur.description is None:
                    return json.dumps({"error": "Query returned no result set."})
                cols = [d.name for d in cur.description]
                rows = cur.fetchmany(_MAX_ROWS)
                # Convert to JSON-friendly types
                rows_clean: list[list[Any]] = []
                for r in rows:
                    rows_clean.append([_jsonify(v) for v in r])
                return json.dumps({
                    "columns": cols,
                    "rows": rows_clean,
                    "row_count": len(rows_clean),
                    "truncated": len(rows_clean) == _MAX_ROWS,
                }, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


def _jsonify(v: Any) -> Any:
    """Convert Postgres types to JSON-serialisable Python primitives."""
    if v is None or isinstance(v, (str, int, float, bool, list, dict)):
        return v
    # datetime, Decimal, UUID, etc. → string
    return str(v)


# ────────────────────────────────────────────────────────────────────
# Tool 2 — polymarket_live (bonus tool: external real-time API)
# ────────────────────────────────────────────────────────────────────
@tool
def polymarket_live(query: str, limit: int = 10) -> str:
    """Search Polymarket's live API for the most recent state of esports markets.

    Use this ONLY when the user asks about something that may not be in the
    warehouse yet (e.g. "right now", "live", "just created"), or to verify
    a value with the source. Filters to active CS2 / LoL events.

    Args:
        query:  free-text keyword to filter event titles (e.g. "T1", "MOUZ", "LCK")
        limit:  number of events to return (max 25)

    Returns:
        JSON string with a list of matching live events and their top markets.
    """
    limit = max(1, min(int(limit), 25))
    api = "https://gamma-api.polymarket.com"
    results: list[dict] = []
    seen: set[str] = set()
    q_lower = query.lower().strip()

    for slug in ("counter-strike-2", "league-of-legends"):
        try:
            r = requests.get(f"{api}/events", params={
                "active": "true", "closed": "false",
                "tag_slug": slug, "limit": 100,
                "order": "volume24hr", "ascending": "false",
            }, timeout=15)
            r.raise_for_status()
            for ev in r.json():
                eid = str(ev.get("id"))
                if eid in seen:
                    continue
                title = ev.get("title", "")
                if q_lower and q_lower not in title.lower():
                    continue
                seen.add(eid)
                # Extract main market (first one, usually match winner)
                top_market = None
                for m in (ev.get("markets") or [])[:1]:
                    prices = m.get("outcomePrices", "[]")
                    outcomes = m.get("outcomes", "[]")
                    try:
                        prices = json.loads(prices) if isinstance(prices, str) else prices
                        outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
                    except Exception:
                        pass
                    top_market = {
                        "question": m.get("question"),
                        "outcomes": outcomes,
                        "prices": prices,
                        "volume_24h": m.get("volume24hr"),
                    }
                results.append({
                    "event_id": eid,
                    "subcategory": "cs2" if slug.startswith("counter") else "league-of-legends",
                    "title": title,
                    "start_time": ev.get("startTime"),
                    "score": ev.get("score"),
                    "live": ev.get("live"),
                    "ended": ev.get("ended"),
                    "volume_24h_usd": ev.get("volume24hr"),
                    "open_interest": ev.get("openInterest"),
                    "top_market": top_market,
                })
                if len(results) >= limit:
                    break
            if len(results) >= limit:
                break
        except Exception as e:
            return json.dumps({"error": f"Polymarket API error: {type(e).__name__}: {e}"})

    return json.dumps({"results": results, "count": len(results)}, default=str)


# ────────────────────────────────────────────────────────────────────
# Tool 3 — lolesports_info (bonus: enrich bets with calendar + standings)
# ────────────────────────────────────────────────────────────────────
_LOL_API = "https://esports-api.lolesports.com/persisted/gw"
_LOL_HEADERS = {"x-api-key": "0TvQnueqKa5mxJntVWt0w4LpLfEkrV1Ta8rQBb9Z"}
_LOL_LEAGUES_CACHE: dict[str, str] | None = None  # slug/code -> league_id


def _lol_leagues() -> dict[str, str]:
    """Fetch and cache the leagues mapping (slug + name -> id)."""
    global _LOL_LEAGUES_CACHE
    if _LOL_LEAGUES_CACHE is not None:
        return _LOL_LEAGUES_CACHE
    r = requests.get(f"{_LOL_API}/getLeagues", params={"hl": "en-US"},
                     headers=_LOL_HEADERS, timeout=10)
    r.raise_for_status()
    mapping: dict[str, str] = {}
    for lg in r.json()["data"]["leagues"]:
        mapping[lg["slug"].lower()] = lg["id"]
        mapping[lg["name"].lower()] = lg["id"]
    _LOL_LEAGUES_CACHE = mapping
    return mapping


def _lol_resolve_league(query: str) -> str | None:
    """Map a user-friendly league name (LCK, LEC…) to its API id."""
    leagues = _lol_leagues()
    q = query.lower().strip()
    if q in leagues:
        return leagues[q]
    for key, lid in leagues.items():
        if q in key or key in q:
            return lid
    return None


def _lol_current_tournament(league_id: str) -> dict | None:
    """Return the ongoing tournament for a league, or the most recently completed."""
    from datetime import date
    r = requests.get(f"{_LOL_API}/getTournamentsForLeague",
                     params={"hl": "en-US", "leagueId": league_id},
                     headers=_LOL_HEADERS, timeout=10)
    r.raise_for_status()
    tours = r.json()["data"]["leagues"][0]["tournaments"]
    if not tours:
        return None
    today = date.today().isoformat()
    # 1. Ongoing: today between startDate and endDate
    ongoing = [t for t in tours
               if (t.get("startDate") or "") <= today <= (t.get("endDate") or "9999")]
    if ongoing:
        return sorted(ongoing, key=lambda t: t.get("startDate") or "", reverse=True)[0]
    # 2. Most recently completed (endDate <= today)
    past = [t for t in tours if (t.get("endDate") or "") <= today]
    if past:
        return sorted(past, key=lambda t: t.get("endDate") or "", reverse=True)[0]
    # 3. Fallback: earliest upcoming
    return sorted(tours, key=lambda t: t.get("startDate") or "")[0]


def _lol_simplify_event(ev: dict) -> dict:
    """Trim a schedule event to the fields the LLM actually needs."""
    match = ev.get("match") or {}
    teams = match.get("teams") or []
    return {
        "start_time": ev.get("startTime"),
        "state": ev.get("state"),
        "block": ev.get("blockName"),
        "league": (ev.get("league") or {}).get("name"),
        "format": (match.get("strategy") or {}).get("type"),
        "best_of": (match.get("strategy") or {}).get("count"),
        "teams": [
            {
                "code": t.get("code"),
                "name": t.get("name"),
                "wins_in_match": (t.get("result") or {}).get("gameWins"),
                "outcome": (t.get("result") or {}).get("outcome"),
                "season_record": t.get("record"),
            }
            for t in teams
        ],
    }


@tool
def lolesports_info(query: str, kind: str = "schedule", limit: int = 10) -> str:
    """Fetch live League of Legends esports info from lolesports.com.

    Use this to enrich Polymarket bets with the actual calendar, standings,
    and head-to-head history. Helpful for "is T1 favoured?" or "who's playing
    this week in LCK?" type questions.

    Args:
        query: Depending on `kind`:
            - "schedule":  team code/name (e.g. "T1", "Gen.G") OR league
                           code (LCK, LEC, LCS, LPL, MSI, Worlds). Empty
                           string returns the global upcoming schedule.
            - "standings": league code (LCK, LEC, LCS, LPL…) — uses the
                           current/most recent split.
            - "h2h":       "TEAM_A vs TEAM_B" (e.g. "T1 vs Gen.G") — last
                           completed matches between the two teams.
        kind:  one of "schedule", "standings", "h2h". Default "schedule".
        limit: max events to return (1-25, default 10).

    Returns:
        JSON string with the requested info, or {"error": "..."}.
    """
    limit = max(1, min(int(limit), 25))
    kind = (kind or "schedule").lower()
    q = (query or "").strip()

    try:
        if kind == "standings":
            lid = _lol_resolve_league(q)
            if not lid:
                return json.dumps({"error": f"Unknown league '{q}'. Try LCK, LEC, LCS, LPL, MSI, Worlds."})
            tour = _lol_current_tournament(lid)
            if not tour:
                return json.dumps({"error": f"No tournaments found for league '{q}'."})
            r = requests.get(f"{_LOL_API}/getStandings",
                             params={"hl": "en-US", "tournamentId": tour["id"]},
                             headers=_LOL_HEADERS, timeout=10)
            r.raise_for_status()
            stages = r.json()["data"]["standings"][0]["stages"]
            ranked: list[dict] = []
            for stage in stages:
                for section in stage.get("sections", []):
                    for ranking in section.get("rankings", []) or []:
                        ord_ = ranking.get("ordinal")
                        for team in ranking.get("teams", []):
                            ranked.append({
                                "rank": ord_,
                                "code": team.get("code"),
                                "name": team.get("name"),
                                "wins": (team.get("record") or {}).get("wins"),
                                "losses": (team.get("record") or {}).get("losses"),
                                "stage": stage.get("name"),
                                "section": section.get("name"),
                            })
            return json.dumps({
                "tournament": tour["slug"],
                "start_date": tour.get("startDate"),
                "end_date": tour.get("endDate"),
                "standings": ranked,
                "count": len(ranked),
            }, default=str)

        # h2h: search across the major leagues (LCK, LEC, LCS, LPL, MSI, Worlds)
        if kind == "h2h":
            if " vs " not in q.lower():
                return json.dumps({"error": "h2h query must be 'TEAM_A vs TEAM_B'."})
            ta, tb = [p.strip().lower() for p in re.split(r"\s+vs\s+", q, flags=re.IGNORECASE, maxsplit=1)]
            leagues_map = _lol_leagues()
            major_ids = [leagues_map[k] for k in ("lck", "lec", "lcs", "lpl", "msi", "worlds")
                         if k in leagues_map]
            all_events: list[dict] = []
            for lid in major_ids:
                try:
                    rr = requests.get(f"{_LOL_API}/getSchedule",
                                      params={"hl": "en-US", "leagueId": lid},
                                      headers=_LOL_HEADERS, timeout=10)
                    rr.raise_for_status()
                    all_events.extend(rr.json()["data"]["schedule"]["events"] or [])
                except Exception:
                    continue
            matches = []
            for ev in all_events:
                teams = (ev.get("match") or {}).get("teams") or []
                if len(teams) != 2:
                    continue
                pool = []
                for t in teams:
                    pool.append((t.get("code") or "").lower())
                    pool.append((t.get("name") or "").lower())
                if any(ta in k for k in pool if k) and any(tb in k for k in pool if k):
                    matches.append(_lol_simplify_event(ev))
            # Most recent completed first
            matches = [m for m in matches if m.get("state") == "completed"]
            matches.sort(key=lambda m: m.get("start_time") or "", reverse=True)
            return json.dumps({"query": q, "matches": matches[:limit],
                               "count": min(len(matches), limit)}, default=str)

        # schedule: fetch league schedule (or global if no query)
        params: dict[str, Any] = {"hl": "en-US"}
        league_id = _lol_resolve_league(q) if q else None
        if league_id:
            params["leagueId"] = league_id
        r = requests.get(f"{_LOL_API}/getSchedule", params=params,
                         headers=_LOL_HEADERS, timeout=10)
        r.raise_for_status()
        events = r.json()["data"]["schedule"]["events"] or []

        # kind == "schedule"
        if q and not league_id:
            # Filter by team
            ql = q.lower()
            events = [
                ev for ev in events
                if any(
                    ql in (t.get("code") or "").lower() or ql in (t.get("name") or "").lower()
                    for t in ((ev.get("match") or {}).get("teams") or [])
                )
            ]
        # Prefer upcoming/live, fall back to recent completed
        upcoming = [ev for ev in events if ev.get("state") in ("unstarted", "inProgress")]
        completed = [ev for ev in events if ev.get("state") == "completed"]
        chosen = (upcoming[:limit] if upcoming else completed[-limit:])
        return json.dumps({
            "query": q or "(global)",
            "filter": "league" if league_id else ("team" if q else "none"),
            "events": [_lol_simplify_event(ev) for ev in chosen],
            "count": len(chosen),
        }, default=str)

    except requests.HTTPError as e:
        return json.dumps({"error": f"lolesports HTTP {e.response.status_code}: {e}"})
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


# Exported for the graph to bind
ALL_TOOLS = [query_warehouse, polymarket_live, lolesports_info]
