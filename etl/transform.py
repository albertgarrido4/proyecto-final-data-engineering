"""Phase 3 (v2): S3 raw parquets → Supabase DWH (4 tables).

Load order (respects FK constraints):
  1. dim_series
  2. dim_event
  3. dim_market
  4. fact_event_snapshot
  5. fact_market_snapshot
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────
# S3 read
# ────────────────────────────────────────────────────────────────────
def _s3_uri(snapshot_ts: datetime, table: str) -> str:
    bucket = os.environ["S3_BUCKET"]
    prefix = os.environ.get("S3_RAW_PREFIX", "raw").rstrip("/")
    return (
        f"s3://{bucket}/{prefix}/"
        f"year={snapshot_ts.year:04d}/month={snapshot_ts.month:02d}/"
        f"day={snapshot_ts.day:02d}/hour={snapshot_ts.hour:02d}/{table}.parquet"
    )


def _read(uri: str) -> pd.DataFrame:
    return pd.read_parquet(uri, storage_options={
        "key": os.environ["AWS_ACCESS_KEY_ID"],
        "secret": os.environ["AWS_SECRET_ACCESS_KEY"],
    })


# ────────────────────────────────────────────────────────────────────
# Helpers
# ────────────────────────────────────────────────────────────────────
def _nan(v: Any) -> Any:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    return v


def _ts(v: Any) -> datetime | None:
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, pd.Timestamp):
        return v.to_pydatetime()
    return v


def _lst(v: Any) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return [x for x in v if x is not None]
    try:
        return list(v)
    except TypeError:
        return []


def _int(v: Any) -> int | None:
    n = _nan(v)
    if n is None:
        return None
    try:
        return int(n)
    except (ValueError, TypeError):
        return None


# ────────────────────────────────────────────────────────────────────
# SQL statements
# ────────────────────────────────────────────────────────────────────
SQL_SERIES = """
INSERT INTO polymarket.dim_series
    (series_id, slug, title, game, series_type)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (series_id) DO UPDATE SET
    title = EXCLUDED.title,
    game  = EXCLUDED.game;
