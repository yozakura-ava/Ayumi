# Demo → Tournament Promotion Rule (DRAFT v0.1, 2026-11-18)

## Sign-off (Owner, 2026-11-18 17:53Z)

Adopted as **v1.0** — "good first start." Default knobs accepted as proposed (N=20 survival days, 1 breach-day tolerance, top-half family cutoff, calibration divergence threshold ρ<0.5, strict-gate wording as written).

**Revisit trigger:** this rule is re-opened for review once **200 candidates have been considered** (cumulative across promotion evaluations, tracked from the paper-gate retally ledger). Scheduled automation re-checks the count; the revisit is a fresh Ava+Owner decision session, not an automatic change.

Status: SIGNED v1.0 — 2026-11-18.
Card: 3df25b67-70be-4784-97f6-1246660504c4 (due before 2026-12-01).

## 0. Tier semantics (Owner ruling 2026-11-18T10:37Z)

- **Paper tier** (43 qualifiers from 1,058+) is validated by demo trading itself. The live demo roster IS the paper-tier validation.
- **Strict FTMO tier** (≥3/5 windows + tournament pass) has 0 qualifiers today. The tournament exists to validate THIS tier only.
- **Invariant:** the tournament NEVER gates the demo roster. Demo roster changes are governed by the paper-gate retally, not by tournament results.

## 1. Promotion rule (proposal)

A candidate is promoted from the demo roster into the FTMO strict-gate track when ALL hold:

1. **Demo survival:** ≥N demo trading days on the live roster (proposal: N=20, ~4 weekly rosters) with no risk-contract breach (daily-loss-limit hit counts as breach-day; 2 breach-days in a window = fail).
2. **Rank within family (council amendment 2026-11-17):** candidate ranks in the top half of its family (kz-adx / dc-rsi) by demo PF over the survival window. Family-relative, not global — prevents one family monopolizing promotion.
3. **Costed-PF ≥ 1.0 preference (council amendment):** where two candidates tie on 1–2, prefer costed-PF ≥ 1.0 from the tournament calibration run (card 0de159b2 Phase 1). Costed-PF is a tiebreaker/preference, not a gate.
4. **Tournament pass (strict gate only):** ≥3/5 tournament windows + overall tournament pass. This gates entry to the FTMO funded-account track, nothing upstream.

## 2. First tournament run (calibration semantics)

- Runs on ALL 43 paper qualifiers as a NON-BLOCKING parallel exercise (council ratified).
- Pre-registered calibration check: tournament ranking vs costed-PF ranking on the same 43. Large divergence (>Spearman ρ threshold, proposal 0.5) → tournament harness reviewed before its output is used as a gate.
- Red-team caveat honored: empty/failed output on the 43 = harness test result, NOT a gate result. No promotion decisions derive from a failed run.

## 3. Recurrence + rollback

- Rule re-evaluated after each 4-week demo window; calibration threshold re-registered (never post-hoc).
- A promoted candidate that breaches the FTMO risk contract in the funded track returns to the demo roster at the next retally and is excluded from promotion for one window.

## Open items for Owner

1. N demo-survival days (proposal: 20)
2. Breach-day tolerance (proposal: 1 per window, 2 = fail)
3. Family rank cutoff (proposal: top half)
4. Calibration divergence threshold (proposal: Spearman ρ < 0.5 triggers harness review)
5. Confirm tournament pass criteria wording matches the strict-gate definition (≥3/5 windows)

## Revisit #1 (Owner, 2026-11-23 22:59Z — held early, trigger: 200+ candidates considered)

**Outcome: v1.0 UPHELD — all five knobs kept as-is.**

- N survival days: KEEP 20. No candidate has yet reached 20 days (roster live since ~Nov 18; earliest eligibility ~Dec 8); changing now would be speculative.
- Breach tolerance: KEEP 1/window, 2 = fail. No data either way.
- Family cutoff: KEEP top half. Known edge case — floor(n/2) structurally caps small families (3-member family → max 1 promotion regardless of strength). Split to its own card; floor-of-2 amendment to be decided at the ~Dec 8 review or sooner if a small family produces a strong qualifier.
- Calibration divergence: KEEP ρ < 0.5 → harness review. Re-registered each window; sound.
- '≥3/5 windows' wording: KEEP as written. Matches strict-gate definition; no ambiguity found.

**Next review:** after 2026-12-08, when real promotion-eligibility data exists.
