# Decision — the RSI loop target is stop-attached and >= 1.5R (card def77262, 2026-12)

## Owner rule (verbatim)

Craig / Bunnyhop100, Discord #myavas, 2026-12-13T19:54:28Z, message_id 1581761244250120446:

> "a volatility scaled stop is fine but our TPs should still have an R:R attached to it. So if risk increases/decreases the R:R needs to match and still be at least 1.5SP to be considered."

## Frozen reading

Ava's reading (confirm asked of Craig 2026-12-13; used for this card): "1.5SP" = **1.5R = 1.5 x the stop distance**. The floor is the existing owner-owned `RR_FLOOR = 1.5` in `scripts/rsi_cycle_runner_stageb.py` (K7); this card does not modify it.

## What changed

- ONE geometry helper, `loop_target(entry, stop, direction, tp_r)` + `apply_loop_target(...)` in `scripts/rsi_cycle_runner_stageb.py`; both `run_cell` and `run_cell_v2` (via the stageb module it already imports) call it. The previously duplicated tp1_r rescale arithmetic in `scripts/rsi_v2/emission.py` is gone.
- Floor gate: a proposal diff naming `tp1_r` below `RR_FLOOR` is REFUSED before scoring with an error naming the value and the floor (both switch states; not scored lower, not clamped).
- Default target switch `TARGET_FLOOR_ON` (module-level boolean): OFF (default) = TP1 = 1R, replays bit-identical to base 1d6dc5aa (pinned by tests against the base capture); ON = default target `RR_FLOOR` x stop distance.
- Both runners return the active geometry in meta: `loop_geometry = {stop_rule, tp_r, floor_met}` (stop_rule named as the code names the volatility clamp).

## Why a switch

The new default invalidates every anchor cell, so it never flips as a side effect of a merge. Ava flips `TARGET_FLOOR_ON` together with the anchor re-record (follow-on card f573b7e9). Until Craig rules, the loop stays on the current capped stop either way.

## Out of scope (unchanged by this card)

- Stop width and the 30-pip cap (alternatives are measured in the follow-on card).
- Live strategy targets; the staged-exit preset (27bf9738-4202-463b-94a0-ccbb7fc8eaa1); the 5R live order TP (a417e079-42a7-4ec4-8ca5-e23be1af7a09).
- `data/rsi/v2-anchor-set.json` (no re-record here).
- `scripts/rsi_cycle_runner_stageb_c4.py` (calls `run_cell`; must keep working unmodified).
