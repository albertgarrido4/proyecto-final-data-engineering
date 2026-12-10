# Polymarket Esports Agent

An AI agent that answers natural language questions about Counter-Strike 2 and League of Legends prediction markets on [Polymarket](https://polymarket.com). It writes its own SQL against a data warehouse, which an Airflow pipeline updates every hour.

You can ask things like:

- Which market's odds moved the most in the last 24 hours?
- Which CS2 matches are live right now?
- How do the T1 vs Gen.G odds compare with their head-to-head record?

## How it works

```mermaid
flowchart LR
    API[Polymarket API] -->|hourly extract| S3[(AWS S3<br/>Parquet)]
    S3 -->|transform and load| DWH[(Supabase<br/>PostgreSQL)]
    DWH --> Agent[LangGraph agent<br/>Claude]
    Live[Polymarket live API] --> Agent
    LoL[LoL Esports API] --> Agent
    Agent --> UI[Streamlit chat]
```

1. **Extract:** an Airflow DAG takes an hourly snapshot of active CS2 and LoL events and markets, and stores it in S3 as partitioned Parquet files. It also parses teams, match format and tournament, and classifies each market by type.
2. **Transform:** a second DAG waits for the snapshot with an `S3KeySensor`, then loads it into the warehouse.
3. **Ask:** a ReAct agent picks the right tools, queries the data and answers in plain language. The chat shows every tool call, including the SQL it ran.

## Agent tools

| Tool | What it does |
|---|---|
| `query_warehouse` | Runs SQL queries against the warehouse |
| `polymarket_live` | Gets the current state of a market directly from Polymarket |
| `lolesports_info` | Gets LoL schedules, standings and head-to-head results |

## Data model

The warehouse keeps hourly history, so the agent can answer questions about trends as well as current odds.

| Table or view | Contents |
|---|---|
| `dim_series` | Tournaments and competitions |
| `dim_event` | Matches and tournament-level events |
| `dim_market` | Individual markets, classified by type |
| `fact_event_snapshot` | Hourly score, live status, volume and liquidity per event |
| `fact_market_snapshot` | Hourly prices, volume and liquidity per market |
| `v_market_latest` | Latest snapshot of each market |
| `v_active_matches` | Live and upcoming matches with their odds |

## Design decisions

- **Raw data is kept in S3.** The warehouse can be rebuilt from the snapshots without calling the API again.
- **Loads can be repeated safely.** Dimensions are upserted, and facts are unique per snapshot, so retrying a run doesn't create duplicates.
- **Agent queries are restricted.** The tool only accepts queries that start with `SELECT` or `WITH`, blocks write keywords, returns at most 100 rows and times out after 15 seconds.
- **Extraction and transformation are separate DAGs.** Each one can fail and retry on its own.

## Tech stack

- **Agent:** LangGraph, LangChain, Claude
- **Pipeline:** Python, Apache Airflow, pandas
- **Storage:** AWS S3, Supabase (PostgreSQL)
- **Interface:** Streamlit
- **Tooling:** Docker Compose, uv

## Getting started

You need Python 3.11, [uv](https://docs.astral.sh/uv/), Docker, `psql`, an S3 bucket, a Supabase project and an Anthropic API key.

### 1. Install

```bash
git clone https://github.com/albertgarrido4/polymarket-esports-agent.git
cd polymarket-esports-agent
uv sync
```

### 2. Configure

Create a `.env` file in the project root:

```env
ANTHROPIC_API_KEY=
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
AWS_DEFAULT_REGION=eu-west-1
S3_BUCKET=
SUPABASE_DB_URL=postgresql://user:password@host:5432/postgres
```

Optional: `S3_RAW_PREFIX` (default `raw`) and `ANTHROPIC_MODEL` (default `claude-sonnet-4-6`).

### 3. Create the warehouse

```bash
psql "postgresql://user:password@host:5432/postgres" -f infra/schema.sql
```

You can also paste `infra/schema.sql` into the Supabase SQL editor.

### 4. Load data

Run the pipeline once, with both commands in the same hour:

```bash
uv run python -m etl.extract
uv run python -m etl.transform
```

Or run it every hour with Airflow:

```bash
docker compose up -d
```

Open `http://localhost:8080` (user `airflow`, password `airflow`) and enable both DAGs. These credentials are for local use only.

### 5. Start the chat

```bash
uv run streamlit run app.py
```

To inspect the agent in LangGraph Studio, run `uv run langgraph dev`.

## Project structure

```
agent/    LangGraph agent, system prompt and tools
dags/     Airflow DAGs
etl/      Extraction and transformation logic
infra/    Warehouse schema
app.py    Streamlit chat
```

## Limitations and next steps

- Connect the agent through a read-only database role, so write protection doesn't depend on query filtering alone.
- Add automated tests and an evaluation set for the generated SQL.
- Add CS2 results and standings, which are currently only available for LoL.

## Disclaimer

Built as the final data engineering project of a Master's in Artificial Intelligence and Big Data. It is for informational purposes only and is not financial or betting advice. Not affiliated with Polymarket or Riot Games.
