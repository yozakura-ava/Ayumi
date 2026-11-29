# RSI tournament runner image — card 1a08aed2 (Stage B precondition).
# Authorised by Owner ruling 2026-11-10: tournament CLI preinstalled.
# BUILD-ONLY: never pushed to a registry by the builder; Rin reviews,
# any push is a separate human-approved action.
#
# Purpose: the host has no Python wheels (cycle-001 F4), so HR5
# category-scoped pytest runs INSIDE this image via
#   ~/.openclaw/workspace/scripts/cpu_guard.sh riko -- docker run ...
#
# Security posture: non-root user, pinned deps (requirements-rsi-runner.lock),
# no network secrets baked in, ENTRYPOINT is the tournament CLI help (safe)
# and the HEALTHCHECK re-runs that help path.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /work/ayumi

# Pinned runtime + test deps (== only).
COPY deploy/rsi-runner/requirements-rsi-runner.lock /tmp/requirements-rsi-runner.lock
RUN pip install --no-cache-dir -r /tmp/requirements-rsi-runner.lock \
    && rm /tmp/requirements-rsi-runner.lock

# Application + category-scoped test surface only (staged context:
# src/, tests/, pytest.ini, conftest.py, scripts/run_tournament.py).
COPY src/ ./src/
COPY tests/ ./tests/
COPY pytest.ini conftest.py ./
COPY scripts/run_tournament.py ./scripts/run_tournament.py

# Non-root runtime user.
RUN useradd --create-home --shell /usr/sbin/nologin runner \
    && chown -R runner:runner /work/ayumi
USER runner

# Tournament CLI preinstalled and healthy.
ENTRYPOINT ["python3", "scripts/run_tournament.py", "--help"]
HEALTHCHECK --interval=5m --timeout=30s --start-period=10s --retries=3 \
    CMD ["python3", "scripts/run_tournament.py", "--help"]

# HR5 in-image test scope (equivalent of scripts/run_test_scope.sh --unit,
# which cannot run on the wheel-less host).  Example:
#   docker run --rm --entrypoint python3 <image> -m pytest \
#       tests/tournament/test_f3_indicator_cache.py \
#       tests/tournament/test_indicator_cache.py