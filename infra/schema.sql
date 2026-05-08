-- =====================================================================
-- Data Warehouse schema v2 — Polymarket Esports (CS2 + LoL)
-- Normalized into 4 dimensions + 2 fact tables.
-- =====================================================================

CREATE SCHEMA IF NOT EXISTS polymarket;
SET search_path TO polymarket, public;

-- ─── 1. dim_series — tournament / competition ─────────────────────
-- One row per competition series (e.g. LCK, PGL Astana, IEM Cologne)
CREATE TABLE IF NOT EXISTS dim_series (
    series_id     TEXT PRIMARY KEY,
    slug          TEXT,
    title         TEXT,
    game          TEXT,          -- 'cs2' | 'league-of-legends'
    series_type   TEXT,          -- 'single', 'weekly', etc.
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─── 2. dim_event — one row per match / event ─────────────────────
CREATE TABLE IF NOT EXISTS dim_event (
    event_id      TEXT PRIMARY KEY,
    series_id     TEXT REFERENCES dim_series(series_id),
    game_id       TEXT,          -- Polymarket's internal game/match ID
    title         TEXT NOT NULL,
    description   TEXT,
    subcategory   TEXT,          -- 'cs2' | 'league-of-legends'
    tags          TEXT[],
    -- Match metadata
    team_a        TEXT,          -- parsed from "TEAM_A vs TEAM_B" title
    team_b        TEXT,
    match_format  TEXT,          -- 'Bo1' | 'Bo3' | 'Bo5'
    tournament    TEXT,          -- competition name parsed from title
    -- Timing
    start_time    TIMESTAMPTZ,
    end_date      TIMESTAMPTZ,
    event_week    INT,
    -- Lifecycle
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_dim_event_subcategory ON dim_event(subcategory);
CREATE INDEX IF NOT EXISTS idx_dim_event_start_time  ON dim_event(start_time);
CREATE INDEX IF NOT EXISTS idx_dim_event_series      ON dim_event(series_id);

-- ─── 3. dim_market — one row per betting market ───────────────────
CREATE TABLE IF NOT EXISTS dim_market (
    market_id     TEXT PRIMARY KEY,
    event_id      TEXT REFERENCES dim_event(event_id),
    condition_id  TEXT,          -- on-chain condition id (Polymarket CTF)
    question      TEXT NOT NULL,
    -- Market classification
    market_type   TEXT,          -- see values below
    map_number    INT,           -- 1/2/3 for map-specific markets, NULL otherwise
    outcomes      JSONB,         -- ["Team A","Team B"] or ["Yes","No"] etc.
    -- Timing
    end_date      TIMESTAMPTZ,
    created_at_src TIMESTAMPTZ,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- market_type values:
--   'match_winner'   – who wins the whole match (BO3/BO5)
--   'map_winner'     – who wins a specific map
--   'total_maps'     – over/under on number of maps played
--   'map_handicap'   – map handicap (team -1.5)
--   'first_blood'    – first blood in a game (LoL)
--   'objective_prop' – baron/dragon/inhibitor (LoL)
--   'kills_prop'     – quadra/penta/total kills
--   'odd_even_prop'  – odd/even kills or rounds
--   'tournament_winner' – who wins the whole tournament
--   'qualification'  – will TEAM qualify to TOURNAMENT
--   'player_career'  – will player retire/sign/join
--   'meta_market'    – Valve/Riot decisions (map pool, patches)
--   'other'          – anything not matching the above

CREATE INDEX IF NOT EXISTS idx_dim_market_event    ON dim_market(event_id);
CREATE INDEX IF NOT EXISTS idx_dim_market_type     ON dim_market(market_type);

-- ─── 4. fact_event_snapshot — event-level hourly metrics ──────────
CREATE TABLE IF NOT EXISTS fact_event_snapshot (
    snapshot_id    BIGSERIAL PRIMARY KEY,
    event_id       TEXT NOT NULL REFERENCES dim_event(event_id),
    snapshot_ts    TIMESTAMPTZ NOT NULL,
    -- Live match state
    score          TEXT,         -- e.g. "2-1" (maps won), NULL if not started
    period         TEXT,         -- e.g. "3/3" (current map/game)
    live           BOOLEAN,
    ended          BOOLEAN,
    -- Aggregate financials (across all markets in this event)
    volume_usd     NUMERIC(18,2),
    volume_24h_usd NUMERIC(18,2),
    liquidity_usd  NUMERIC(18,2),
    open_interest  NUMERIC(18,2),  -- available at event level
    extracted_at   TIMESTAMPTZ NOT NULL,
    UNIQUE (event_id, snapshot_ts)
);

CREATE INDEX IF NOT EXISTS idx_fact_event_id   ON fact_event_snapshot(event_id);
CREATE INDEX IF NOT EXISTS idx_fact_event_ts   ON fact_event_snapshot(snapshot_ts DESC);

-- ─── 5. fact_market_snapshot — per-market hourly price snapshot ───
CREATE TABLE IF NOT EXISTS fact_market_snapshot (
    snapshot_id        BIGSERIAL PRIMARY KEY,
    market_id          TEXT NOT NULL REFERENCES dim_market(market_id),
    snapshot_ts        TIMESTAMPTZ NOT NULL,
    -- Prices (outcome_1 = team_a / "Yes"; outcome_2 = team_b / "No")
    price_outcome_1    NUMERIC(8,6),
    price_outcome_2    NUMERIC(8,6),
    last_trade_price   NUMERIC(8,6),
    best_bid           NUMERIC(8,6),
    best_ask           NUMERIC(8,6),
    one_day_price_change NUMERIC(8,6),
    -- Financials
    volume_usd         NUMERIC(18,2),
    volume_24h_usd     NUMERIC(18,2),
    liquidity_usd      NUMERIC(18,2),
    -- Status
    active             BOOLEAN,
    closed             BOOLEAN,
    extracted_at       TIMESTAMPTZ NOT NULL,
    UNIQUE (market_id, snapshot_ts)
);

CREATE INDEX IF NOT EXISTS idx_fact_mkt_id  ON fact_market_snapshot(market_id);
CREATE INDEX IF NOT EXISTS idx_fact_mkt_ts  ON fact_market_snapshot(snapshot_ts DESC);
CREATE INDEX IF NOT EXISTS idx_fact_mkt_id_ts ON fact_market_snapshot(market_id, snapshot_ts DESC);

-- ─── Convenience views ────────────────────────────────────────────

-- Latest snapshot per market with full context
CREATE OR REPLACE VIEW v_market_latest AS
SELECT DISTINCT ON (f.market_id)
    f.market_id,
    m.question,
    m.market_type,
    m.map_number,
    m.outcomes,
    e.subcategory,
    e.title        AS event_title,
    e.team_a,
    e.team_b,
    e.match_format,
    e.tournament,
    e.start_time,
    s.title        AS series_title,
    f.snapshot_ts,
    f.price_outcome_1,
    f.price_outcome_2,
    f.volume_24h_usd,
    f.liquidity_usd,
    f.active,
    f.closed
FROM fact_market_snapshot f
JOIN dim_market m   USING (market_id)
JOIN dim_event  e   ON e.event_id = m.event_id
LEFT JOIN dim_series s ON s.series_id = e.series_id
ORDER BY f.market_id, f.snapshot_ts DESC;

-- Active matches with live state and top-level odds
CREATE OR REPLACE VIEW v_active_matches AS
SELECT DISTINCT ON (es.event_id)
    e.event_id,
    e.subcategory,
    e.team_a,
    e.team_b,
    e.match_format,
    e.tournament,
    s.title        AS series_title,
    e.start_time,
    es.score,
    es.period,
    es.live,
    es.ended,
    es.volume_usd,
    es.volume_24h_usd,
    es.open_interest,
    -- Match winner odds
    mw.price_outcome_1   AS odds_team_a,
    mw.price_outcome_2   AS odds_team_b
FROM fact_event_snapshot es
JOIN dim_event  e   USING (event_id)
LEFT JOIN dim_series s ON s.series_id = e.series_id
LEFT JOIN LATERAL (
    SELECT f.price_outcome_1, f.price_outcome_2
    FROM fact_market_snapshot f
    JOIN dim_market m USING (market_id)
    WHERE m.event_id = es.event_id
      AND m.market_type = 'match_winner'
      AND f.snapshot_ts = es.snapshot_ts
    LIMIT 1
) mw ON true
WHERE es.ended = false OR es.ended IS NULL
ORDER BY es.event_id, es.snapshot_ts DESC;
