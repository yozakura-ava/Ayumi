# PROVENANCE — vendored ctrader_open_api wheel

Card: dd6018e8-487c-4cc5-9e5e-357562e10806 ([BUILD] ctrader-open-api protobuf
HIGH-CVE remediation) · Built 2026-11-13 by tsubaki · Lane: BQES-SH.

## Artifact

`ctrader_open_api-0.9.2.post1-py3-none-any.whl`
sha256: `f3d6c1a220c8c5b82b5058f859078c4eb197c297baf0c31050dbbeae64679413`

## Upstream source

`ctrader-open-api==0.9.2` from PyPI (still the latest upstream release — no
upstream remediation exists as of 2026-11-13).
Upstream wheel sha256: `dd163d9c590b264196146cc3fb2e3daf42d7331148ab9b15e03dfa0685f0fc53`
(PyPI JSON API, `urls[].digests.sha256` cross-checked against the pip download).

## What was changed (complete delta)

CODE BYTES ARE IDENTICAL to the upstream wheel. The only delta is metadata:

1. `Version:` `0.9.2` → `0.9.2.post1` (PEP 440 post-release; makes the
   remediated artifact identifiable in any resolver output).
2. `ctrader_open_api-0.9.2.dist-info/` renamed to `ctrader_open_api-0.9.2.post1.dist-info/`.
3. Four `Requires-Dist` lines rewritten (security pins; see table).
4. `RECORD` regenerated with correct hashes/sizes for the renamed metadata.

## Why (the m0 audit forced more than the protobuf pin)

Owner's security bar is absolute: no version with an unpatched HIGH/CRITICAL
CVE enters the tree. ctrader-open-api 0.9.2 exact-pins Twisted 24.3.0 (5 HIGH
CVEs, fixes ≤26.10.0), pyOpenSSL 24.1.0 (1 HIGH, fix 26.0.0) and
protobuf 3.20.1 (3 HIGH, fixes ≥6.33.5). Full audit:
workspace `data/bqes2/dd6018e8-487c-4cc5-9e5e-357562e10806/sibling-pin-audit.md`.

| Upstream pin | Remediated floor | Reason |
|---|---|---|
| `Twisted (==24.3.0)` | `Twisted[tls] (>=26.10.0)` | 5 HIGH CVEs at 24.3.0; the `tls` extra is REQUIRED — Twisted 26 split TLS deps (pyopenssl, service-identity) out of core; without it `import ctrader_open_api` fails on `service_identity`. |
| `pyOpenSSL (==24.1.0)` | `pyOpenSSL (>=26.0.0)` | CVE-2026-27459 (HIGH, DTLS cookie-callback buffer overflow). |
| `protobuf (==3.20.1)` | `protobuf (>=6.33.5)` | CVE-2022-1941, CVE-2025-4565, CVE-2026-0994 (all HIGH). 6.33.5 is the last-fix floor from the sweep ruling. |
| `requests (==2.32.3)` | `requests (>=2.33.0)` | Below-bar (2 MODERATE) — bumped defensively in the same artifact. |
| `inputimeout (==1.0.4)` | unchanged | OSV-clean at the pin. |

## Verification performed (2026-11-13, py3.14.4 host lane)

- 3.20-era generated `_pb2` stubs import and binary-roundtrip cleanly under
  protobuf **6.33.5 AND 7.36.2** — no stub regeneration required (approach A
  evidence tested and rejected as unnecessary).
- `Client(EndPoints.PROTOBUF_LIVE_HOST, 5035, TcpProtocol())` constructs under
  Twisted 26.10.0 (no connect — no network).
- Fresh `pip install` of this wheel resolves: protobuf 7.36.2, Twisted 26.10.0,
  pyOpenSSL 26.4.0, requests 2.34.2, service-identity 26.1.0, cryptography
  50.0.2 — **zero OSV records on every resolved package**.
- Raw evidence: workspace `data/bqes2/dd6018e8-487c-4cc5-9e5e-357562e10806/`
  (`compat-evidence.md`, `m1-compat-final.json`, `m1-wheel-verify.json`,
  `m1-resolved-osv.json`).

## Reproducing this wheel

Deterministic procedure (from the upstream wheel only):

1. `pip download ctrader-open-api==0.9.2 --no-deps -d <dir>` and verify the
   upstream sha256 above.
2. Rewrite the four `Requires-Dist` lines (table above) and the `Version:` line
   in `ctrader_open_api-0.9.2.dist-info/METADATA`; rename the dist-info dir to
   `ctrader_open_api-0.9.2.post1.dist-info`.
3. Regenerate `RECORD` (sha256 urlsafe-b64 unpadded, byte sizes; RECORD row
   itself carries no hash).

## Removal condition

When upstream publishes a release whose dependency metadata is bar-clean
(protobuf ≥6.33.5, Twisted ≥26.10.0 with TLS extra, pyOpenSSL ≥26.0.0), delete
this vendored artifact and point `requirements.txt` at the upstream release.
