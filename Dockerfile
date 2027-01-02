# Base images come from ECR Public's mirror of the Docker Official Images, not
# Docker Hub: the deploy runner pulls anonymously, and Docker Hub answers that with
# 429 rate limits and 504s on auth.docker.io. Same images, same tags.
# ─── Stage 1: build the React SPA ────────────────────────────────────
FROM public.ecr.aws/docker/library/node:24.24.0-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS frontend-build
WORKDIR /app/frontend
COPY frontend/package*.json ./
# The npm WORKSPACES must exist before `npm ci`, or it cannot link them and any
# import of a local package fails the build. `canopy-ui` is also published to the
# registry and would resolve from there; `canopy-client` is local-only, so
# without its workspace the build fails with "Cannot find module 'canopy-client'".
# Copied separately from the rest of frontend/ so the dependency layer still
# caches on package.json alone in the common case.
COPY frontend/packages ./packages
RUN npm ci --ignore-scripts
COPY frontend/ ./
# Path prefix for the deployment (e.g. /canopy/ as a labs tenant). Defaults to
# "/" (root / GCP). Drives Vite base → import.meta.env.BASE_URL.
ARG VITE_BASE_PATH=/
# Django CSRF cookie name. Path-scoped per tenant on the shared labs host
# (csrftoken_canopy for /canopy) so writes send the right token; defaults to
# Django's "csrftoken" for the root deployment.
ARG VITE_CSRF_COOKIE_NAME=csrftoken
RUN VITE_BASE_PATH="$VITE_BASE_PATH" \
    VITE_CSRF_COOKIE_NAME="$VITE_CSRF_COOKIE_NAME" \
    npm run build


# ─── Stage 1a: carry the earlier builds' assets into this one ────────
# A page served by the previous build must still find its hashed scripts here,
# or a rolling deploy (and a tab left open across one) 404s its entry script and
# paints a black page — see frontend/scripts/carryAssets.mjs. Its own stage so
# the fetch never busts the SPA build's cache. CARRY_ASSETS_FROM is the live
# origin (empty: a local build carries nothing); CARRY_ASSETS_NONCE changes per
# deploy so this step re-runs instead of reusing an older fetch.
FROM frontend-build AS frontend-dist
ARG CARRY_ASSETS_FROM=
ARG CARRY_ASSETS_NONCE=
RUN if [ -n "$CARRY_ASSETS_FROM" ]; then \
      node scripts/carryAssets.mjs fetch "$CARRY_ASSETS_FROM" carried; \
    fi \
    && node scripts/carryAssets.mjs merge dist carried \
    && rm -rf carried


# ─── Stage 1b: build the public product site (site/, Astro) ─────────
# Static HTML served at / to signed-out visitors (config/public_site.py). Its own
# stage and lockfile: it shares nothing with the SPA, which is what lets it move
# to its own host later.
FROM public.ecr.aws/docker/library/node:24.24.0-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS site-build
WORKDIR /app/site
COPY site/package*.json ./
RUN npm ci --ignore-scripts
COPY site/ ./
RUN npm run build


# ─── Stage 2: Python runtime ─────────────────────────────────────────
# Pinned by release AND digest. The bare `3.13-slim` tag floats across Debian releases (it
# moved bookworm -> trixie), so what OS a rebuild got depended on the day. Trixie is
# deliberate: OpenSSL 3.5, which negotiates the post-quantum hybrid X25519MLKEM768, and
# Python's ssl module links the system libssl. Dependabot (docker ecosystem,
# .github/dependabot.yml) moves the digests; the node stages below are pinned the same way.
FROM public.ecr.aws/docker/library/python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# No Node or Claude Code CLI here: canopy-web makes no model calls of its own
# (agents run on runners), so there is no in-process `claude -p` backend.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first for better layer caching. canopy-web depends on the
# in-repo `canopy-runs` package (a uv path source — see [tool.uv.sources]), so
# copy it into the context and install via uv (which resolves path sources).
# From uv.lock, exactly: `uv pip install .` ignores the lock and takes the newest
# release of everything, so the image would run versions CI never tested.
# --no-default-groups: without it uv adds pyproject.toml's `dev` group, the test tools.
COPY pyproject.toml uv.lock ./
COPY packages/ ./packages/
# The canopy SDK's Python half (`dimagi-canopy`, import `canopy_sdk`) is the same
# kind of path source: apps/tokens imports the host grant contract from it.
COPY sdk/python/ ./sdk/python/
RUN pip install uv \
    && UV_PROJECT_ENVIRONMENT=/usr/local uv sync --frozen --inexact --no-install-project --no-default-groups

# Application code. This includes ./canopy when the deploy step has cloned the
# (private) canopy plugin into the build context — see deploy.sh. apps.system
# reads it at /app/canopy/plugins/canopy to render the /system catalog;
# settings' _resolve_canopy_plugin_path() locates it. When absent (local builds,
# missing token), the catalog degrades to an empty state with a warning.
COPY . .

