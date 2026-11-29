# Signal Design Principles — Intent vs Fact

> Class rule from incident beaea2e7 (naked-SL, 2026-11): three instances of the
> same design class in one incident cost a 4x-loss excursion on a live position
> that closed by TP luck. Cards 5bc7e9dd + 51f6e373 forensics; merge 60f831fa.

1. **Risk-gating state round-trips source-of-truth at read time.** A gate
   (feed_ok, health, admission) must re-verify against the live source when
   read — never serve a cached/intended state as current fact.
2. **Signals never report intent as fact.** "SL attached" is only true if the
   broker/ledger confirms it at read time; an intended write is not a state.
3. **Verification failures are loud, never logged as assumptions.** If you
   cannot verify, emit a named failure/blocker — do not log "X stands" as an
   assumption and continue.

Pre-build question (BQES checklist): *does this change add or rely on a
signal? Does it verify or assume?*
