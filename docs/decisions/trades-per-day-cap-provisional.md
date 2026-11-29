# Decision: Global trades/day cap is PROVISIONAL (owner note)

Date: 2026-11-03 | Status: Accepted (owner directive, 22:29 ET) | Scope: AME RiskAuthority (REQ AME-5)

## Context
AME Slice C (merge 340bee7) landed the RiskAuthority global caps as canonical constants, including max 4 trades/day across ALL slots combined, per spec v1.1.0 REQ AME-5.

## Owner note (Owner, 2026-11-03 22:29 ET)
The 4 trades/day global cap is a cap "we might adjust over time." It seems awfully low especially if the framework gets into high-frequency trading. It needs to be rediscussed later. For now it is fine.

## Consequence
No change now — current enforcement stays as landed. Any future strategy admission whose expected pace approaches the global trades/day cap MUST trigger a rediscussion of this value (likely moving it from canonical constant to a governed, reviewable configuration). Sprint planners: surface this at admission time, not after.
