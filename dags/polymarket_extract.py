"""DAG: hourly Polymarket → S3 raw extraction.

Calls etl.extract.run() with the DAG run's data_interval_start as the
snapshot timestamp, so the parquet lands in the partition that the
transform DAG's S3KeySensor is watching.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

# Make /opt/airflow/etl importable inside the worker
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.extract import run as extract_run  # noqa: E402


def _extract_to_s3(**ctx) -> dict[str, str]:
    """Returns {'events': s3_uri, 'markets': s3_uri}."""
    snapshot_ts = ctx["data_interval_start"]
    return extract_run(snapshot_ts=snapshot_ts)


default_args = {
    "owner": "albert_garrido",
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="polymarket_extract",
    description="Hourly snapshot of CS2 + LoL active markets to S3",
    start_date=datetime(2026, 5, 5),
    schedule="@hourly",
    catchup=False,
    max_active_runs=1,
    default_args=default_args,
    tags=["polymarket", "extract", "esports"],
) as dag:
    PythonOperator(
        task_id="extract_to_s3",
        python_callable=_extract_to_s3,
    )
