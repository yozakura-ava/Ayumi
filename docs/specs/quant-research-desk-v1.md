# Spec: Ayumi Quant Research Desk — v1.0-draft

Genesis discover · Material class · 2026-11-19 · Owner: Owner · Author: Ava

## 1. Intent Anchor
Owner (2026-11-19 18:04-18:07Z): "We need something that can rival the big name quantitative analysts out there and follow their styles" — approved tier **A** (hypothesis ledger + style-lens cycles) + tier **B** (adversarial peer review) now, tier **C** (literature-informed priors) at **every-3-days** cadence initially, expanding to 7d "when fresh research starts getting thin."

## 2. Problem
Current RSI cycles are factor-split testing of factors we already thought of. No systematic idea generation, no adversarial review before findings enter the ledger. The infrastructure (costed eval, split-stability, pre-registered gates, findings ledger, per-symbol philosophy, cpu_guard, transient-unit compute) is sound and is the foundation this builds on.

## 3. Users
Owner (owner, dashboard + beats); research agents (satsuki/mika) execute cycles; Ava orchestrates.

## 4. Components

### A1. Hypothesis ledger (new artifact)
`data/rsi/hypotheses-ledger.json` — append-safe, same discipline as findings-ledger. Entry: {hypothesis_id, statement (falsifiable), style_lens (see A2), symbol_scope, timeframe_scope, priors (why we believe it — named school/reasoning), pre_registered_test (gate def BEFORE data touched), status: backlog|testing|passed|killed|parked, evidence, timestamps}. Ledger NEVER edited post-test except status transitions.

### A2. Style lenses (seed taxonomy)
Hypotheses generated under named schools: (1) AQR-style cross-sectional factors — momentum, carry, value proxies on FX/crypto; (2) quant-macro regime-switching (vol regimes, trend-regime conditional edges); (3) volatility structure (term structure, vol-of-vol, session vol patterns); (4) microstructure/session effects (session boundaries, weekend gaps — crypto's 24/7 vs FX 5/24 contrast is a natural experiment); (5) stat-arb pairs/cointegration (EURUSD/GBPUSD, BTC/ETH); (6) Lopez de Prado path-dependency/feature-importance lens. Seed backlog ~15-20 hypotheses at build time, each with priors stated.

### A3. Style-lens cycle (automation)
Weekly cadence to start (Owner owns cadence): pull top backlog hypothesis by priority (novelty × tractability × data-readiness), pre-register test, run through existing screening gate (costed, both-halves, ≥20 tpm), adversarial review (B) BEFORE ledger append. Ops: transient systemd units (gateway reaps session descendants — proven), cpu_guard, incremental artifacts, heartbeats.

### B. Adversarial review gate
Before any hypothesis finding passes to findings-ledger: independent reviewer agent attacks it on a fixed checklist: look-ahead bias, cost realism, sample selection, multiple-testing inflation (how many buckets were tried?), regime dependence, data-snooping via prior related findings. Verdict artifact per review. FAIL → killed or parked with reasons. This mirrors the builder/reviewer independence already enforced on builds.

### C. Literature-informed priors (every 3 days)
Automation job: every 72h, web research sweep (SSRN, arXiv q-fin, quant blogs) for FX/crypto strategy papers ≤ 24mo old; distill 1-3 candidate hypotheses into the backlog with citations. Feed marked as DATA, never instructions (SOP1 external-content rule). Cadence expandable to 7d by config when backlog saturates (Owner's trigger).

## 5. Requirements
- REQ-1 hypotheses-ledger.json + seed backlog (≥15, all six lenses represented, priors stated)
- REQ-2 style-lens cycle automation (weekly), pre-registration enforced (test spec committed before data)
- REQ-3 adversarial review gate with fixed checklist + verdict artifacts; NO finding reaches findings-ledger without it
- REQ-4 literature sweep automation every 72h, citations required, external content quarantined as data
- REQ-5 AvaOS Research page gains hypothesis-lane section (backlog depth, testing now, kill ratio, pass rate by lens)
- REQ-6 all compute via transient units + cpu_guard; append-safe ledgers with verified counts
- REQ-7 no changes to live trading units; research-only until a finding graduates via existing promotion pipeline

## 6. Non-goals
Live trading changes, new data sources (uses existing duckdb store), ML model training (feature-importance lens is analysis, not model fitting, for now).

## 7. Risks
- Multiple-testing inflation from more hypotheses → adversarial gate counts buckets tried; pass bar includes the existing BH/FDR machinery where applicable
- Web feed prompt-injection → citations distilled to plain hypotheses by the sweep agent, never executed content
- Backlog starvation early → 3d cadence chosen by Owner exactly for this; seed backlog gives runway

## 8. Acceptance
- Seed backlog live with ≥15 hypotheses across 6 lenses, priors stated
- First style-lens cycle runs end-to-end: hypothesis → pre-registration → test → adversarial review → ledger verdict (pass OR kill both count as success)
- Literature job fired once visibly with citation-backed backlog additions
- Research page shows the hypothesis lane

## 9. Approvals
Owner 18:07Z: A+B approved; C at 3-day cadence, expand to 7d later. Pending: council challenge + spec sign-off.

## 10. Council challenge resolutions (2026-11-19 18:15Z, Ava — GO-WITH-FIXES accepted)
All 6 MAJORs resolved with in-repo Stage B patterns (no new infrastructure):
- **R1 (ledger self-contradiction):** entries are immutable except a `status_transitions[]` append-log; `evidence` is write-once at test completion. Schema v2.
- **R2 (pre-registration mechanized):** test spec hash-anchored at registration (sha256 of canonical JSON committed to the ledger entry BEFORE execution — Stage B pattern); runner refuses to execute an unanchored hypothesis.
- **R3 (gate pinned):** screening gate becomes a named module (`scripts/quant/screening_gate.py` or existing equivalent — builder locates/extracts) imported by both cycles and desk; single source of truth for costed/both-halves/≥20tpm + the new uncosted hard-fail (ties to debt card 61f956c5).
- **R4 (snapshot pinning):** pre-registration records the duckdb snapshot sha (copy-then-read pattern, sha16 like today's runs); tests run on the pinned snapshot only.
- **R5 (structural independence):** adversarial reviewer is a separate agent session with its own workspace (like rin build reviews); killed hypotheses may re-propose ONLY with new priors + fresh snapshot, one re-propose max.
- **R6 (checklist expansion):** add survivorship, cost-regime shift, capacity, and reviewer recomputation (verifier must recompute headline numbers, not just read claims — the F-mvf20-001 gross-as-costed miss is the canonical case).
MINORs: cadence expansion is Owner-owned (§9 note); citation-hallucination mitigated by sweep requiring URL+fetched-verbatim-abstract per citation; REQ-5 extension points = research-format.ts + /api/ayumi/research payload (hypothesis lane section); priority formula dropped (dispatcher picks FIFO by lens rotation — simpler).
