"""DAG: wait for raw S3 parquet, then transform → Data Warehouse.

Decoupled from the extract DAG via S3KeySensor. Both DAGs run @hourly
on the same schedule; this one polls until the matching partition's
parquet exists, then runs the transform.

Sensor key (Jinja-templated to the run's data_interval_start):
  {S3_RAW_PREFIX}/year=YYYY/month=MM/day=DD/hour=HH/snapshot.parquet
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.providers.amazon.aws.sensors.s3 import S3KeySensor

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from etl.transform import run as transform_run  # noqa: E402

S3_BUCKET = os.environ["S3_BUCKET"]
S3_RAW_PREFIX = os.environ.get("S3_RAW_PREFIX", "raw").rstrip("/")

# Templated key pointing at the run's hourly partition
TEMPLATED_KEY = (
    f"{S3_RAW_PREFIX}/"
    "year={{ data_interval_start.strftime('%Y') }}/"
    "month={{ data_interval_start.strftime('%m') }}/"
    "day={{ data_interval_start.strftime('%d') }}/"
    "hour={{ data_interval_start.strftime('%H') }}/"
    "events.parquet"
)


def _transform(**ctx) -> dict:
    return transform_run(snapshot_ts=ctx["data_interval_start"])


default_args = {
    "owner": "albert_garrido",
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="polymarket_transform",
    description="Wait for hourly raw parquet, then load into Supabase DWH",
    start_date=datetime(2026, 5, 5),
    schedule="@hourly",
    catchup=False,
    max_active_runs=1,
    default_args=default_args,
    tags=["polymarket", "transform", "esports"],
) as dag:
    wait_for_raw = S3KeySensor(
        task_id="wait_for_raw_snapshot",
        bucket_name=S3_BUCKET,
        bucket_key=TEMPLATED_KEY,
        aws_conn_id="aws_default",
        poke_interval=60,           # check every minute
        timeout=60 * 60 * 2,        # give up after 2 hours
        mode="reschedule",          # free the worker slot between pokes
        soft_fail=False,
    )

    transform_to_dwh = PythonOperator(
        task_id="transform_to_dwh",
        python_callable=_transform,
    )

    wait_for_raw >> transform_to_dwh
