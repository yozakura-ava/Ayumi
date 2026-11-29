#!/usr/bin/env python3
"""Seed round 2 (seed20261103b): killzone neighborhood re-seed grids + envelopes.

Anchors (re-derived from round-1 artifacts 2026-11-03):
- USDJPY killzone-mom-m15-wide20261103-05: only FX go/no-go pass ever;
  FTMO fail G2 (mean_sharpe -0.51) and G3 (mean_pf 1.068 < 1.15).
- EURUSD kz-trend-m5-wide20261103-06: 2/5 windows, pf 1.224, sharpe +1.14.
- GBPUSD kz-trend-m5-wide20261103-06: 2/5 windows, pf 1.185, sharpe +3.30.
"""
import json, random, hashlib, os, datetime

SEED = 20261103
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
ADM = {"min_bars_by_timeframe": {"H1": 8000, "M15": 20000, "M5": 50000},
       "source_card": "a0165343-ddca-4070-ac68-bfe81c837ef5", "m5_admission_gated": True,
       "enforcement": "runner skips non-qualifying (symbol, TF) fail-loud"}
SRC = "a0165343-ddca-4070-ac68-bfe81c837ef5"


def kz_mom(i):
    r = random.Random(f"{SEED}-kzmom-{i}")
    return {
        "candidate_id": f"killzone-mom-m15-kzb20261103b-{i:02d}",
        "family": "killzone_momentum_grid_v1", "family_slug": "killzone-mom", "timeframe": "M15",
        "params": {"breakout_lookback_bars": r.randint(4, 10)},
        "geometry": {
            "adx_threshold": round(r.uniform(12, 25), 1),
            "atr_breakout_multiplier": round(r.uniform(0.2, 0.5), 2),
            "atr_sl_multiplier": round(r.uniform(1.2, 2.0), 2),
            "hard_cap_sl_pips": round(r.uniform(30, 40), 1),
            "retest_tolerance_atr": round(r.uniform(0.5, 1.5), 2),
            "tp1_rr": 1.0, "tp2_rr": 2.0, "tp3_rr": 3.0,
            "min_tp1_pips_floor": round(r.uniform(8, 14), 1),
            "atr_period": 14,
            "expected_holding": "killzone-bound intraday (~15 min-8 h)"},
        "anchor_strategy": "forex_bot.strategies.killzone_momentum.KillzoneMomentumStrategy",
        "admission": {"min_bars": 20000, "gated": True, "source_card": SRC}}


def kz_trend(i):
    r = random.Random(f"{SEED}-kztrend-{i}")
    return {
        "candidate_id": f"kz-trend-m5-kzb20261103b-{i:02d}",
        "family": "killzone_trend_grid_v2", "family_slug": "kz-trend", "timeframe": "M5",
        "params": {"htf_ema_period": r.randint(25, 70)},
        "geometry": {
            "breakout_lookback_bars": r.randint(5, 12),
            "sl_atr_multiplier": round(r.uniform(1.2, 2.0), 2),
            "hard_cap_sl_pips": round(r.uniform(25, 35), 1),
            "min_sl_pips": 10.0,
            "tp1_rr": 1.0, "tp2_rr": 2.0, "tp3_rr": 3.0,
            "atr_period": 14,
            "min_tp1_pips_floor": 10.0,
            "expected_holding": "intraday, killzone-bound"},
        "anchor_strategy": "forex_bot.factory.templates.strategies_v2.TrendAlignedKillzoneStrategy",
        "admission": {"min_bars": 50000, "gated": True, "source_card": SRC}}


def bb_squeeze(i):
    r = random.Random(f"{SEED}-bbsq-{i}")
    return {
        "candidate_id": f"bb-squeeze-m5-kzb20261103b-{i:02d}",
        "family": "bollinger_squeeze_grid_v2", "family_slug": "bb-squeeze", "timeframe": "M5",
        "params": {"bw_percentile": round(r.uniform(8, 15), 1)},
        "geometry": {
            "squeeze_lookback": 100,
            "breakout_lookback_bars": r.randint(14, 26),
            "bb_period": 20,
            "bb_std": round(r.uniform(1.8, 2.6), 1),
            "sl_atr_multiplier": round(r.uniform(1.2, 2.0), 2),
            "hard_cap_sl_pips": 30.0,
            "min_sl_pips": 10.0,
            "tp1_rr": 1.0, "tp2_rr": 2.0, "tp3_rr": 3.0,
            "atr_period": 14,
            "min_tp1_pips_floor": 10.0,
            "expected_holding": "intraday, expansion-bound"},
        "anchor_strategy": "forex_bot.factory.templates.strategies_v2.BollingerSqueezeStrategy",
        "admission": {"min_bars": 50000, "gated": True, "source_card": SRC}}


