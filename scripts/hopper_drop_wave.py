#!/usr/bin/env python3
"""Gateway-side hopper queue drop-path helper (card 929ae3b9).

Two cooperating modes, ONE file (deployed identically on xeon and the
worker node):

Gateway side (default) — validate an envelope locally, then hand it to the
node-side receiver over HTTP (Tailscale, port 8877 — the ACL-allowed port
with migration precedent; gateway->node ssh does not exist):

    python3 scripts/hopper_drop_wave.py <envelope.json>            # drop
    python3 scripts/hopper_drop_wave.py <envelope.json> --probe    # validate on node, no write
    python3 scripts/hopper_drop_wave.py <envelope.json> --dry-run  # validate locally only
    python3 scripts/hopper_drop_wave.py --upload <local-file> --dir exports

Node side (--serve) — the receiver daemon (no cron/systemd; detached launch,
documented teardown):

    setsid nohup python3 scripts/hopper_drop_wave.py --serve \
        >> logs/hopper_drop_receiver.log 2>&1 < /dev/null &

Endpoints (strictly scoped writes — the queue's pending/ dir is
orchestrator-owned; this receiver never edits existing envelopes):
  POST /drop   validate + atomic-create data/hopper-queue/pending/<wave_id>.json (409 on exists)
  POST /probe  validate only, verdict JSON, no write
  PUT  /upload?name=<file>&dir=<exports|grids|spreads>[&overwrite=1]
               data provisioning (bar CSVs, frozen grids, spread stats); md5
               verified when X-MD5 header present; 32MB cap; no path escapes
  GET  /       status JSON (queue depth, written files)

This file carries its own copy of the envelope validation rules (mirrors
``forex_bot.hopper.runner.validate_entry``; the runner remains the final
authority at claim time).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
QUEUE_DIR = REPO_ROOT / "data" / "hopper-queue"
UPLOAD_DIRS = {
    "exports": REPO_ROOT / "data" / "exports" / "market_bars_deep",
    "grids": QUEUE_DIR / "grids",
    "spreads": REPO_ROOT / "data" / "spreads",
}
NODE_URL = "http://100.71.156.95:8877"
MAX_JSON_BYTES = 262_144
MAX_UPLOAD_BYTES = 33_554_432
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_envelope(entry: dict, repo_root: Path = REPO_ROOT) -> str | None:
    """Error string if invalid, else None (mirrors runner.validate_entry)."""
    if not isinstance(entry, dict):
        return "envelope must be a JSON object"
    for field in ("wave_id", "grid", "data_dir"):
        if not entry.get(field):
            return f"missing required field: {field}"
    if not all(c.isalnum() or c in "-_" for c in str(entry["wave_id"])):
        return "wave_id must be a slug ([A-Za-z0-9_-])"
    grid = entry["grid"]
    if not isinstance(grid, dict) or not ("path" in grid or "inline" in grid):
        return 'grid must be {"path": ...} or {"inline": ...}'
    if "path" in grid:
        p = Path(str(grid["path"]))
        if p.is_absolute() or ".." in p.parts:
            return f"grid path must be repo-relative without '..': {grid['path']}"
        if not (repo_root / p).is_file():
            return f"grid path not found under repo root: {grid['path']}"
    dd = Path(str(entry["data_dir"]))
    if dd.is_absolute() or ".." in dd.parts:
        return f"data_dir must be repo-relative without '..': {entry['data_dir']}"
    if not (repo_root / dd).is_dir():
        return f"data_dir not found under repo root: {entry['data_dir']}"
    sym = entry.get("symbol")
    if sym is not None and not (
        isinstance(sym, str) and sym.isalnum() and sym == sym.upper()
    ):
        return "symbol must be an uppercase alphanumeric instrument code (e.g. GBPUSD)"
    return None


def _safe_target(base: Path, name: str) -> Path | None:
    """Containment-checked path under base, or None."""
    if not _NAME_RE.match(name) or ".." in name:
        return None
    target = (base / name).resolve()
    if not str(target).startswith(str(base.resolve()) + "/"):
        return None
    return target


class _Handler(BaseHTTPRequestHandler):
    server_version = "HopperDrop/1"

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 — http.server API
        pending = sorted(p.name for p in QUEUE_DIR.glob("pending/*.json"))
        self._json(200, {
            "service": "hopper-drop-receiver",
            "repo_root": str(REPO_ROOT),
            "pending_count": len(pending),
            "pending": pending,
            "upload_dirs": {k: str(v) for k, v in UPLOAD_DIRS.items()},
        })

    def do_POST(self) -> None:  # noqa: N802 — http.server API
        if self.path.rstrip("/") not in ("/drop", "/probe"):
            self._json(404, {"error": f"unknown endpoint {self.path}"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_JSON_BYTES:
            self._json(413, {"error": f"envelope too large: {length} > {MAX_JSON_BYTES}"})
            return
        try:
            entry = json.loads(self.rfile.read(length))
        except json.JSONDecodeError as exc:
            self._json(400, {"error": f"invalid JSON: {exc}"})
            return
        err = validate_envelope(entry, REPO_ROOT)
        verdict = {
            "valid": err is None, "error": err,
            "wave_id": entry.get("wave_id") if isinstance(entry, dict) else None,
        }
        if err or self.path.rstrip("/") == "/probe":
            self._json(200 if not err else 422, {"mode": self.path.strip("/"), **verdict})
            return
        target = QUEUE_DIR / "pending" / f"{entry['wave_id']}.json"
        if target.exists():
            self._json(409, {"error": f"pending envelope already exists: {target.name}",
                             "hint": "queue writes are orchestrator-owned; remove it explicitly first"})
            return
        QUEUE_DIR.joinpath("pending").mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry, indent=2) + "\n")
        tmp.replace(target)  # atomic create — runner sees a complete envelope or none
        print(f"[hopper-drop] DROPPED {target.name} from {self.client_address[0]}", flush=True)
        self._json(201, {"mode": "drop", "dropped": str(target), **verdict})

    def do_PUT(self) -> None:  # noqa: N802 — http.server API
        parts = parse_qs(urlparse(self.path).query)
        name = (parts.get("name") or [""])[0]
        dirname = (parts.get("dir") or [""])[0]
        base = UPLOAD_DIRS.get(dirname)
        if base is None:
            self._json(404, {"error": f"unknown upload dir {dirname!r}; known: {sorted(UPLOAD_DIRS)}"})
            return
        target = _safe_target(base, name)
        if target is None:
            self._json(400, {"error": f"illegal upload name {name!r}"})
            return
        if target.exists() and (parts.get("overwrite") or ["0"])[0] != "1":
            self._json(409, {"error": f"exists: {target} (pass overwrite=1 to replace)"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD_BYTES:
            self._json(413, {"error": f"upload too large: {length} > {MAX_UPLOAD_BYTES}"})
            return
        want_md5 = self.headers.get("X-MD5")
        data = self.rfile.read(length)
        if want_md5:
            got = hashlib.md5(data).hexdigest()  # noqa: S324 — transfer integrity, not security
            if got != want_md5:
                self._json(422, {"error": f"md5 mismatch: got {got} want {want_md5}"})
                return
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
        print(f"[hopper-drop] UPLOADED {target} ({len(data)} bytes) from {self.client_address[0]}", flush=True)
        self._json(201, {"uploaded": str(target), "bytes": len(data),
                         "md5": hashlib.md5(data).hexdigest()})  # noqa: S324

    def log_message(self, fmt: str, *args: object) -> None:  # silence default stderr noise
        pass


def _serve(port: int) -> int:
    for d in (QUEUE_DIR / "pending", *UPLOAD_DIRS.values()):
        d.mkdir(parents=True, exist_ok=True)
    # S104: 0.0.0.0 is deliberate — the gateway reaches the receiver over the
    # tailnet IP (no ssh path exists); ACL-gated port with migration precedent.
    httpd = ThreadingHTTPServer(("0.0.0.0", port), _Handler)  # noqa: S104
    print(f"[hopper-drop] receiver listening on 0.0.0.0:{port} repo={REPO_ROOT}", flush=True)
    httpd.serve_forever()
    return 0


def _post(url: str, data: bytes, method: str = "POST", md5: str | None = None) -> tuple[int, dict]:
    req = Request(url, data=data, method=method)  # noqa: S310 — fixed tailnet URL scheme
    req.add_header("Content-Type", "application/json")
    if md5:
        req.add_header("X-MD5", md5)
    with urlopen(req, timeout=120) as resp:  # noqa: S310 — fixed tailnet host
        return resp.status, json.loads(resp.read())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("envelope", nargs="?", type=Path, help="envelope JSON to drop")
    ap.add_argument("--probe", action="store_true", help="validate on the node without writing")
    ap.add_argument("--dry-run", action="store_true", help="validate locally only; no network")
    ap.add_argument("--serve", action="store_true", help="run the node-side receiver")
    ap.add_argument("--port", type=int, default=8877)
    ap.add_argument("--url", default=NODE_URL, help="receiver base URL")
    ap.add_argument("--upload", type=Path, help="data file to PUT (with --dir)")
    ap.add_argument("--dir", choices=sorted(UPLOAD_DIRS), help="upload target dir key")
    ap.add_argument("--name", help="remote basename for --upload (default: local name)")
    ap.add_argument("--overwrite", action="store_true", help="allow replacing an existing upload")
    args = ap.parse_args(argv)

    if args.serve:
        return _serve(args.port)

    if args.upload is not None or args.dir is not None:
        if args.upload is None or args.dir is None or not args.upload.is_file():
            print("FATAL: --upload needs --dir and an existing file", file=sys.stderr)
            return 2
        data = args.upload.read_bytes()
        md5 = hashlib.md5(data).hexdigest()  # noqa: S324 — transfer integrity
        name = args.name or args.upload.name
        url = (f"{args.url}/upload?name={name}&dir={args.dir}"
               + ("&overwrite=1" if args.overwrite else ""))
        status, resp = _post(url, data, method="PUT", md5=md5)
        print(f"PUT {name} -> {args.dir}: HTTP {status}: {json.dumps(resp)}")
        return 0 if status == 201 else 1

    if args.envelope is None:
        ap.print_usage()
        return 2
    try:
        entry = json.loads(args.envelope.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        print(f"FATAL: unreadable envelope: {exc}", file=sys.stderr)
        return 2
    err = validate_envelope(entry, REPO_ROOT)
    if err:
        print(f"INVALID envelope: {err}", file=sys.stderr)
        return 2
    payload = json.dumps(entry).encode()
    if args.dry_run:
        print(f"VALID envelope (dry-run, nothing sent): wave_id={entry['wave_id']}")
        return 0
    endpoint = f"{args.url}/{'probe' if args.probe else 'drop'}"
    status, resp = _post(endpoint, payload)
    print(f"{endpoint} -> HTTP {status}: {json.dumps(resp)}")
    return 0 if status in (200, 201) else 1


if __name__ == "__main__":
    raise SystemExit(main())
