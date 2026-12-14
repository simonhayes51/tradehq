-- target: core
-- requires-table: futbot_pc_bin_history, futgg_sales_history, futgg_players, futgg_current_intelligence, futgg_bin_history
-- requires-column: futgg_current_intelligence.game_year, futgg_bin_history.game_year, futgg_sales_history.game_year
-- Keep the console scanner, alerts and historical outcome corpus isolated.
ALTER TABLE futgg_players ADD COLUMN IF NOT EXISTS pc_price_checked_at timestamptz;
CREATE TABLE IF NOT EXISTS futgg_pc_current_intelligence
    (LIKE futgg_current_intelligence INCLUDING ALL);

-- Bulk and individual sales collectors write to different history tables.
CREATE OR REPLACE VIEW futgg_pc_bins AS
    SELECT source_card_id, game_year, platform, lowest_bin, captured_at,
           price_range_low, price_range_high, source_age_text
    FROM futbot_pc_bin_history WHERE platform = 'pc'
    UNION ALL
    SELECT source_card_id, game_year, platform, lowest_bin, captured_at,
           price_range_low, price_range_high, source_age_text
    FROM futgg_bin_history WHERE platform = 'pc';

CREATE INDEX IF NOT EXISTS idx_pc_card_bin ON futgg_bin_history
    (game_year, source_card_id, captured_at DESC) WHERE platform = 'pc';
CREATE INDEX IF NOT EXISTS idx_pc_card_sales ON futgg_sales_history
    (game_year, source_card_id, approximate_sold_at DESC) WHERE platform = 'pc';

