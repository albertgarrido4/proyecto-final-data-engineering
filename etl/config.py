"""Central configuration for extraction + transformation.

Polymarket exposes esports markets via the Gamma API. We filter to CS2 and
League of Legends using tag slugs. Slugs are confirmed in Phase 1 by hitting
GET /tags and adjusted here if they differ.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class EsportsTarget:
    """One esports vertical we track."""
    subcategory: str        # short code stored in dim_market.subcategory
    tag_slugs: tuple[str, ...]  # candidate slugs Polymarket may use
    keywords: tuple[str, ...]   # fallback fuzzy match on question text


CS2 = EsportsTarget(
    # Confirmed 2026-05-05: 385 active events under this slug.
    # Old tag "csgo" (id 100635) exists but returns 0 events via /events endpoint.
    # Primary slug: counter-strike-2 | secondary: cs2
    subcategory="cs2",
    tag_slugs=("counter-strike-2", "cs2"),
    keywords=("cs2", "counter-strike", "counter strike", "csgo"),
)

LOL = EsportsTarget(
    # Confirmed 2026-05-05: 166 active events under this slug.
    # Secondary slug "lol" only returns 15 (subset); league-of-legends is canonical.
    subcategory="league-of-legends",
    tag_slugs=("league-of-legends", "lol"),
    keywords=("league of legends", "lol ", "worlds", " lec ", " lck ", " lpl "),
)

TARGETS: tuple[EsportsTarget, ...] = (CS2, LOL)


@dataclass(frozen=True)
class Settings:
    api_base: str = field(default_factory=lambda: os.getenv(
        "POLYMARKET_API_BASE", "https://gamma-api.polymarket.com"
    ))
    s3_bucket: str = field(default_factory=lambda: os.getenv("S3_BUCKET", ""))
    s3_raw_prefix: str = field(default_factory=lambda: os.getenv("S3_RAW_PREFIX", "raw"))
    aws_region: str = field(default_factory=lambda: os.getenv("AWS_DEFAULT_REGION", "eu-west-1"))
    db_url: str = field(default_factory=lambda: os.getenv("SUPABASE_DB_URL", ""))


def load_settings() -> Settings:
    return Settings()
