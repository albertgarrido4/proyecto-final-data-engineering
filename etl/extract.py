"""Phase 1 (v2): Polymarket → S3 raw extraction.

Captures full match/event data including:
  - Series (tournament/competition)
  - Event (match: teams, format, score, live state, open interest)
  - Markets (per-market pricing with type classification)

Output S3 layout:
  s3://{bucket}/{prefix}/year=YYYY/month=MM/day=DD/hour=HH/snapshot.parquet

CLI:
  uv run python -m etl.extract
"""
from __future__ import annotations

import io
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable

import boto3
import pandas as pd
import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from etl.config import TARGETS, EsportsTarget, load_settings

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

PAGE_SIZE = 100


# ────────────────────────────────────────────────────────────────────
# API client
# ────────────────────────────────────────────────────────────────────
@retry(stop=stop_after_attempt(4), wait=wait_exponential(multiplier=1, min=2, max=20))
def _get(url: str, params: dict[str, Any]) -> list[dict]:
    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_events_for_tag(api_base: str, tag_slug: str) -> list[dict]:
    out: list[dict] = []
    offset = 0
    while True:
        batch = _get(f"{api_base}/events", {
            "active": "true", "closed": "false",
            "tag_slug": tag_slug, "limit": PAGE_SIZE, "offset": offset,
        })
        if not batch:
            break
        out.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    log.info("tag=%s -> %d active events", tag_slug, len(out))
    return out


def fetch_all(api_base: str, targets: Iterable[EsportsTarget]) -> dict[str, list[dict]]:
    by_sub: dict[str, dict[str, dict]] = {t.subcategory: {} for t in targets}
    for t in targets:
        for slug in t.tag_slugs:
            for ev in fetch_events_for_tag(api_base, slug):
                by_sub[t.subcategory][str(ev["id"])] = ev
    return {sub: list(evs.values()) for sub, evs in by_sub.items()}


# ────────────────────────────────────────────────────────────────────
# Parsing helpers
# ────────────────────────────────────────────────────────────────────
def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _parse_json_field(val: Any) -> Any:
    if isinstance(val, str):
        try:
            return json.loads(val)
        except (ValueError, json.JSONDecodeError):
            return val
    return val


# Regexes for team/tournament parsing
_MATCH_RE = re.compile(
    r"^(?:Counter-Strike|LoL):\s*(.+?)\s+vs\s+(.+?)"
    r"(?:\s*\(([^)]+)\))?"    # optional (BO3)
    r"(?:\s*-\s*(.+))?$",     # optional - TOURNAMENT
    re.IGNORECASE,
)
_FORMAT_RE = re.compile(r"\b(Bo[135]|BO[135])\b")


def _parse_match_title(title: str) -> dict:
    """Extract team_a, team_b, match_format, tournament from event title."""
    m = _MATCH_RE.match(title or "")
    if not m:
        return {"team_a": None, "team_b": None, "match_format": None, "tournament": None}
    team_a, team_b = m.group(1), m.group(2)
    fmt = m.group(3) or ""
    tournament = (m.group(4) or "").strip() or None
    # Normalise format: "BO3" → "Bo3"
    fm = _FORMAT_RE.search(fmt) or _FORMAT_RE.search(title)
    match_format = fm.group(0).capitalize() if fm else None
    return {"team_a": team_a.strip(), "team_b": team_b.strip(),
            "match_format": match_format, "tournament": tournament}


def _parse_score(score_str: str | None) -> str | None:
    """Extract map score from Polymarket score field: '000-000|2-1|Bo3' -> '2-1'."""
    if not score_str:
        return None
    parts = score_str.split("|")
    if len(parts) >= 2:
        return parts[1]
    return score_str


