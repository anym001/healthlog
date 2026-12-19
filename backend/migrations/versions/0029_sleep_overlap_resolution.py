"""sleep_sessions: from_segments flag + collapse overlapping same-source sessions.

The ``(sleep_end, source)`` key (0011) collapses re-captures that share an
awakening, but not a night that a later sync re-sends *ending later*: with HAE's
*Date range: Default* the previous day is re-sent on every run, so a night still
in progress (or not yet fully written to HealthKit) at one sync arrives again,
complete, at the next, and both rows were kept (#157). An aggregated summary can
also grow by a nap taken hours later, since HAE folds the whole day into one row.

``store_sleep`` now resolves same-source sessions whose windows overlap (see
``app.ingest.resolve_sleep_overlaps``). This migration:

1. adds ``from_segments`` (rows folded from per-stage segments have an exact
   window and win an overlap against an aggregated summary). Existing rows can't
   be told apart and stay ``false``.
2. collapses the overlaps already stored, with the same greedy rule: per source,
   the row with the most total sleep is kept and every row overlapping a kept one
   is deleted. A separate nap does not overlap its night and stays.

Data integrity: only rows overlapping a kept, fuller row of the same source go.
The raw payloads remain in ``raw_ingest``, and ``healthlog rederive-sleep``
replays them through the same rule.

Revision ID: 0029_sleep_overlap_resolution
Revises: 0028_curate_alcohol_water_temp
Create Date: 2026-12-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029_sleep_overlap_resolution"
down_revision: str | None = "0028_curate_alcohol_water_temp"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _losers(rows) -> list[int]:
    """Ids of rows overlapping a fuller kept row of the same source (greedy,
    mirroring ``app.ingest.resolve_sleep_overlaps`` for rows that all lack
    ``from_segments``; a tie keeps the earlier-stored row)."""
    ranked = sorted(rows, key=lambda r: (-(r.total_sleep_h if r.total_sleep_h is not None else -1.0), r.id))
    kept: dict[str, list] = {}
    losers: list[int] = []
    for r in ranked:
        taken = kept.setdefault(r.source or "", [])
        if any(r.sleep_start < k.sleep_end and k.sleep_start < r.sleep_end for k in taken):
            losers.append(r.id)
        else:
            taken.append(r)
    return losers


def upgrade() -> None:
    op.add_column(
        "sleep_sessions",
        sa.Column("from_segments", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, source, sleep_start, sleep_end, total_sleep_h FROM sleep_sessions "
            "WHERE sleep_start IS NOT NULL AND sleep_end IS NOT NULL"
        )
    ).all()
    losers = _losers(rows)
    if losers:
        bind.execute(sa.text("DELETE FROM sleep_sessions WHERE id = ANY(:ids)"), {"ids": losers})


def downgrade() -> None:
    # The collapsed rows are not restored (they were overlapping duplicates); the
    # raw archive still holds them.
    op.drop_column("sleep_sessions", "from_segments")