def kz_adx(i):
    r = random.Random(f"{SEED}-kzadx-{i}")
    return {
        "candidate_id": f"kz-adx-m5-kzb20261103b-{i:02d}",
        "family": "killzone_adx_grid_v5", "family_slug": "kz-adx", "timeframe": "M5",
        "params": {"adx_threshold": round(r.uniform(18, 28), 1)},
        "geometry": {
            "breakout_lookback_bars": r.randint(6, 12),
            "adx_period": 14,
            "sl_atr_multiplier": round(r.uniform(1.2, 2.0), 2),
            "hard_cap_sl_pips": 30.0,
            "min_sl_pips": 10.0,
            "tp1_rr": 1.0, "tp2_rr": 2.0, "tp3_rr": 3.0,
            "expected_holding": "killzone-bound intraday"},
        "anchor_strategy": "forex_bot.factory.templates.strategies_confluence.KillzoneAdxConfluenceStrategy",
        "admission": {"min_bars": 50000, "gated": True, "source_card": SRC}}


SAMPLED_AXES = {
    "adx_threshold": [12.0, 28.0],
    "breakout_lookback_bars": [4, 12],
    "htf_ema_period": [25, 70],
    "atr_breakout_multiplier": [0.2, 0.5],
    "atr_sl_multiplier": [1.2, 2.0],
    "bw_percentile": [8.0, 15.0],
    "bb_std": [1.8, 2.6],
    "retest_tolerance_atr": [0.5, 1.5],
}

PLANS = {
    "USDJPY": ([kz_mom(i) for i in range(10)] + [kz_trend(i) for i in range(6)],
               "Neighborhood re-seed around killzone-mom-m15-wide20261103-05 (only FX go/no-go pass ever; "
               "FTMO fail G2 sharpe -0.51 / G3 pf 1.068 vs 1.15 - narrow, tunable-margin hypothesis) + kz-trend probe"),
    "EURUSD": ([kz_trend(i) for i in range(100, 110)] + [bb_squeeze(i) for i in range(100, 104)],
               "kz-trend neighborhood (r4: 2/5 windows, pf 1.224, sharpe +1.14 - closest to go/no-go) + bb-squeeze probe (2/5 windows)"),
    "GBPUSD": ([kz_trend(i) for i in range(200, 210)] + [kz_adx(i) for i in range(200, 204)],
               "kz-trend neighborhood (r3: 2/5 windows, pf 1.185, sharpe +3.30 - closest to go/no-go) + kz-adx probe"),
}


def main():
    os.makedirs("data/hopper-queue/grids", exist_ok=True)
    os.makedirs("data/hopper-queue/pending", exist_ok=True)
    for sym, (cands, note) in PLANS.items():
        seen = set(); uniq = []
        for c in cands:
            key = json.dumps({k: c[k] for k in ("family", "timeframe", "params", "geometry")}, sort_keys=True)
            h = hashlib.md5(key.encode()).hexdigest()
            if h in seen:
                continue
            seen.add(h); uniq.append(c)
        slug = f"fx-{sym.lower()}-kz-seed20261103b"
        grid = {
            "version": "killzone_neighborhood_seed20261103b",
            "symbol": sym,
            "grid_math": {
                "bounding_rule": ("neighborhood re-seed anchored to round-1 passing/near-pass candidates: "
                                  "killzone-mom (USDJPY go/no-go pass), kz-trend (EURUSD+GBPUSD 2/5 windows); "
                                  "seeded uniform around anchors, dedup enforced"),
                "seed": SEED, "sampled_axes": SAMPLED_AXES,
                "family_count": len(set(c["family"] for c in uniq)),
                "candidate_count": len(uniq), "candidate_count_band": None,
                "distinct_config_count": len(uniq),
                "duplicate_configs_dropped": len(cands) - len(uniq),
                "unique_configs_enforced": True,
                "walk_forward_windows": 5, "total_trials": len(uniq) * 5,
                "trial_budget_ceiling": None, "spread_profile_pips": 1.0},
            "admission_rules": ADM,
            "candidates": uniq}
        gp = f"data/hopper-queue/grids/{slug}_grid.json"
        with open(gp, "w") as f:
            json.dump(grid, f, indent=1)
        env = {"wave_id": slug, "grid": {"path": gp}, "symbol": sym,
               "data_dir": "data/exports/market_bars_deep",
               "priority": 100, "source": "ava", "notes": note, "created_at": now}
        ep = f"data/hopper-queue/pending/{slug}.json"
        with open(ep, "w") as f:
            json.dump(env, f, indent=1)
        print(f"WROTE {gp} ({len(uniq)} candidates, {len(cands)-len(uniq)} dup dropped); envelope {ep}")


if __name__ == "__main__":
    main()