def _classify_market(question: str, event_title: str, is_match_event: bool = True) -> tuple[str, int | None]:
    """Return (market_type, map_number).

    Args:
        question:        the market question
        event_title:     the parent event title
        is_match_event:  True if the event is a "TEAM_A vs TEAM_B" match,
                         False for tournament-level / specials events
                         (e.g. "PGL Astana 2026 Winner")

    Hierarchy (most specific first):
      match_winner > map_winner > total_maps > map_handicap > first_blood >
      objective_prop > kills_prop > odd_even_prop >
      qualification > player_career > meta_market > tournament_winner > other
    """
    q = question.lower().strip()
    et = (event_title or "").lower().strip()

    # Match-level: exact title match
    if q == et:
        return "match_winner", None

    # Map / game number-specific
    m = re.search(r"\b(?:map|game)\s*(\d)\s*winner\b", q)
    if m:
        return "map_winner", int(m.group(1))
    if re.search(r"games total|o/u \d+(?:\.\d+)? maps|map o/u", q):
        return "total_maps", None
    if "handicap" in q:
        return "map_handicap", None

    # LoL-specific props
    if "first blood" in q:
        return "first_blood", None
    if any(k in q for k in ("baron nashor", "dragon", "inhibitor")):
        return "objective_prop", None
    if any(k in q for k in ("quadra kill", "penta kill", "total kills",
                            "kills o/u", "over/under", "kills over", "kills under")):
        return "kills_prop", None
    if "odd/even" in q or "odd or even" in q:
        return "odd_even_prop", None

    # Career / meta / qualification — moved up to capture the "other" bucket
    # Order matters: qualification is more specific than tournament_winner.
    if re.search(r"\bqualif(y|ies|ied|ying|ication)\b", q):
        return "qualification", None
    if re.search(r"\bretire(s|d|ment)?\b|\bsigns?\b.*\bfor\b|\bjoin(s|ed)\b.*\b(team|org)", q):
        return "player_career", None
    # Meta = decisions made by Valve / Riot / publishers
    if re.search(r"\b(valve|riot)\b.*\b(add|remove|change|update|release)\b", q) or \
       re.search(r"\b(map pool|patch|champion|operator)\b", q):
        return "meta_market", None

    # Tournament-level outcomes
    if re.search(r"\bwill\b.*\bwin\b.*\b(tournament|championship|major|season|league|cup|worlds|playoffs)\b", q):
        return "tournament_winner", None
    if re.search(r"\bwinner\b", q) and not re.search(r"\b(map|game)\b", q):
        return "tournament_winner", None
    # Non-match events: "Will TEAM win EVENT?" or "Will another team win?" patterns
    if not is_match_event and re.search(r"\bwill\b.*\bwin\b", q):
        return "tournament_winner", None

    return "other", None


