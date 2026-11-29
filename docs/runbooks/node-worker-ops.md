# Node Worker Ops Runbook (ava-worker-local)

**Created:** 2026-10-01 (from XAUUSD pivot launch-night findings) · **Owner:** Ava
**Scope:** Operating the node worker container (`ava-worker`) that hosts tournament runs, TTS, ComfyUI. Companion to `tournament-and-strategy-testing.md`.

## Topology (verified 2026-10-01)

- The node runs **its own Docker daemon** — NOT the gateway's. Gateway `docker ps` shows honcho/ollama/ei-proxy; node shows ava-worker/ava-voice-tts/comfyui. Never assume `docker cp` from the gateway reaches node containers (fails: "No such container").
- Node exec runs **inside the ava-worker container** (PID 1 = start-worker.sh): no cron, no systemd, no `crontab` binary. Scheduling node actions from inside is impossible — schedule gateway-side (OpenClaw automations with headless script payloads, `exec({host:'node'})`).
- Container restart policies: `ava-worker` = unless-stopped (auto-restarts on reboot); `ava-voice-tts` = no (stays down until started deliberately).

## Network isolation (verified 2026-10-01)

The ava-worker container **cannot reach the gateway** by any of: tailnet IPs (100.x), docker-bridge gateway IP (172.21.0.1 — firewall), or gateway public IP. Outbound **internet works** (github 200).

**File transfer to the node — use the fork-branch pattern:**
1. Gateway: export artifact to parquet/CSV in /tmp.
2. Gateway: push to a temp branch on `yozakura-ava/Ayumi` via plumbing (no working-tree touch):
   `git hash-object -w <file>` → temp-index `read-tree main` + `update-index --cacheinfo` → `write-tree`/`commit-tree` → `push origin <commit>:refs/heads/data/<name>` with `GIT_SSH_COMMAND="ssh -i /root/.ssh/id_ed25519_github -o IdentitiesOnly=yes"`.
3. Node: `git fetch origin <branch>` then `git show origin/<branch>:<path> > /tmp/<file>`.
4. Import; then **delete the temp branch**.
(13MB parquet ≈ fine; file_write tool's 16MB base64 cap would drag the payload through model context — avoid.)

## Tournament launch gotchas (2026-10-01)

- **`run_tournament.py --timeframe` allowlists only H1/M15** in the repo. M3/M5/M30 blocked at argparse. Node ops copy was patched (one line: `choices=["M3","M5","M15","M30","H1"]`); repo fix pending card `faf8705b-9ddc-4168-934a-b47518bb340f`. Until it merges, re-patch fresh clones.
- **`--strategies` is `nargs="+"`** — space-separated ids, NOT comma strings (comma string is treated as one id → KeyError).
- **Node smoke may raise TournamentNoSignals on USDJPY** (same fail-loud guard as host) — documented as known; validate wiring instead with a short real window (e.g. `--symbol XAUUSD --timeframe H1 --window 2022-02-01:2022-04-01 --strategies srmr_plus` → expect `TOURNAMENT_OK rows=1`).
- **Node clone carries uncommitted drift** (5 files +504/-36 as of 2026-10-01, pre-existing) — audit before trusting `git diff` there; flagged in card `faf8705b`.
- Launch pattern: per-TF processes in parallel (8 cores / 39GB), nohup setsid orchestrator, scorecards to `data/tournament/`, judge progress by `ps` + scorecard files only (logs buffered). Current staged run: lead-4 strategies × M3/M5/M15/M30/H1, window 2022-01-15:2026-07-01.

## GPU management (verified 2026-10-01)

- **ava-voice-tts eager-loads Chatterbox at boot**: container start alone consumes ~3.5GB VRAM in ~45s with zero requests; weights stay resident; `docker stop` releases immediately.
- **Zombie CUDA contexts** (nvidia-smi pid `[Not Found]`, memory N/A) survive process death; `nvidia-smi -r` is blocked (primary GPU). Only a **node reboot** clears them. Reboot is safe for tournaments when no run is active (check `ps aux | grep run_tournament` first); ava-worker auto-restarts; TTS stays down (its 07:30–09:30 EDT window is gateway automation `tts-window-start`/`tts-window-stop`, declaration keys `tts-window-20261001`/`tts-window-stop-20261001`).
- ComfyUI container also holds GPU when up — separate from the audio line.

## Reboot checklist

1. Confirm no active tournament (`ps aux | grep run_tournament` on node).
2. Reboot; on return verify: `uptime`, `nvidia-smi` (zombie cleared), `docker ps` (ava-worker Up), offload `worker_runner.py` polling.
3. TTS stays down until its window; no manual start needed.