"""

SQL_EVENT = """
INSERT INTO polymarket.dim_event
    (event_id, series_id, game_id, title, description, subcategory, tags,
     team_a, team_b, match_format, tournament,
     start_time, end_date, event_week,
     first_seen_at, last_seen_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
ON CONFLICT (event_id) DO UPDATE SET
    title        = EXCLUDED.title,
    team_a       = EXCLUDED.team_a,
    team_b       = EXCLUDED.team_b,
    match_format = EXCLUDED.match_format,
    tournament   = EXCLUDED.tournament,
    tags         = EXCLUDED.tags,
    last_seen_at = NOW();
"""

SQL_MARKET = """
INSERT INTO polymarket.dim_market
    (market_id, event_id, condition_id, question, market_type, map_number,
     outcomes, end_date, created_at_src)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (market_id) DO UPDATE SET
    condition_id = COALESCE(polymarket.dim_market.condition_id, EXCLUDED.condition_id),
    question     = EXCLUDED.question,
    market_type  = EXCLUDED.market_type,
    map_number   = EXCLUDED.map_number,
    outcomes     = EXCLUDED.outcomes;
"""

SQL_EVENT_SNAP = """
INSERT INTO polymarket.fact_event_snapshot
    (event_id, snapshot_ts, score, period, live, ended,
     volume_usd, volume_24h_usd, liquidity_usd, open_interest, extracted_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (event_id, snapshot_ts) DO NOTHING;
"""

SQL_MKT_SNAP = """
INSERT INTO polymarket.fact_market_snapshot
    (market_id, snapshot_ts,
     price_outcome_1, price_outcome_2,
     last_trade_price, best_bid, best_ask, one_day_price_change,
     volume_usd, volume_24h_usd, liquidity_usd,
     active, closed, extracted_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (market_id, snapshot_ts) DO NOTHING;
"""


# ────────────────────────────────────────────────────────────────────
# Row builders
# ────────────────────────────────────────────────────────────────────
def _series_rows(ev_df: pd.DataFrame) -> list[tuple]:
    seen = set()
    rows = []
    for r in ev_df.itertuples(index=False):
        sid = _nan(r.series_id)
        if not sid or sid in seen:
            continue
        seen.add(sid)
        rows.append((
            sid,
            _nan(r.series_slug),
            _nan(r.series_title),
            _nan(r.subcategory),
            _nan(r.series_type),
        ))
    return rows


def _event_rows(ev_df: pd.DataFrame) -> list[tuple]:
    seen = set()
    rows = []
    for r in ev_df.itertuples(index=False):
        eid = r.event_id
        if eid in seen:
            continue
        seen.add(eid)
        sid = _nan(r.series_id) or None
        rows.append((
            eid,
            sid if sid else None,
            _nan(r.game_id) or None,
            _nan(r.title),
            _nan(r.description),
            _nan(r.subcategory),
            _lst(r.tags),
            _nan(r.team_a),
            _nan(r.team_b),
            _nan(r.match_format),
            _nan(r.tournament),
            _ts(pd.to_datetime(r.start_time, utc=True, errors="coerce")),
            _ts(pd.to_datetime(r.end_date,   utc=True, errors="coerce")),
            _int(r.event_week),
        ))
    return rows


def _market_rows(mkt_df: pd.DataFrame) -> list[tuple]:
    seen = set()
    rows = []
    for r in mkt_df.itertuples(index=False):
        mid = r.market_id
        if mid in seen:
            continue
        seen.add(mid)
        rows.append((
            mid,
            r.event_id,
            _nan(getattr(r, "condition_id", None)),
            _nan(r.question),
            _nan(r.market_type),
            _int(getattr(r, "map_number", None)),
            Jsonb(_lst(r.outcomes)),
            _ts(pd.to_datetime(r.end_date, utc=True, errors="coerce")),
            _ts(pd.to_datetime(r.created_at_src, utc=True, errors="coerce")),
        ))
    return rows


def _event_snap_rows(ev_df: pd.DataFrame, extracted_at: datetime) -> list[tuple]:
    rows = []
    for r in ev_df.itertuples(index=False):
        snap_ts = _ts(pd.to_datetime(r.snapshot_ts, utc=True, errors="coerce"))
        rows.append((
            r.event_id,
            snap_ts,
            _nan(r.score),
            _nan(r.period),
            bool(r.live),
            bool(r.ended),
            _nan(r.volume_usd),
            _nan(r.volume_24h_usd),
            _nan(r.liquidity_usd),
            _nan(r.open_interest),
            extracted_at,
        ))
    return rows


def _mkt_snap_rows(mkt_df: pd.DataFrame, extracted_at: datetime) -> list[tuple]:
    rows = []
    for r in mkt_df.itertuples(index=False):
        snap_ts = _ts(pd.to_datetime(r.snapshot_ts, utc=True, errors="coerce"))
        rows.append((
            r.market_id,
            snap_ts,
            _nan(r.price_outcome_1),
            _nan(r.price_outcome_2),
            _nan(r.last_trade_price),
            _nan(r.best_bid),
            _nan(r.best_ask),
            _nan(r.one_day_price_change),
            _nan(r.volume_usd),
            _nan(r.volume_24h_usd),
            _nan(r.liquidity_usd),
            bool(r.active),
            bool(r.closed),
            extracted_at,
        ))
    return rows


# ────────────────────────────────────────────────────────────────────
# Entry point
# ────────────────────────────────────────────────────────────────────
def run(snapshot_ts: datetime) -> dict:
    extracted_at = datetime.now(timezone.utc).replace(microsecond=0)
    ev_uri  = _s3_uri(snapshot_ts, "events")
    mkt_uri = _s3_uri(snapshot_ts, "markets")
    log.info("transform: reading events  -> %s", ev_uri)
    log.info("transform: reading markets -> %s", mkt_uri)

    ev_df  = _read(ev_uri)
    mkt_df = _read(mkt_uri)

    # Clean timestamps
    ev_df["snapshot_ts"]  = pd.to_datetime(ev_df["snapshot_ts"],  utc=True, errors="coerce")
    mkt_df["snapshot_ts"] = pd.to_datetime(mkt_df["snapshot_ts"], utc=True, errors="coerce")

    series_rows    = _series_rows(ev_df)
    event_rows     = _event_rows(ev_df)
    market_rows    = _market_rows(mkt_df)
    ev_snap_rows   = _event_snap_rows(ev_df, extracted_at)
    mkt_snap_rows  = _mkt_snap_rows(mkt_df, extracted_at)

    log.info("loading: %d series, %d events, %d markets, %d event-snaps, %d market-snaps",
             len(series_rows), len(event_rows), len(market_rows),
             len(ev_snap_rows), len(mkt_snap_rows))

    db_url = os.environ["SUPABASE_DB_URL"]
    # prepare_threshold=None disables server-side prepared statements, required
    # for compatibility with pgbouncer in transaction-pooling mode (Supabase pooler)
    with psycopg.connect(db_url, prepare_threshold=None) as conn:
        with conn.cursor() as cur:
            if series_rows:
                cur.executemany(SQL_SERIES, series_rows)
            cur.executemany(SQL_EVENT, event_rows)
            cur.executemany(SQL_MARKET, market_rows)
            cur.executemany(SQL_EVENT_SNAP, ev_snap_rows)
            cur.executemany(SQL_MKT_SNAP, mkt_snap_rows)
        conn.commit()

    log.info("commit OK")
    return {
        "series": len(series_rows),
        "events": len(event_rows),
        "markets": len(market_rows),
        "event_snapshots": len(ev_snap_rows),
        "market_snapshots": len(mkt_snap_rows),
    }


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(override=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from datetime import timezone
    ts = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    print(run(ts))