# Built SPA from stage 1
COPY --from=frontend-dist /app/frontend/dist ./frontend/dist
# Built public site from stage 1b
COPY --from=site-build /app/site/dist ./site/dist

# Collect static assets so WhiteNoise can serve them.
# SECRET_KEY/DATABASE_URL aren't used by collectstatic; dummy values keep Django happy.
ENV DJANGO_SETTINGS_MODULE=config.settings.production
RUN SECRET_KEY=build-placeholder \
    DATABASE_URL=sqlite:///tmp/build.sqlite3 \
    ALLOWED_HOSTS=* \
    GOOGLE_OAUTH_CLIENT_ID=placeholder \
    GOOGLE_OAUTH_CLIENT_SECRET=placeholder \
    python manage.py collectstatic --noinput

# A gzipped copy beside every built file: WhiteNoise serves it to a browser that takes gzip
# (all of them), so the app's code is ~0.9 MB on the wire rather than ~3.3 MB. Made here, once,
# not per request. The original stays for a client that does not.
RUN python -m whitenoise.compress --quiet frontend/dist \
    && python -m whitenoise.compress --quiet site/dist \
    && ls frontend/dist/assets/index-*.js.gz > /dev/null

# The sha of the last commit that touched the laptop runner's own source, passed
# in by the deploy workflow (which needs fetch-depth: 0 to compute it). A runner
# reports the same quantity on its heartbeat and the supervisor alerts when they
# differ. Deliberately placed LATE: an ARG/ENV invalidates every layer below it,
# and this value changes on every runner commit — up top it would rebuild the
# whole image each time. Empty (local builds) disables the comparison.
ARG RUNNER_CODE_SHA=""
ENV RUNNER_CODE_SHA=$RUNNER_CODE_SHA
# Committer epoch of that same commit — the ordering the sha can't carry.
ARG RUNNER_CODE_COMMITTED_AT="0"
ENV RUNNER_CODE_COMMITTED_AT=$RUNNER_CODE_COMMITTED_AT
# The same pair for the CLOUD runner (runner/ec2), a different program on a
# different path — one sha cannot describe both, so RunnerOut serves whichever
# matches the row's kind. Same late placement, same empty-means-unknown rule.
ARG RUNNER_CLOUD_CODE_SHA=""
ENV RUNNER_CLOUD_CODE_SHA=$RUNNER_CLOUD_CODE_SHA
ARG RUNNER_CLOUD_CODE_COMMITTED_AT="0"
ENV RUNNER_CLOUD_CODE_COMMITTED_AT=$RUNNER_CLOUD_CODE_COMMITTED_AT
# The commit this image was built from: the release canopy reports its own errors
# with (apps/products/own_errors.py). It changes every build, so it goes last.
ARG CANOPY_RELEASE=""
ENV CANOPY_RELEASE=$CANOPY_RELEASE

EXPOSE 8000
# --ws-ping-interval 5: uvicorn sends a WebSocket ping every 5s. This IS the idle
# keepalive for long-lived sockets (runner control channel, supervisor + turn
# tails): the server→client traffic keeps the shared ALB from idle-closing the
# connection, and clients auto-pong. Proven live: a fully idle WS holds 90s+ with
# only these pings. (Erratic ~5-10s drops were once NOT the proxy but a channel
# layer whose blocking Redis reads timed out and killed the consumer; the layer is
# chosen in config/channel_layers.py.) --ws-ping-timeout 20 closes a peer that
# stops ponging.
# --no-access-log: uvicorn's access line carries the client address and the full
# path and query — a `/share/<token>` link, a `?ticket=` — into CloudWatch. No
# log line may (apps/common/log_redact.py); SLOW_REQUEST and the ALB cover timing.
# --timeout-keep-alive 620: the shared ALB keeps its connection to a task open
# for up to 600s idle (idle_timeout.timeout_seconds) and reuses it. uvicorn's
# default closes an idle connection after 5s, so the ALB sometimes sends a
# request down a connection the task is closing at that instant, and the caller
# gets a 502 the app never saw (access log: target_status "-", response time
# -1, a few ms of target time). The target must outlast the ALB, so the ALB is
# always the side that closes. Keep this above the ALB's idle timeout.
CMD ["uvicorn", "config.asgi:application", "--host", "0.0.0.0", "--port", "8000", \
     "--ws-ping-interval", "5", "--ws-ping-timeout", "20", "--no-access-log", \
     "--timeout-keep-alive", "620"]

# The DB TLS probe (config/db_tls.py): one extra connection with sslmode=verify-full and
# one `DB_TLS_PROBE alias=default ok=...` line in CloudWatch, backgrounded so it never
# delays or fails the boot. `exec "$@"` then runs the CMD above, so uvicorn stays PID 1 and
# still receives ECS's SIGTERM. (The finished probe stays a zombie under uvicorn, which
# does not reap: one defunct process, no resources.) Delete this ENTRYPOINT once
# DB_SSLMODE=verify-full is live.
ENTRYPOINT ["sh", "-c", "(python manage.py db_tls_check --no-fail || true) & exec \"$@\"", "--"]