-- Same seven-day, latest-50 sale statistics as console (095).
CREATE MATERIALIZED VIEW IF NOT EXISTS futgg_pc_market_snapshot AS
WITH active_players AS MATERIALIZED (
    SELECT *
    FROM futgg_players
    WHERE is_active
),
latest_bin AS (
    SELECT
        p.game_year,
        p.source_card_id,
        b.current_bin,
        b.price_range_low,
        b.price_range_high,
        b.bin_source_age_text,
        b.bin_captured_at
    FROM active_players p
    LEFT JOIN LATERAL (
        SELECT
            h.lowest_bin      AS current_bin,
            h.price_range_low,
            h.price_range_high,
            h.source_age_text AS bin_source_age_text,
            h.captured_at     AS bin_captured_at
        FROM futgg_pc_bins h
        WHERE h.source_card_id = p.source_card_id
          AND h.game_year = p.game_year
          AND h.platform = 'pc'
        ORDER BY h.captured_at DESC
        LIMIT 1
    ) b ON TRUE
),
bounded_sales AS (
    SELECT
        p.game_year,
        p.source_card_id,
        s.sold_price,
        s.approximate_sold_at
    FROM active_players p
    CROSS JOIN LATERAL (
        SELECT
            h.sold_price,
            h.approximate_sold_at
        FROM futgg_sales_history h
        WHERE h.source_card_id = p.source_card_id
          AND h.game_year = p.game_year
          AND h.platform = 'pc'
          AND h.approximate_sold_at >= now() - interval '7 days'
        ORDER BY h.approximate_sold_at DESC
        LIMIT 50
    ) s
),
sales_stats AS (
    SELECT
        game_year,
        source_card_id,
        count(*)                                                        AS sales_count,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY sold_price)          AS sales_median,
        percentile_cont(0.1) WITHIN GROUP (ORDER BY sold_price)          AS sales_p10,
        percentile_cont(0.9) WITHIN GROUP (ORDER BY sold_price)          AS sales_p90,
        min(sold_price)                                                  AS sales_low,
        max(sold_price)                                                  AS sales_high,
        stddev_pop(sold_price)                                           AS sales_stddev,
        min(approximate_sold_at)                                         AS sales_window_earliest_at,
        max(approximate_sold_at)                                         AS sales_window_latest_at
    FROM bounded_sales
    GROUP BY game_year, source_card_id
),
trimmed AS (
    SELECT
        bs.game_year,
        bs.source_card_id,
        avg(bs.sold_price) AS sales_trimmed_mean
    FROM bounded_sales bs
    JOIN sales_stats ss ON ss.game_year = bs.game_year AND ss.source_card_id = bs.source_card_id
    WHERE bs.sold_price BETWEEN ss.sales_p10 AND ss.sales_p90
    GROUP BY bs.game_year, bs.source_card_id
),
latest_sale AS (
    SELECT DISTINCT ON (game_year, source_card_id)
        game_year,
        source_card_id,
        sold_price          AS latest_sale_price,
        approximate_sold_at AS latest_sale_at
    FROM bounded_sales
    ORDER BY game_year, source_card_id, approximate_sold_at DESC
)
SELECT
    p.source_card_id,
    p.source_player_id,
    p.source_slug,
    p.source_url,
    p.game_year,
    p.name,
    p.display_name,
    p.full_name,
    p.released_at,
    p.rating,
    p.primary_position,
    p.alternate_positions,
    p.rarity,
    p.squad,
    p.price_tier,
    p.club,
    p.league,
    p.nation,
    p.club_source_id,
    p.league_source_id,
    p.nation_source_id,
    p.player_image_url,
    p.card_design_image_url,
    p.card_image_url,
    p.card_image_stored_url,
    p.card_image_stored_status,
    p.club_image_url,
    p.league_image_url,
    p.nation_image_url,
    p.pace,
    p.shooting,
    p.passing,
    p.dribbling,
    p.defending,
    p.physicality,
    p.is_active,
    p.is_tradeable,
    CASE WHEN lb.current_bin IS NOT NULL THEN 'bulk_feed' END AS last_price_status,
    p.metadata_warnings,
    lb.bin_captured_at AS price_updated_at,
    p.next_price_due_at,

    lb.current_bin,
    prior.lowest_bin AS previous_bin,
    prior.captured_at AS previous_bin_at,
    lb.price_range_low,
    lb.price_range_high,
    lb.bin_source_age_text,
    lb.bin_captured_at,
    greatest(p.pc_price_checked_at, lb.bin_captured_at)                                    AS bin_checked_at,

    coalesce(ss.sales_count, 0)                           AS sales_count,
    ss.sales_median,
    coalesce(t.sales_trimmed_mean, ss.sales_median)       AS sales_trimmed_mean,
    ss.sales_low,
    ss.sales_high,
    ss.sales_p10,
    ss.sales_p90,
    ss.sales_stddev,
    ls.latest_sale_price,
    ls.latest_sale_at,
    ss.sales_window_earliest_at,
    ss.sales_window_latest_at,
    CASE
        WHEN ss.sales_window_earliest_at IS NOT NULL AND ss.sales_window_latest_at IS NOT NULL
        THEN EXTRACT(EPOCH FROM (ss.sales_window_latest_at - ss.sales_window_earliest_at)) / 60.0
        ELSE NULL
    END                                                    AS sales_window_span_minutes,
    CASE
        WHEN ss.sales_median IS NOT NULL AND ss.sales_median > 0 AND ss.sales_stddev IS NOT NULL
        THEN round((ss.sales_stddev / ss.sales_median)::numeric, 4)
        ELSE NULL
    END                                                    AS sales_dispersion_ratio,
    CASE
        WHEN ss.sales_median IS NOT NULL AND ss.sales_median > 0
             AND ss.sales_p10 IS NOT NULL AND ss.sales_p90 IS NOT NULL
        THEN round(((ss.sales_p90 - ss.sales_p10) / ss.sales_median)::numeric, 4)
        ELSE NULL
    END                                                    AS sales_interdecile_ratio,

    now()                                                  AS snapshot_computed_at
FROM active_players p
LEFT JOIN latest_bin lb  ON lb.game_year = p.game_year AND lb.source_card_id = p.source_card_id
LEFT JOIN LATERAL (
    SELECT lowest_bin, captured_at FROM futgg_pc_bins h
    WHERE h.source_card_id = p.source_card_id AND h.game_year = p.game_year
      AND h.captured_at BETWEEN now() - interval '90 minutes' AND now() - interval '60 minutes'
    ORDER BY h.captured_at DESC LIMIT 1
) prior ON lb.current_bin IS NOT NULL
LEFT JOIN sales_stats ss ON ss.game_year = p.game_year AND ss.source_card_id = p.source_card_id
LEFT JOIN trimmed t      ON t.game_year  = p.game_year AND t.source_card_id  = p.source_card_id
LEFT JOIN latest_sale ls ON ls.game_year = p.game_year AND ls.source_card_id = p.source_card_id
WITH DATA;

CREATE UNIQUE INDEX IF NOT EXISTS idx_futgg_pc_market_snapshot_card
    ON futgg_pc_market_snapshot (game_year, source_card_id);