# ────────────────────────────────────────────────────────────────────
# Flattening
# ────────────────────────────────────────────────────────────────────
def flatten(events_by_sub: dict[str, list[dict]], snapshot_ts: datetime) -> dict[str, pd.DataFrame]:
    """Return {'events': df, 'markets': df} — separate tables for transform."""
    snap_iso = snapshot_ts.isoformat()
    event_rows: list[dict] = []
    market_rows: list[dict] = []

    for subcategory, events in events_by_sub.items():
        for ev in events:
            ev_id = str(ev["id"])
            ev_title = ev.get("title") or ""
            ev_tags = [t.get("slug") for t in (ev.get("tags") or []) if t.get("slug")]
            score_raw = ev.get("score")
            parsed = _parse_match_title(ev_title)

            # Series info (store as sub-dict in event row for transform)
            series = ev.get("series") or []
            series_info = series[0] if series else {}

            event_rows.append({
                "snapshot_ts":    snap_iso,
                "subcategory":    subcategory,
                # Identity
                "event_id":       ev_id,
                "game_id":        str(ev.get("gameId") or ""),
                "title":          ev_title,
                "description":    ev.get("description"),
                "tags":           ev_tags,
                # Series / tournament
                "series_id":      str(series_info.get("id") or ""),
                "series_slug":    series_info.get("slug"),
                "series_title":   series_info.get("title"),
                "series_type":    series_info.get("seriesType"),
                # Parsed match metadata
                "team_a":         parsed["team_a"],
                "team_b":         parsed["team_b"],
                "match_format":   parsed["match_format"],
                "tournament":     parsed["tournament"],
                # Timing
                "start_time":     ev.get("startTime"),
                "end_date":       ev.get("endDate"),
                "event_week":     ev.get("eventWeek"),
                # Live state
                "score":          _parse_score(score_raw),
                "period":         ev.get("period"),
                "live":           bool(ev.get("live")),
                "ended":          bool(ev.get("ended")),
                # Financials
                "volume_usd":     _to_float(ev.get("volume")),
                "volume_24h_usd": _to_float(ev.get("volume24hr")),
                "liquidity_usd":  _to_float(ev.get("liquidity")),
                "open_interest":  _to_float(ev.get("openInterest")),
            })

            ev_vol_24h = _to_float(ev.get("volume24hr"))
            is_match = parsed["team_a"] is not None and parsed["team_b"] is not None
            for m in ev.get("markets") or []:
                q = m.get("question") or ""
                mtype, map_num = _classify_market(q, ev_title, is_match_event=is_match)
                prices = _parse_json_field(m.get("outcomePrices")) or []
                outcomes = _parse_json_field(m.get("outcomes")) or []
                p1 = _to_float(prices[0]) if len(prices) > 0 else None
                p2 = _to_float(prices[1]) if len(prices) > 1 else None
                mkt_vol24 = _to_float(m.get("volume24hr"))

                market_rows.append({
                    "snapshot_ts":          snap_iso,
                    "event_id":             ev_id,
                    "subcategory":          subcategory,
                    # Identity
                    "market_id":            str(m.get("id")),
                    "condition_id":         m.get("conditionId"),
                    "question":             q,
                    "outcomes":             outcomes,
                    # Classification
                    "market_type":          mtype,
                    "map_number":           map_num,
                    # Prices
                    "price_outcome_1":      p1,
                    "price_outcome_2":      p2,
                    "last_trade_price":     _to_float(m.get("lastTradePrice")),
                    "best_bid":             _to_float(m.get("bestBid")),
                    "best_ask":             _to_float(m.get("bestAsk")),
                    "one_day_price_change": _to_float(m.get("oneDayPriceChange")),
                    # Financials (market-level; event fallback for 24h)
                    "volume_usd":           _to_float(m.get("volume")),
                    "volume_24h_usd":       mkt_vol24 if mkt_vol24 is not None else ev_vol_24h,
                    "liquidity_usd":        _to_float(m.get("liquidity")),
                    # Status
                    "active":               bool(m.get("active")),
                    "closed":               bool(m.get("closed")),
                    "end_date":             m.get("endDate"),
                    "created_at_src":       m.get("createdAt"),
                })

    events_df  = pd.DataFrame(event_rows)
    markets_df = pd.DataFrame(market_rows)
    log.info(
        "flattened %d events, %d markets (%d types)",
        len(events_df), len(markets_df),
        markets_df["market_type"].nunique() if not markets_df.empty else 0,
    )
    return {"events": events_df, "markets": markets_df}


# ────────────────────────────────────────────────────────────────────
# S3 writer
# ────────────────────────────────────────────────────────────────────
def s3_key(prefix: str, ts: datetime, table: str) -> str:
    return (
        f"{prefix.rstrip('/')}/"
        f"year={ts.year:04d}/month={ts.month:02d}/day={ts.day:02d}/hour={ts.hour:02d}/"
        f"{table}.parquet"
    )


def write_parquet_to_s3(df: pd.DataFrame, bucket: str, key: str, region: str) -> str:
    buf = io.BytesIO()
    df.to_parquet(buf, engine="pyarrow", compression="snappy", index=False)
    payload = buf.getvalue()
    s3 = boto3.client("s3", region_name=region)
    s3.put_object(Bucket=bucket, Key=key, Body=payload)
    uri = f"s3://{bucket}/{key}"
    log.info("wrote %d rows -> %s (%.1f KB)", len(df), uri, len(payload) / 1024)
    return uri


# ────────────────────────────────────────────────────────────────────
# Entry point
# ────────────────────────────────────────────────────────────────────
def run(snapshot_ts: datetime | None = None) -> dict[str, str]:
    """Extract one snapshot. Returns {'events': s3_uri, 'markets': s3_uri}."""
    s = load_settings()
    if not s.s3_bucket:
        raise RuntimeError("S3_BUCKET env var is not set")
    snapshot_ts = snapshot_ts or datetime.now(timezone.utc).replace(microsecond=0)

    events_by_sub = fetch_all(s.api_base, TARGETS)
    dfs = flatten(events_by_sub, snapshot_ts)

    uris = {}
    for table, df in dfs.items():
        if df.empty:
            raise RuntimeError(f"Empty DataFrame for {table} — aborting")
        key = s3_key(s.s3_raw_prefix, snapshot_ts, table)
        uris[table] = write_parquet_to_s3(df, s.s3_bucket, key, s.aws_region)
    return uris


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    uris = run()
    for k, v in uris.items():
        print(f"{k}: {v}")
