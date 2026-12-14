# app/services/futgg_scanner.py
"""
The evaluation pass: segmented candidate selection -> trend-aware
evaluation -> persisted recommendation snapshots + one current-state row per
successfully evaluated card.

This is what closes the loop between the pieces. Each pass:

  1. Selects candidates across all liquidity segments, so the long tail
     is evaluated rather than being crowded out by the same few hundred
     high-volume cards winning the ordering every time.
  2. Batch-fetches raw sales for the whole candidate set in one query,
     so the trend layer gets real per-sale rows without N+1 round trips.
  3. Evaluates each card with its sales series attached.
  4. Freezes actionable/watch calls as immutable recommendation snapshots,
     which is what the outcome grader later grades.
  5. Upserts EVERY successful evaluation into futgg_current_intelligence,
     so bulk/current-state consumers can read HOLD/SELL/AVOID/
     INSUFFICIENT_DATA as well as actionable calls without polluting the
     historical Track Record corpus.

Metrics are collected per pass and per segment, because "is the long tail
actually being evaluated" is a question that needs an answer in
production, not an assumption in a docstring.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.services.futgg_candidate_segments import MAX_TOTAL_CANDIDATES, segment_summary
from app.services.futgg_current_intelligence_store import upsert_many as upsert_current_intelligence
from app.services.futgg_intelligence import evaluate_card
from app.services.futgg_recommendation_store import record_many

log = logging.getLogger("futgg_scanner")

#: How many cards run_scan() evaluates between yield points - see the
#: comment where this is used, in the main evaluation loop below.
SCAN_YIELD_EVERY = 50


@dataclass
class SegmentMetrics:
    name: str
    candidates: int = 0
    evaluated: int = 0
    recommendations: int = 0
    buy_signals: int = 0
    watch_signals: int = 0
    blocked_by_trend: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ScanMetrics:
    started_at: datetime
    duration_seconds: float = 0.0
    unique_cards_evaluated: int = 0
    total_player_pool: int = 0
    pool_coverage_pct: Optional[float] = None
    recommendations_written: int = 0
    current_state_written: int = 0
    segments: List[SegmentMetrics] = field(default_factory=list)
    # Why the cards that produced nothing produced nothing. A pass that
    # writes zero recommendations is not self-explaining otherwise, and
    # the difference between "no edges in the market today" and "a gate
    # is misconfigured and rejecting the entire catalogue" is the whole
    # question. Production spent hours logging
    # `evaluated=1344 ... recommendations=0` with no way to tell which,
    # and answering it took a forensic pass over raw logs; these counts
    # answer it in one line.
    blocking_reason_counts: Dict[str, int] = field(default_factory=dict)
    # How the BIN-history fallback (app/services/futgg_bin_valuation.py)
    # resolved for every card evaluated - the six BIN_* rejection reasons
    # (insufficient buckets/span, stale current BIN, excessive volatility,
    # insufficient ROI/profit) already land in blocking_reason_counts above
    # via the same ci.blocking_codes mechanism every other gate uses; this
    # dict adds the one bucket that mechanism cannot express, because a
    # successful sales-confirmed result is not "blocked" by anything -
    # "completed_sales" (existing completed-sales evidence took precedence,
    # the fallback was never even attempted) vs "bin_history" (the
    # fallback qualified and was actually used). Together the two dicts
    # answer every one of the seven rejection/precedence buckets this
    # metric was added to make visible.
    valuation_path_counts: Dict[str, int] = field(default_factory=dict)
    # Age of the materialized view the whole pass reads from. The
    # refresher (market_data_provider.refresher_loop) is watermark-gated
    # and silent when it declines to refresh, so a stalled snapshot
    # presents as a scan that keeps evaluating the same frozen rows and
    # looks, from here, exactly like a quiet market.
    snapshot_age_minutes: Optional[float] = None
    # The actual card_ids behind buy_signals_total, not just the count -
    # so a specific card that briefly qualified can be checked against
    # what /api/v2/opportunities (or the Discord feed) returns a few
    # minutes later, instead of only knowing "a buy signal existed
    # somewhere" with no way to trace which one.
    buy_signal_card_ids: List[int] = field(default_factory=list)

    @property
    def buy_signals_total(self) -> int:
        """Sum of the per-segment buy/strong_buy counts.

        recommendations_written persists buy+strong_buy+watch together,
        so it answers "how many historical rows got frozen", not "how
        many are actually opportunities" - that's this. current_state_written
        is separate again: that is every successful evaluation, including
        avoid/hold/sell/insufficient_data.
        """
        return sum(s.buy_signals for s in self.segments)

    @property
    def watch_signals_total(self) -> int:
        return sum(s.watch_signals for s in self.segments)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at.isoformat(),
            "duration_seconds": round(self.duration_seconds, 2),
            "unique_cards_evaluated": self.unique_cards_evaluated,
            "total_player_pool": self.total_player_pool,
            "pool_coverage_pct": self.pool_coverage_pct,
            "recommendations_written": self.recommendations_written,
            "current_state_written": self.current_state_written,
            "buy_signals_total": self.buy_signals_total,
            "buy_signal_card_ids": list(self.buy_signal_card_ids),
            "watch_signals_total": self.watch_signals_total,
            "blocking_reason_counts": dict(self.blocking_reason_counts),
            "valuation_path_counts": dict(self.valuation_path_counts),
            "snapshot_age_minutes": self.snapshot_age_minutes,
            "segments": [s.as_dict() for s in self.segments],
        }


async def run_scan(provider, pool, *, persist: bool = True) -> ScanMetrics:
    """Run one full evaluation pass.

    `persist=False` runs the whole pipeline without writing either historical
    recommendations or mutable current state - used by diagnostics/staging so
    an inspection cannot move production state.
    """
    started = time.monotonic()
    metrics = ScanMetrics(started_at=datetime.now(timezone.utc))

    pc = getattr(provider, "platform", "ps5") == "pc"
    by_segment = await provider.select_candidates_by_segment(exclude_recently_evaluated=not pc)

    # De-duplicate across segments, remembering which segment first
    # surfaced each card so per-segment attribution stays meaningful.
    seen: Dict[int, str] = {}
    unique_rows: Dict[int, Dict[str, Any]] = {}
    segment_metrics: Dict[str, SegmentMetrics] = {}

    for segment_name, rows in by_segment.items():
        sm = SegmentMetrics(name=segment_name, candidates=len(rows))
        segment_metrics[segment_name] = sm
        for row in rows:
            card_id = int(row["source_card_id"])
            if card_id not in seen and len(unique_rows) < MAX_TOTAL_CANDIDATES:
                seen[card_id] = segment_name
                unique_rows[card_id] = row

    card_ids = list(unique_rows)
    sales_by_card = await provider.get_sales_by_ids(card_ids)
    bin_by_card = await provider.get_bin_observations_by_ids(card_ids)

    as_of = datetime.now(timezone.utc)
    to_persist: List[Tuple[Dict[str, Any], Any]] = []
    all_evaluated: List[Tuple[Dict[str, Any], Any]] = []
    blocked_by: Counter = Counter()
    valuation_path: Counter = Counter()
    buy_signal_card_ids: List[int] = []

    for i, (card_id, row) in enumerate(unique_rows.items()):
        if i and i % SCAN_YIELD_EVERY == 0:
            # evaluate_card() is a plain synchronous function - this loop
            # is pure CPU with no natural await point, and a full pass
            # (up to MAX_TOTAL_CANDIDATES rows) has been measured taking
            # 25+ seconds. Without yielding, that monopolizes the single
            # asyncio event loop for the whole duration.
            await asyncio.sleep(0)
        segment_name = seen[card_id]
        sm = segment_metrics[segment_name]
        try:
            ci = evaluate_card(
                row, as_of=as_of, sales=sales_by_card.get(card_id, []),
                bin_observations=bin_by_card.get(card_id),
            )
        except Exception:
            # One malformed row must never abort a whole pass.
            log.warning("evaluate_card failed for card_id=%s", card_id, exc_info=True)
            continue
        sm.evaluated += 1
        all_evaluated.append((row, ci))
        if ci.valuation_source:
            valuation_path[ci.valuation_source] += 1
        if ci.signal in ("buy", "strong_buy"):
            sm.buy_signals += 1
            sm.recommendations += 1
            buy_signal_card_ids.append(card_id)
            to_persist.append((row, ci))
        elif ci.signal == "watch":
            sm.watch_signals += 1
            to_persist.append((row, ci))
        else:
            # Nothing actionable. Record what stopped it. blocking_codes
            # is the subset of reason codes that actually gated the
            # result, so this counts causes rather than commentary.
            for code in (ci.blocking_codes or ["no_blocking_code"]):
                blocked_by[code] += 1
        if ci.trend_state in ("falling_knife", "downtrend") and ci.signal == "avoid":
            sm.blocked_by_trend += 1

    if persist and all_evaluated:
        # Mutable current state for every successful evaluation. This write
        # is intentionally separate from the immutable recommendation corpus.
        if pc:
            from app.services.futgg_current_intelligence_store import upsert_pc
            metrics.current_state_written = await upsert_pc(pool, all_evaluated)
        else:
            metrics.current_state_written = await upsert_current_intelligence(pool, all_evaluated)

    if persist and not pc and to_persist:
        metrics.recommendations_written = await record_many(pool, to_persist)

    if persist and not pc and all_evaluated:
        # Stamp only cards that were actually evaluated successfully - not a
        # malformed row that happened to be selected but threw before an
        # intelligence result existed.
        await provider.record_scan_cursor(
            [int(row["source_card_id"]) for row, _ in all_evaluated], as_of
        )

    metrics.unique_cards_evaluated = len(all_evaluated)
    metrics.segments = list(segment_metrics.values())
    metrics.blocking_reason_counts = dict(blocked_by.most_common())
    metrics.valuation_path_counts = dict(valuation_path.most_common())
    metrics.buy_signal_card_ids = buy_signal_card_ids

    try:
        async with pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT count(*) FROM futgg_players WHERE is_active AND is_tradeable IS DISTINCT FROM FALSE"
            )
        metrics.total_player_pool = int(total or 0)
        async with pool.acquire() as conn:
            snapshot_age = await conn.fetchval(
                f"""
                SELECT EXTRACT(EPOCH FROM (now() - max(snapshot_computed_at))) / 60.0
                FROM {"futgg_pc_market_snapshot" if pc else "futgg_market_snapshot"}
                """
            )
        if snapshot_age is not None:
            metrics.snapshot_age_minutes = round(float(snapshot_age), 1)
        if metrics.total_player_pool:
            metrics.pool_coverage_pct = round(
                100.0 * metrics.unique_cards_evaluated / metrics.total_player_pool, 2
            )
    except Exception:
        log.warning("failed to compute player-pool coverage", exc_info=True)

    metrics.duration_seconds = time.monotonic() - started
    return metrics


async def coverage_report(pool) -> Dict[str, Any]:
    """Evaluation-coverage metrics for the internal dashboard.

    Coverage now reads futgg_current_intelligence, because that table records
    every successful evaluation. The old recommendation-snapshot denominator
    only counted buy/strong_buy/watch and therefore systematically understated
    how much of the market the scanner had actually inspected.
    """
    async with pool.acquire() as conn:
        pool_size = await conn.fetchval(
            "SELECT count(*) FROM futgg_players WHERE is_active AND is_tradeable IS DISTINCT FROM FALSE"
        )
        evaluated_24h = await conn.fetchval(
            """
            SELECT count(*)
            FROM futgg_current_intelligence
            WHERE evaluated_at >= now() - interval '24 hours'
            """
        )
        avg_staleness = await conn.fetchval(
            """
            SELECT avg(EXTRACT(EPOCH FROM (now() - evaluated_at)) / 60.0)
            FROM futgg_current_intelligence
            """
        )
        by_liquidity = await conn.fetch(
            """
            SELECT
                CASE
                    WHEN sales_sample_size >= 25 THEN 'liquid'
                    WHEN sales_sample_size >= 8 THEN 'medium'
                    WHEN sales_sample_size > 0 THEN 'low'
                    ELSE 'none'
                END AS bucket,
                count(*) AS evaluations,
                count(*) FILTER (WHERE signal IN ('buy','strong_buy')) AS recommendations
            FROM futgg_current_intelligence
            WHERE evaluated_at >= now() - interval '24 hours'
            GROUP BY 1
            ORDER BY 1
            """
        )
        signal_rows = await conn.fetch(
            """
            SELECT signal, count(*) AS card_count
            FROM futgg_current_intelligence
            GROUP BY signal
            ORDER BY signal
            """
        )
        current_state_age = await conn.fetchval(
            """
            SELECT EXTRACT(EPOCH FROM (now() - max(evaluated_at))) / 60.0
            FROM futgg_current_intelligence
            """
        )

    return {
        "player_pool": int(pool_size or 0),
        "cards_evaluated_24h": int(evaluated_24h or 0),
        "pool_coverage_24h_pct": (
            round(100.0 * int(evaluated_24h or 0) / int(pool_size), 2) if pool_size else None
        ),
        "avg_minutes_since_last_evaluation": (
            round(float(avg_staleness), 1) if avg_staleness is not None else None
        ),
        "current_state_age_minutes": (
            round(float(current_state_age), 1) if current_state_age is not None else None
        ),
        "current_signals": {row["signal"]: int(row["card_count"]) for row in signal_rows},
        "by_liquidity_segment": [
            {
                "segment": row["bucket"],
                "evaluations": int(row["evaluations"]),
                "recommendations": int(row["recommendations"]),
            }
            for row in by_liquidity
        ],
        "segment_config": segment_summary(),
    }


async def pc_refresher_loop(pool, dsn: str, poll_seconds: int = 600) -> None:
    """Refresh before each PC scan, off the web pool and independent of console."""
    import asyncpg
    from app.services.market_data_provider import FutggMarketDataProvider, REFRESH_TIMEOUT_SECONDS

    provider = FutggMarketDataProvider(pool, "pc")
    await asyncio.sleep(65)
    while True:
        try:
            conn = await asyncpg.connect(dsn)
            try:
                if await conn.fetchval("SELECT pg_try_advisory_lock(hashtext('tradehq_pc_scan'))"):
                    await conn.execute(
                        "REFRESH MATERIALIZED VIEW CONCURRENTLY futgg_pc_market_snapshot",
                        timeout=REFRESH_TIMEOUT_SECONDS,
                    )
                    metrics = await run_scan(provider, pool)
                    log.info("PC scan evaluated=%d buys=%d", metrics.unique_cards_evaluated,
                             metrics.buy_signals_total)
            finally:
                await conn.close()
        except Exception:
            log.exception("PC market scan failed")
        await asyncio.sleep(poll_seconds)


async def refresher_loop(pool, poll_seconds: int = 600) -> None:
    """Periodic evaluation pass.

    The scanner owns both outputs of a market evaluation:
      * immutable actionable/watch history for outcome grading; and
      * mutable current intelligence for every evaluated card.

    Deliberately tolerant of a database where the required migrations have
    not run yet: one pass fails and logs, but the backend itself stays alive.
    """
    from app.services.market_data_provider import FutggMarketDataProvider

    await asyncio.sleep(45)  # let migrations and the snapshot refresh land first
    provider = FutggMarketDataProvider(pool)
    while True:
        try:
            metrics = await run_scan(provider, pool)
            log.info(
                "futgg scan: evaluated=%d coverage=%s%% current_state=%d recommendations=%d "
                "(buy=%d watch=%d) snapshot_age=%smin in %.1fs",
                metrics.unique_cards_evaluated,
                metrics.pool_coverage_pct,
                metrics.current_state_written,
                metrics.recommendations_written,
                metrics.buy_signals_total,
                metrics.watch_signals_total,
                metrics.snapshot_age_minutes,
                metrics.duration_seconds,
            )
            if metrics.buy_signal_card_ids:
                log.info(
                    "futgg scan: buy/strong_buy card_ids this pass: %s",
                    ", ".join(str(cid) for cid in metrics.buy_signal_card_ids),
                )
            # Only when the pass found no actionable/watch recommendations:
            # the interesting case, and the one that used to be
            # unexplainable from logs alone.
            if not metrics.recommendations_written and metrics.blocking_reason_counts:
                top = list(metrics.blocking_reason_counts.items())[:6]
                log.info(
                    "futgg scan: no recommendations - top blocking reasons: %s",
                    ", ".join(f"{code}={n}" for code, n in top),
                )
        except Exception:
            log.warning("futgg scan pass failed", exc_info=True)
        await asyncio.sleep(poll_seconds)
