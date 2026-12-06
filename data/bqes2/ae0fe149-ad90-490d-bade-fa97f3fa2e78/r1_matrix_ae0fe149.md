# R1 matrix — live-ledger first-hand derivation (card ae0fe149)

Independent verification performed by reading the LIVE ledger read-only:
`/home/ava-agent/services/ayumi-engine/data/rsi_v2/live/tft_trade_v1.jsonl`
(no write; the file was only read).

## Method

Every ledger row carries `entry_price`, `sl_price`, `side` and (on close rows)
`ladder_rungs[].r_multiple`. The position's OWN risk distance is
`risk_dist = |entry_price − sl_price|` (price units — the same quantity the
engine passes to `LadderController.register()`).

Inverting the recorded R against that geometry recovers the PRICE THAT WAS
ACTUALLY USED to compute it:

    long :  fill = entry_price + r_multiple × risk_dist
    short:  fill = entry_price − r_multiple × risk_dist

A fill that lands in ANOTHER symbol's price range is proof the rung was priced
off a foreign quote.

## Derived matrix (ledger rows read directly)

| ledger row | symbol | entry | SL | risk_dist | side | recorded r_multiple | implied fill | scale of implied fill | verdict |
|---|---|---|---|---|---|---|---|---|---|
| 308603257 close r1 | USDJPY | 160.5315 | 160.6315 | 0.1 | short | 1594.4742 | 1.08408 | EURUSD (~1.081–1.083) | BROKEN — EURUSD quote |
| 308603257 close r2 | USDJPY | 160.5315 | 160.6315 | 0.1 | short | 1594.4733 | 1.08412 | EURUSD | BROKEN — EURUSD quote |
| 308661445 close r1 | USDJPY | 160.5845 | 160.6845 | 0.1 | short | 1595.0141 | 1.08309 | EURUSD | BROKEN — EURUSD quote |
| 308661445 close r2 | USDJPY | 160.5845 | 160.6845 | 0.1 | short | 1595.0140 | 1.08310 | EURUSD | BROKEN — EURUSD quote |
| 308618413 close r1 | USDJPY | 160.6635 | 160.5635 | 0.1 | long | 36031.865 | 3763.85 | XAUUSD (3763–3790) | BROKEN — XAUUSD quote |
| 308618413 close r2 | USDJPY | 160.6635 | 160.5635 | 0.1 | long | 36031.965 | 3763.86 | XAUUSD | BROKEN — XAUUSD quote |
| 308619322 close r1 | USDJPY | 160.6845 | 160.5845 | 0.1 | long | 36039.955 | 3764.68 | XAUUSD | BROKEN — XAUUSD quote |
| 308619322 close r2 | USDJPY | 160.6845 | 160.5845 | 0.1 | long | 36042.055 | 3764.89 | XAUUSD | BROKEN — XAUUSD quote |
| 308652635 close r1 | USDJPY | 160.6995 | 160.5995 | 0.1 | long | 36170.305 | 3777.73 | XAUUSD | BROKEN — XAUUSD quote |
| 308652635 close r2 | USDJPY | 160.6995 | 160.5995 | 0.1 | long | 36168.005 | 3777.50 | XAUUSD | BROKEN — XAUUSD quote |
| 308617221 close r1 | GBPUSD | 1.300005 | 1.301005 | 0.001 | short | 216.605 | 1.08340 | EURUSD | BROKEN — EURUSD quote |
| 308617221 close r2 | GBPUSD | 1.300005 | 1.301005 | 0.001 | short | 216.675 | 1.08333 | EURUSD | BROKEN — EURUSD quote |
| 308585474 close r1 | XAUUSD | 3755.02 | 3752.02 | 3.0 | long | 1.0433 | 3758.15 | XAUUSD (own) | SANE |
| 308644613 close r1 | XAUUSD | 3783.625 | 3780.625 | 3.0 | long | 1.065 | 3786.82 | XAUUSD (own) | SANE |
| 308670034 close r1 | XAUUSD | 3790.06 | 3787.06 | 3.0 | long | 1.0233 | 3793.13 | XAUUSD (own) | SANE |

## What this establishes

1. **Every FX row is priced off a FOREIGN symbol's quote.** Ten of the twelve
   FX rungs invert to a price in a different instrument's range: EURUSD
   (~1.083) or XAUUSD (~3764–3778). None can be produced from the position's
   own entry/SL — USDJPY rungs computed off 160.x geometry can never yield
   1.084 or 3764.
2. **The foreign scale varies row by row** (EURUSD for 308603257 / 308661445 /
   308617221; XAUUSD for 308618413 / 308619322 / 308652635). A single fixed
   unit/pip-scale error would produce ONE consistent wrong scale; a varying
   foreign scale is the signature of a quote-routing fan-out — the position
   was priced by whichever symbol's tick happened to arrive.
3. **The implied foreign prices are REAL quotes of that session, not
   arbitrary numbers.** The same ledger contains EURUSD fills at 1.081705
   (308086961), 1.082265 (308089823), 1.083290 (308161551), 1.082605
   (308128930) on 2026-12-03, and XAUUSD fills at 3766.615 (308604413),
   3783.625 (308644613), 3790.06 (308670034) on 2026-12-04. The inverted
   fills land squarely inside those observed ranges.
4. **XAUUSD rows are sane because XAUUSD positions received XAUUSD quotes** —
   their inverted fills stay in their own price band and their R lands in the
   physically meaningful 1.02–1.07 range. "XAUUSD is fine" is therefore not
   evidence that XAUUSD was handled correctly; it is evidence that XAUUSD
   happened to receive its own quote while the FX symbols did not. That is
   exactly the defect signature the fix removes.

## Cross-check against the card's cited example

The card cites "ledger 308356352 vs broker 308356341". Position 308356352 is
confirmed as a real USDJPY position on **account A (46877902)** by the watch
export `/tmp/ladder-deals/watch-20261204T0107/ctrader_deals_46877902_20261204T010854Z.jsonl`
(header: `"account_id":46877902,"from_utc":"2026-12-04T00:35:00+00:00","to_utc":"2026-12-04T01:08:54.609000+00:00","count":5,"pages":1`) —
NOT by multiday-a, which despite declaring a window from 2026-12-03T21:30:00Z
(count 101, pages 2) has no row before deal 347588094 created_ms 1796380227942
(2026-12-04T11:23:47Z), i.e. it is truncated relative to its own declared
window and contains zero rows for 308356352.

The watch export's four 308356352 deals: 347453557 BUY 160.969 volume 7700000
(0.77 lots, close_position_detail null — the fill); 347453565 SELL 160.972
closed_volume 3800000 gross_profit 71; 347453582 SELL 160.972 closed_volume
1900000 gross_profit 35; 347453895 SELL 160.967 closed_volume 2000000
gross_profit −25.

Slice-volume correspondence with the live ledger row `close:308356352`
(USDJPY, entry 160.9685): the ledger's `ladder_rungs` record `volume_closed`
0.38 and 0.19 — exactly the broker's closed_volume 3800000 (0.38 lots) and
1900000 (0.19 lots). The ledger's rung attribution and its position_id are
both correct for account A.

Export B (account 49738376) contains 308356341 — the same-second, same-strategy
trade on a DIFFERENT broker account. Comparing the ledger against export B
yields an apparent mismatch that is an artifact of comparing across accounts,
not evidence of a wrong id. This makes the missing account-identity column the
PRIMARY AC2 defect (a reader joining against the wrong account's export sees a
phantom mismatch). See the AC2 diagnostic in the handoff.
