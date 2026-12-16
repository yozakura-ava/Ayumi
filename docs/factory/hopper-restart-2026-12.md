# Hopper restart ops note — spray generation ended, hypothesis batches are the replacement

Date: 2026-12-16 (card aa416d80, factory restart 2/2).

## Random-grid spray generation is over — on purpose

Random-grid spray generation **ended on 2026-11-17** under the
analyze-first policy. No new spray waves are queued or generated; do not
restart the spray pipeline.

## Replacement: hypothesis batches

The intended replacement is the hypothesis-batch format landed by card
62a42987 (`src/forex_bot/hopper/brief_schema.py`,
`MIN_HYPOTHESES_PER_BATCH = 10`, `validate_hypothesis_batch`;
conversion via `hypothesis_intake.convert_ledger` /
`convert_rows` from `data/rsi/findings-ledger.json`). Batches are claimed
end to end — intake → validate → score → receipt — by
`src/forex_bot/hopper/runner.py::ScratchQueueRunner.claim_batch`,
driven from the CLI as
`scripts/hopper_cli.py claim-batch --queue-dir <scratch>`.

Scratch queues only: every read and write resolves inside the
`--queue-dir` given; the live `data/hopper-queue` is never written by the
claim path.

## Supervised dry-run wave

First supervised dry-run wave executed 2026-12-16 on a `/tmp` scratch
queue (one converted batch, claimed, scored, receipted). Receipt copy and
full transcript: workspace evidence dir
`data/bqes2/aa416d80-8099-4037-a474-2e81f605f895/` (dry-run receipt +
transcript; live-queue before/after listings identical).
