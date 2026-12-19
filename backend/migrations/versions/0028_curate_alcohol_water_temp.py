"""curate alcohol_consumption and underwater_temperature into the metric registry

Revision ID: 0028_curate_alcohol_water_temp
Revises: 0027_timescaledb_telemetry_off
Create Date: 2026-12-19

Both metrics reach real exports as ``qty`` points, so ingest auto-registered
them as ``unknown``/``secondary`` stubs with ``agg_default = 'sum'``. For
``underwater_temperature`` that daily sum is meaningless (a longer swim or
shower reads as warmer water); it is a per-reading value whose daily mean
counts, like ``apple_sleeping_wrist_temperature``. ``alcohol_consumption``
keeps ``sum`` (a daily intake) and gets a real category. Same idempotent
upsert as 0025: it overwrites the stubs (clearing ``auto_registered``) and
leaves other auto-registered stubs untouched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import insert as pg_insert

revision: str = "0028_curate_alcohol_water_temp"
down_revision: str | None = "0027_timescaledb_telemetry_off"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_METRICS = ("alcohol_consumption", "underwater_temperature")

_registry = sa.table(
    "metric_registry",
    sa.column("metric", sa.Text),
    sa.column("display_name", sa.Text),
    sa.column("unit_canonical", sa.Text),
    sa.column("agg_default", sa.String),
    sa.column("category", sa.String),
    sa.column("tier", sa.String),
    sa.column("auto_registered", sa.Boolean),
)


def upgrade() -> None:
    from app.registry import METRIC_REGISTRY

    for metric in _METRICS:
        spec = METRIC_REGISTRY[metric]
        values = {
            "display_name": spec["display_name"],
            "unit_canonical": spec["unit_canonical"],
            "agg_default": spec["agg_default"],
            "category": spec["category"],
            "tier": spec["tier"],
            "auto_registered": False,
        }
        stmt = (
            pg_insert(_registry)
            .values(metric=metric, **values)
            .on_conflict_do_update(index_elements=["metric"], set_=values)
        )
        op.get_bind().execute(stmt)


def downgrade() -> None:
    # Metadata reconciliation only — no structural change to roll back.
    pass
