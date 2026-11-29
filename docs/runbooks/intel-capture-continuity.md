# Runbook — intel capture-continuity checker (S1-A2, card 68d3ecee)

Spec: `docs/specs/ayumi-intel-1.1.2.md` REQ ayumi-intel-14 (capture-fidelity
invariant: capture row before analysis; standalone continuity checker
outside the agent process). Ship state: unit FILES staged in-repo, NOT
installed. Host enablement is an owner-gated follow-up.

## What runs

- `deploy/systemd/ayumi-intel-continuity-check.service` — oneshot:
  `python -m intel_capture.continuity_checker --db <store>`
- `deploy/systemd/ayumi-intel-continuity-check.timer` — 5-min cadence,
  `Persistent=true`, user-scope (`systemctl --user`).

The checker attaches to the quarantine capture store
(`data/intel_capture/raw_capture.duckdb`) READ-ONLY and never runs
inside the gateway agent process. Concurrency reality (DuckDB 2.0): the
writer holds an EXCLUSIVE file lock for its connection's whole lifetime,
so while a capture-writer session is open a cross-process read-only
attach FAILS (IOException: conflicting lock) — the store's fcntl
single-writer lock does not shield readers. The checker retries 3 times
(0.5 s apart) and, if a writer session is still open, exits 1 with JSON
`reason=lock_contention`. Keep writer sessions short (open → insert →
close).

## Exit codes

| code | meaning |
|---|---|
| 0 | clean — message_id continuity holds, no alarm |
| 2 | ALARM — sequence gap(s); JSON on stdout names them |
| 1 | error — store unreadable/unexpected; checker could not run (`reason=lock_contention` when an open writer session held the file lock) |

## Machine-readable output (stdout JSON)

```json
{
  "checker": "intel_capture.continuity_checker",
  "checked_at": "<iso8601>",
  "db": "<path>",
  "status": "clean | gaps | error",
  "groups": [
    {"platform": "telegram", "group_id": "...", "min_message_id": 1,
     "max_message_id": 42, "message_count": 42, "gaps": [], "gap_count": 0}
  ],
  "gap_count": 0
}
```

On writer-lock contention the error JSON additionally carries
`"reason": "lock_contention"` (exit 1 only).

Privacy: the checker reads key columns only (platform, group_id,
message_id); output carries ids and counts — never raw_text, media, or
poster identities (NFR-4).

## Activation (OWNER-GATED — do not run during builds)

```bash
mkdir -p ~/.config/systemd/user
cp /home/<user>/projects/Ayumi/deploy/systemd/ayumi-intel-continuity-check.service \
   /home/<user>/projects/Ayumi/deploy/systemd/ayumi-intel-continuity-check.timer \
   ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ayumi-intel-continuity-check.timer
systemctl --user list-timers 'ayumi-intel-continuity-check*'
```

Manual one-shot (any time, safe): `systemctl --user start
ayumi-intel-continuity-check.service` — or directly:
`cd /home/<user>/projects/Ayumi && PYTHONPATH=src
.venv/bin/python -m intel_capture.continuity_checker --db
data/intel_capture/raw_capture.duckdb`.

## Alarm triage (exit 2)

A gap = an integer message_id missing inside the captured [min, max]
range for a group — the capture-fidelity invariant says every captured
message must have a row before analysis, so a hole means the reader
missed or silently dropped a window.

1. Read the JSON `groups[].gaps` for the missing ids.
2. Check reader health at the gap timestamps: reader process uptime,
   Telegram poll errors, debounce batching drops (REQ-14 batching [P]).
3. Inspect the store for the neighbours (revisions/edits are NOT gaps —
   the checker counts distinct base message ids; edits/tombstones do not
   false-alarm).
4. Backfill the missing window through the capture path (backfill import
   is idempotent on the same key, REQ-4); re-run the checker to confirm
   clean.
5. If the gap was real platform numbering (rare Telegram id jumps),
   record it in the digest notes — do NOT widen the checker's alarm
   criteria without a spec amendment (drift fails review).

Exit 1 triage: the checker could not read the store.

- `reason=lock_contention` — an open capture-writer session held the
  DuckDB file lock; the checker's 3 retries (0.5 s apart) did not ride
  it out. EXPECTED during an open writer session — no action; retry
  after the writer closes, or wait for the next timer tick (the tick
  after close reports normally). Persistent lock_contention across many
  ticks means a stuck writer holds the store: check the writer process,
  then escalate to the owner.
- other exit 1 — check the path exists and the file is a capture store
  (table `raw_capture`). Never "fix" this by widening read permissions
  on quarantine data; escalate to the owner instead.

## Disable / rollback

```bash
systemctl --user disable --now ayumi-intel-continuity-check.timer
rm ~/.config/systemd/user/ayumi-intel-continuity-check.{service,timer}
systemctl --user daemon-reload
```

## Security notes

- The checker is a pure reader: no link-following, no file execution, no
  shell-out on content. raw_text/media are DATA only.
- Keep timer cadence changes review-gated (default 5 min); the alarm is
  only as good as its independence from the agent process — never move
  this into a gateway task.
