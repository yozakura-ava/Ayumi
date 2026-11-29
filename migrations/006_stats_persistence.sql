-- 006_stats_persistence.sql — tournament stats schema (scorecard_runs /
-- scorecard_evals / trial_returns) for TimescaleDB / PostgreSQL.
--
-- Card 06daf75c-2d7b-4d21-ae4e-b81c81c16ea9 ([BUILD][AYUMI] tournament stats
-- schema).  Authored from the actual consumer write/read paths:
--   * src/tournament/stats_persistence.py  — writes scorecard_runs rows with
--     columns (source, strategy_id, symbol, timeframe, window_start,
--     window_end, metrics::jsonb, payload::jsonb, content_hash) and
--     ON CONFLICT (source, strategy_id, symbol, timeframe, content_hash)
--     DO NOTHING, constraint named uq_scorecard_runs (idempotency contract).
--   * scorecard_evals / trial_returns — children for the T6 DSR selection-set
--     evaluation (card 8320a1e9; DEFAULT_GATE "dsr_bh_fdr_selection_set" in
--     stats_persistence.py).  Column shape mirrors
--     forex_bot.factory.risk_adjusted_ranking.SelectionSetScore and the
--     per-trial return series consumed by ValidationRunner's
--     TrialReturnStore (one row per (run, cell, candidate) trial series).
--
-- Idempotent: safe to re-run (IF NOT EXISTS everywhere).  No destructive
-- statements; rollback is DROP of the three tables + ledger row (see card
-- apply plan).

BEGIN;

-- Migration ledger (created if absent so this file is runnable standalone).
CREATE TABLE IF NOT EXISTS schema_migrations (
    migration_id  text PRIMARY KEY,
    applied_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS scorecard_runs (
    id            bigserial PRIMARY KEY,
    source        text        NOT NULL,
    strategy_id   text        NOT NULL,
    symbol        text        NOT NULL,
    timeframe     text        NOT NULL,
    window_start  date,
    window_end    date,
    metrics       jsonb       NOT NULL,
    payload       jsonb       NOT NULL,
    content_hash  text        NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_scorecard_runs
        UNIQUE (source, strategy_id, symbol, timeframe, content_hash)
);

CREATE INDEX IF NOT EXISTS ix_scorecard_runs_source
    ON scorecard_runs (source);
CREATE INDEX IF NOT EXISTS ix_scorecard_runs_strategy
    ON scorecard_runs (strategy_id, symbol, timeframe);

-- One row per candidate inside one DSR/BH-FDR selection-set evaluation.
CREATE TABLE IF NOT EXISTS scorecard_evals (
    id                  bigserial PRIMARY KEY,
    run_id              bigint       NOT NULL REFERENCES scorecard_runs(id) ON DELETE CASCADE,
    gate                text         NOT NULL DEFAULT 'dsr_bh_fdr_selection_set',
    cell_archetype      text         NOT NULL,
    cell_pair           text         NOT NULL,
    cell_timeframe      text         NOT NULL,
    candidate_id        text         NOT NULL,
    rank_in_cell        integer,
    p_value             double precision,
    q_value             double precision,
    bh_rejected         boolean      NOT NULL DEFAULT false,
    bh_reject           boolean      NOT NULL DEFAULT false,
    dsr_pvalue          double precision,
    dsr_alpha           double precision NOT NULL DEFAULT 0.05,
    n_trials_cell       integer,
    n_trials_selection  integer,
    n_obs               integer,
    observed_sr_per_bar  double precision,
    observed_sr_annual   double precision,
    notes               text,
    created_at          timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT uq_scorecard_evals
        UNIQUE (run_id, gate, cell_archetype, cell_pair, cell_timeframe, candidate_id),
    CONSTRAINT ck_scorecard_evals_alpha
        CHECK (dsr_alpha > 0 AND dsr_alpha < 1)
);

CREATE INDEX IF NOT EXISTS ix_scorecard_evals_run
    ON scorecard_evals (run_id);
CREATE INDEX IF NOT EXISTS ix_scorecard_evals_gate
    ON scorecard_evals (gate, bh_rejected);

-- One row per per-trial return series (candidate x cell) backing the DSR.
CREATE TABLE IF NOT EXISTS trial_returns (
    id              bigserial PRIMARY KEY,
    run_id          bigint  NOT NULL REFERENCES scorecard_runs(id) ON DELETE CASCADE,
    cell_archetype  text    NOT NULL,
    cell_pair       text    NOT NULL,
    cell_timeframe  text    NOT NULL,
    candidate_id    text    NOT NULL,
    returns         jsonb   NOT NULL,  -- JSON array of per-trial returns (floats)
    n_obs           integer NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_trial_returns
        UNIQUE (run_id, cell_archetype, cell_pair, cell_timeframe, candidate_id),
    CONSTRAINT ck_trial_returns_nobs
        CHECK (n_obs >= 0)
);

CREATE INDEX IF NOT EXISTS ix_trial_returns_run
    ON trial_returns (run_id);

INSERT INTO schema_migrations (migration_id)
VALUES ('006_stats_persistence')
ON CONFLICT (migration_id) DO NOTHING;

COMMIT;
