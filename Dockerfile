# Serving Plane API image — multi-stage, non-root, pinned bases.
# Default runtime is the safe-boot path: regex PII detector, no on-prem model
# onboarded (the pool boots empty), no GPU, no network, no API keys. On-prem
# endpoints are onboarded at runtime; every LLM call egresses via LiteLLM.
#
# EXTRAS build-arg controls which optional dependency groups are installed:
#   "observability,postgres,switchyard" (default) — Langfuse export + Postgres store
#                                         + NVIDIA Switchyard (~28 MB; inert while
#                                         routing.switchyard.mode is off, the default)
#   "observability,postgres"            — without Switchyard (the lint then rejects
#                                         switchyard.mode != off)
#   ""                                  — lean API (smallest image)
#   "observability,postgres,presidio"   — + Presidio (downloads the spaCy model);
#                                         required for SP_PII_DETECTION=presidio
ARG PYTHON_VERSION=3.12

# ---- builder ---------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

# uv: fast, reproducible installs from the committed lockfile.
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# `postgres` (asyncpg) is included by default so the multi-tenant store can use
# the shared Langfuse Postgres via DATABASE_URL; dev/tests fall back to SQLite.
ARG EXTRAS="observability,postgres,switchyard"

# Copy only what's needed to resolve/install deps first, so the (slow) dep
# layer caches across source-only changes.
COPY pyproject.toml uv.lock ./
# Build the extra flags: "a,b" -> "--extra a --extra b"
RUN EXTRA_FLAGS=""; \
    for e in $(echo "${EXTRAS}" | tr ',' ' '); do EXTRA_FLAGS="$EXTRA_FLAGS --extra $e"; done; \
    uv sync --frozen --no-install-project ${EXTRA_FLAGS}

# Now the source, then install the project itself into the venv.
COPY app/ ./app/
COPY config/ ./config/
# Only what /api/traffic needs at runtime (app/api/ui_routes.py imports
# tests.traffic.generator, which reads tests/personas.yaml): not the test suite.
COPY tests/__init__.py tests/personas.yaml ./tests/
COPY tests/traffic/ ./tests/traffic/
RUN EXTRA_FLAGS=""; \
    for e in $(echo "${EXTRAS}" | tr ',' ' '); do EXTRA_FLAGS="$EXTRA_FLAGS --extra $e"; done; \
    uv sync --frozen ${EXTRA_FLAGS}

# Presidio's AnalyzerEngine loads a spaCy pipeline at construction time and the
# model is NOT a pip dependency — without this the presidio build installs
# cleanly and then dies on the first request with OSError: [E050] Can't find
# model 'en_core_web_lg'. Only paid for when presidio is actually requested.
# `spacy download` shells out to pip, which a uv-built venv does not contain,
# so seed pip into the venv first.
RUN case ",${EXTRAS}," in \
      *,presidio,*) uv pip install --python /app/.venv/bin/python pip \
                    && /app/.venv/bin/python -m spacy download en_core_web_lg ;; \
      *) echo "presidio extra not requested; skipping spaCy model" ;; \
    esac

# ---- runtime ---------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm AS runtime

# curl for the HEALTHCHECK; tini for correct signal handling as PID 1.
RUN apt-get update && apt-get install -y --no-install-recommends curl tini \
    && rm -rf /var/lib/apt/lists/*

# Non-root runtime user.
RUN groupadd --system app && useradd --system --gid app --home /app app

WORKDIR /app

# The venv + source. WORKDIR is the repo root so config/*.yaml and
# tests/personas.yaml (the /api/traffic live-fire generator, Phase 7) resolve
# via their cwd-relative paths.
COPY --from=builder --chown=app:app /app /app

# B148: the release this image is, reported by /health as `version` (and
# `commit`, only when passed). Empty by default: /health then omits the key.
#   docker build --build-arg RELEASE_VERSION=0.50.0 [--build-arg RELEASE_COMMIT=<sha>] .
ARG RELEASE_VERSION=""
ARG RELEASE_COMMIT=""
ENV ROUTEFORGE_VERSION=${RELEASE_VERSION} \
    ROUTEFORGE_COMMIT=${RELEASE_COMMIT}

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    # Safe-boot defaults; override via compose/Helm/K8s env. regex needs no
    # model download; presidio needs an image built with the presidio extra.
    SP_PII_DETECTION=regex \
    SP_SERVER_PORT=8080

USER app
EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=3s --start-period=20s --retries=5 \
    CMD curl -fsS "http://127.0.0.1:${SP_SERVER_PORT:-8080}/health" || exit 1

ENTRYPOINT ["tini", "--"]
# Honor SP_SERVER_PORT (Helm sets it from servingPlane.server.port) so the port
# uvicorn binds, the healthcheck, and the probes never diverge. Defaults to 8080.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${SP_SERVER_PORT:-8080}"]
