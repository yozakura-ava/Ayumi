"""Broker configuration — path anchoring for the canonical credential store.

RULE #2 (card a5f8db22 / C1): ``.env`` in the canonical main checkout is the
single credential source. The broker is its ONLY process reader, so all
broker paths anchor to one root:

    AYUMI_BROKER_ROOT (default ``~/projects/Ayumi``)

Runtime artifacts (ownership pid-lock, IPC socket) live under ``<root>/data/``
next to ``.token_refresh.lock`` — the same directory the credential probe and
TokenLifecycle's cross-process fcntl lock already serialize on.

This module is stdlib-only and shared by the broker service AND the client:
keeping it import-light is deliberate (see tests/unit/ctrader_broker/
test_failclosed.py — the consumer surface must not pull in the adapter
stack).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

#: Canonical checkout root fallback (this host; audit §4-6 path fix).
#: Derived from the home dir — the fresh-history import sanitized the
#: sanitized ``<user>``-style placeholder into the default, which broke
#: every consumer that runs without AYUMI_BROKER_ROOT set.
DEFAULT_BROKER_ROOT = str(Path.home() / "projects" / "Ayumi")

ROOT_ENV = "AYUMI_BROKER_ROOT"
SOCKET_ENV = "AYUMI_CTRADER_BROKER_SOCKET"
#: TokenLifecycle reads this per-call (Sprint 024) — the service pins it so
#: refresh serializes with the credential probe on the canonical lock.
TOKEN_LOCK_ENV = "AYUMI_TOKEN_LOCK_FILE"
#: Card adeb77e3: extra per-account credential store FILENAMES under
#: ``<root>/data/`` — comma/colon separated (e.g. ".credentials.ftmo").
#: Unset/empty → single-account (primary-only), field-identical composition
#: to the pre-adeb77e3 broker (legacy keys unchanged; additive snapshot
#: keys only).
ACCOUNT_STORES_ENV = "AYUMI_CTRADER_ACCOUNT_STORES"

#: Card d193bdd0: documented env FALLBACK for the optional symbol_id_map
#: hook. The hook is a BrokerConfig field first (``symbol_id_map``); when
#: the field is unset, this env var is parsed as the fallback so existing
#: deployments keep working (HR55). Explicit config always wins.
SYMBOL_ID_MAP_ENV = "AYUMI_SYMBOL_ID_MAP"

_logger = logging.getLogger(__name__)

DEFAULT_HOST = "demo.ctraderapi.com"
DEFAULT_PORT = 5035


# ── Per-account store registry (card adeb77e3) ─────────────────────────────

# KEY=value per-account store contract — mirrors
# scripts/ftmo_broker_validation.py::load_ftmo_credentials (first-= split,
# ``#`` comments and blank lines skipped, duplicate/unknown keys fail loud).
# The broker parses the SAME contract so one store file serves both
# consumers; adding keys here that the validation loader refuses would
# corrupt the shared file — never extend one side alone.
ACCOUNT_STORE_KV_REQUIRED: tuple[str, ...] = (
    "FTMO_CTRADER_CLIENT_ID",
    "FTMO_CTRADER_CLIENT_SECRET",
    "FTMO_CTRADER_ACCESS_TOKEN",
    "FTMO_CTRADER_ACCOUNT_ID",
)
ACCOUNT_STORE_KV_KNOWN: tuple[str, ...] = ACCOUNT_STORE_KV_REQUIRED + (
    "FTMO_CTRADER_REFRESH_TOKEN",
    "FTMO_CTRADER_HOST",
    "FTMO_CTRADER_SSL_PORT",
)


@dataclass(frozen=True)
class AccountStoreEntry:
    """Parsed per-account store snapshot (boot-time registry input).

    Secret fields (``client_secret``/``access_token``/``refresh_token``)
    live in memory only — never logged, never echoed. ``fmt`` records the
    store format actually parsed ("json" canonical / "keyvalue" FTMO).
    """

    name: str
    path: Path
    account_id: int
    client_id: str
    client_secret: str
    access_token: str
    refresh_token: str
    fmt: str


def account_store_names(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """Parse extra per-account store FILENAMES from the environment.

    ``AYUMI_CTRADER_ACCOUNT_STORES`` is comma/colon-separated; entries are
    stripped, empty chunks dropped, duplicates collapsed (a repeated
    filename is the same store, not a second account). Order is preserved —
    it is the registry order for the extra accounts.
    """
    env = os.environ if environ is None else environ
    names: list[str] = []
    for chunk in env.get(ACCOUNT_STORES_ENV, "").replace(":", ",").split(","):
        name = chunk.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


def parse_account_store_file(path: Path) -> AccountStoreEntry:
    """Parse ONE per-account store file (canonical JSON or KEY=value).

    Fail-closed posture (mirrors the validation loader): the store must
    exist, be mode 0600 (a world-readable secret file never becomes an
    account), and carry a usable integer ``account_id``. JSON is tried
    first (canonical CredentialManager format); otherwise the KEY=value
    contract above is parsed line-by-line with the SAME loud-refusal rules
    (malformed line, unknown key, duplicate key, missing required keys —
    each naming path and line number, never echoing values).

    Raises:
        FileNotFoundError: store absent.
        PermissionError: store mode is not 0600.
        ValueError: malformed content, unknown/duplicate key, missing
            required keys, or a JSON store without an integer account_id.
    """
    if not path.is_file():
        raise FileNotFoundError(f"account store not found at {path}")
    observed_mode = path.stat().st_mode & 0o777
    if observed_mode != 0o600:
        raise PermissionError(
            f"account store {path} has mode {oct(observed_mode)} — refusing "
            "(must be 0600); fix with: chmod 600 <store>"
        )
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        raw_id = data.get("account_id")
        account_id: int | None
        try:
            account_id = int(raw_id) if raw_id is not None and not isinstance(
                raw_id, bool
            ) else None
        except (TypeError, ValueError):
            account_id = None
        if account_id is None:
            raise ValueError(
                f"account store {path}: JSON store carries no usable "
                "integer account_id"
            )
        return AccountStoreEntry(
            name=path.name,
            path=path,
            account_id=account_id,
            client_id=str(data.get("client_id", "")),
            client_secret=str(data.get("client_secret", "")),
            access_token=str(data.get("access_token", "")),
            refresh_token=str(data.get("refresh_token", "")),
            fmt="json",
        )

    parsed: dict[str, str] = {}
    first_seen_line: dict[str, int] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(
                f"account store {path} line {lineno}: malformed entry "
                "(expected KEY=value)"
            )
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key not in ACCOUNT_STORE_KV_KNOWN:
            # No echo of the offending text: a fat-fingered secret VALUE in
            # key position must never surface via logs/exceptions.
            raise ValueError(
                f"account store {path} line {lineno}: unknown key (known: "
                f"{', '.join(ACCOUNT_STORE_KV_KNOWN)})"
            )
        if key in parsed:
            raise ValueError(
                f"account store {path} line {lineno}: duplicate key {key!r} "
                f"(first seen on line {first_seen_line[key]})"
            )
        parsed[key] = value
        first_seen_line[key] = lineno
    absent = [k for k in ACCOUNT_STORE_KV_REQUIRED if k not in parsed]
    if absent:
        raise ValueError(
            f"account store {path} is missing required key(s): "
            f"{', '.join(absent)}"
        )
    return AccountStoreEntry(
        name=path.name,
        path=path,
        account_id=int(parsed["FTMO_CTRADER_ACCOUNT_ID"]),
        client_id=parsed["FTMO_CTRADER_CLIENT_ID"],
        client_secret=parsed["FTMO_CTRADER_CLIENT_SECRET"],
        access_token=parsed["FTMO_CTRADER_ACCESS_TOKEN"],
        refresh_token=parsed.get("FTMO_CTRADER_REFRESH_TOKEN", ""),
        fmt="keyvalue",
    )


def load_account_store(root: Path, name: str) -> AccountStoreEntry:
    """Resolve + parse one extra account store FILENAME under ``<root>/data/``.

    ``name`` must be a plain filename (no path separators, no ``..``) —
    the registry is anchored to ``<root>/data/`` and never follows caller
    supplied paths.
    """
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or ".." in name
    ):
        raise ValueError(
            f"invalid account store filename {name!r} — plain filename "
            f"under <root>/data/ only"
        )
    return parse_account_store_file(root / "data" / name)


def parse_symbol_id_map(raw: str | None) -> dict[int, tuple[str, int]] | None:
    """Parse the OPTIONAL broker-config ``symbol_id_map`` (cards a1407a58,
    d193bdd0).

    Format: comma-separated ``symbolId:NAME:lotSize`` triples, e.g.
    ``"4:USDJPY:100000,7:XAUUSD:100"``. Behaviour choice (d193bdd0):
    the hook is a BrokerConfig field first; ``AYUMI_SYMBOL_ID_MAP`` is a
    documented env FALLBACK so existing deployments keep working.

    Applied by ``get_open_positions`` ONLY after the catalog and the
    bounded per-symbol retry both miss; its use is loud-logged there.
    Absent/empty (default) = current behavior. Parse errors are loud and
    skip the offending triple (fail-open on CONFIG, never on wire data).
    """
    if not raw or not raw.strip():
        return None
    mapping: dict[int, tuple[str, int]] = {}
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(":")
        if len(parts) != 3:
            _logger.warning(
                "broker config symbol_id_map: malformed triple %r — skipped "
                "(expected symbolId:NAME:lotSize)",
                chunk,
            )
            continue
        try:
            sid = int(parts[0])
            lot = int(parts[2])
        except ValueError:
            _logger.warning(
                "broker config symbol_id_map: non-numeric id/lot in %r — skipped",
                chunk,
            )
            continue
        name = parts[1].strip().upper()
        if not name or lot <= 0:
            _logger.warning(
                "broker config symbol_id_map: unusable triple %r — skipped",
                chunk,
            )
            continue
        mapping[sid] = (name, lot)
    if not mapping:
        _logger.warning(
            "broker config symbol_id_map: no usable triples — hook disabled"
        )
        return None
    _logger.info(
        "broker config symbol_id_map: %d override(s) loaded %s",
        len(mapping),
        sorted(mapping),
    )
    return mapping


def default_root(environ: dict[str, str] | None = None) -> Path:
    """Resolve the canonical broker root."""
    env = os.environ if environ is None else environ
    return Path(env.get(ROOT_ENV, DEFAULT_BROKER_ROOT))


def default_socket_path(environ: dict[str, str] | None = None) -> Path:
    """Resolve the IPC socket path (env override, else ``<root>/data/``)."""
    env = os.environ if environ is None else environ
    override = env.get(SOCKET_ENV)
    if override:
        return Path(override)
    return default_root(environ) / "data" / "ctrader-broker.sock"


@dataclass(frozen=True)
class BrokerConfig:
    """All broker paths and tuning knobs, anchored to one canonical root."""

    root: Path = field(default_factory=default_root)
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    socket_path: Path | None = None  # None → root/data/ctrader-broker.sock
    # Supervisor cadence (seconds)
    watch_interval_s: float = 2.0
    token_check_interval_s: float = 300.0
    poll_timeout_s: float = 0.5

    # Reconnect strategy passthrough (ReconnectStrategy defaults otherwise)
    reconnect_base_s: float = 1.0
    reconnect_cap_s: float = 60.0
    #: Transient errors retry with capped backoff essentially forever;
    #: hitting this many attempts (~7 days at the 60s cap) exits loud (2).
    reconnect_max_attempts: int = 10_000

    # IPC / upstream query timeouts
    positions_timeout_s: float = 8.0
    ipc_max_clients: int = 32

    # CB2: positions streaming push cadence (card d7776922).
    positions_push_interval_s: float = 5.0
    # Card 49ede470: spot feed source wired into the hub (bar/tick fanout).
    # Defaults mirror the live writer unit (6 symbols @ M15/M30/H1).
    feed_symbols: tuple[str, ...] = (
        "EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "ETHUSD",
    )
    feed_timeframes: tuple[int, ...] = (15, 30, 60)

    # Card d193bdd0: optional symbol-catalog override map, id → (name,
    # lot_size). None (default) = hook disabled. ``from_env`` fills it from
    # the documented ``AYUMI_SYMBOL_ID_MAP`` env FALLBACK; an explicitly
    # set config value always wins over the env var.
    symbol_id_map: dict[int, tuple[str, int]] | None = None

    # ── Derived paths (canonical root anchored) ────────────────────────────

    @property
    def env_path(self) -> Path:
        """Canonical credential store — the ONLY store the broker reads."""
        return self.root / ".env"

    @property
    def resolved_socket_path(self) -> Path:
        if self.socket_path is not None:
            return self.socket_path
        return self.root / "data" / "ctrader-broker.sock"

    @property
    def pid_lock_path(self) -> Path:
        """Session-ownership flock (``data/*.pid`` — gitignored)."""
        return self.root / "data" / "ctrader-broker.pid"

    @property
    def token_lock_path(self) -> Path:
        """Canonical cross-process token-refresh lock (Sprint 024)."""
        return self.root / "data" / ".token_refresh.lock"

    # ── Process-env pinning ─────────────────────────────────────────────────

    def apply_process_env(self, environ: dict[str, str] | None = None) -> None:
        """Pin TokenLifecycle's lock file to the canonical path.

        TokenLifecycle resolves ``AYUMI_TOKEN_LOCK_FILE`` at call time; a
        broker running from a worktree would otherwise create a second,
        unserialized refresh lock inside the worktree's data/. Pinning here
        keeps refresh serialization on the canonical lock file that the
        credential probe uses (RULE #2 companion).
        """
        env = os.environ if environ is None else environ
        env[TOKEN_LOCK_ENV] = str(self.token_lock_path)

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "BrokerConfig":
        """Build config from process env (host/port overridable for tests).

        Card d193bdd0: also applies the documented ``AYUMI_SYMBOL_ID_MAP``
        env FALLBACK into ``symbol_id_map`` when the caller did not set the
        field directly (explicit config always wins).
        """
        env = os.environ if environ is None else environ
        root = default_root(environ)
        socket_override = env.get(SOCKET_ENV)
        return cls(
            root=root,
            host=env.get("AYUMI_CTRADER_HOST", DEFAULT_HOST),
            port=int(env.get("AYUMI_CTRADER_PORT", str(DEFAULT_PORT))),
            socket_path=Path(socket_override) if socket_override else None,
            symbol_id_map=parse_symbol_id_map(env.get(SYMBOL_ID_MAP_ENV)),
        )
