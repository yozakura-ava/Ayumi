# Second v2 anchor re-record + loop-target floor flip (2026-12)

Decision record for card 438e44cd-2584-43de-b8e5-b57956597ecc (serves
card f573b7e9-4170-4d33-92f7-a704e002fa62 steps 1–3).

## Owner rule (verbatim, 2026-12-13)

> the loop target must be stop-attached and >= 1.5R
> (owner rule 2026-12-13T19:54:28Z, Craig; frozen reading: 1.5SP = 1.5R
> = 1.5 x the stop distance)

## Authority chain

- Craig-approved sprint 2026-12-15 (`2026-12-15-ayumi-rsi-structural-stops`), approval timestamp 2026-12-15T03:53:43Z; authority Program-6 / Ava.
- Serving card f573b7e9-4170-4d33-92f7-a704e002fa62 (steps 1–3); build card 438e44cd-2584-43de-b8e5-b57956597ecc (this change).
- The loop-geometry helper and floor gate were built earlier by card def77262 with the switch default-OFF; this card flipped `TARGET_FLOOR_ON = True` (commit `32d5238492ae4117cd998c523ef6ae78505c7b5e`) and re-recorded the anchors under that exact commit.

## What changed

1. `scripts/rsi_cycle_runner_stageb.py`: `TARGET_FLOOR_ON = True` — the
   loop's DEFAULT exit target is now the owner floor `RR_FLOOR = 1.5R`;
   `tp1_r` below 1.5 is refused before scoring (gate active in both
   switch states, unchanged).
2. The authorized second anchor re-record (procedure
   `scripts/rsi_v2/re_record.py`, run once under
   `scripts/cpu_guard.sh` with `--instruction-card 438e44cd-…` +
   `--instruction-note "Owner rule 2026-12-13T19:54:28Z;
   Craig-approved sprint 2026-12-15; card f573b7e9"`): double-replay
   bit-exact on all 8 anchor cells; `supersession_count = 2`;
   `code_commit = 32d5238492ae4117cd998c523ef6ae78505c7b5e`; recorded
   geometry `{target_floor_on: true, rr_floor: 1.5,
   stop_rule: "clamp(1.5 * ATR14, 10, 30) pips"}`.
3. Manifest + archive committed exactly as the procedure wrote them
   (commit `8020cba5`); nothing pinned by hand.

## Hashes (read from the committed files)

- New manifest `data/rsi/v2-anchor-set.json`
  sha256 `8350ac0d798e0745b65516281311ab2bef444f555d1670e83d8d92bee07f9d9f`
  (self-hash field `manifest_sha256 = 581828b0c9360a0727d61d50b97efebe7ede1c548003cc7c5f036905fe40bb0d`).
- Superseded record (before this re-record)
  sha256 `8099e1df14e62587b8f4a3db55dc14bddc2a1f9932f575f6c99e08382fc57e5d`.
- Archive (exclusive, byte-identical copy of the superseded record,
  verified by the procedure): `data/rsi/v2-anchor-set.archive-1.json`
  sha256 `13af3e4574f8c4b05bade78a2abacb257a8581aadae1d6f5c21c48c0be454227`.

## Note on the 2026-11-27 decision memo

The 2026-11-27 decision memo
(`data/reports/rsi-v2-baseline-decision-memo-2026-11-27.md`) is not on
this host; its content is cited here only via the governance string
carried inside the superseded manifest's `re_record_evidence`
(Option A+D, Owner 2026-11-27 ~19:05Z).
