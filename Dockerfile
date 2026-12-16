# syntax=docker/dockerfile:1

# Both stages start from one base, pinned by tag and by the digest of the
# multi-platform index read from the registry (Debian 13.8, Python 3.12.16;
# amd64 and arm64). A new digest is taken by a reviewed change only.

# ---- builder: resolve and install dependencies into an isolated venv ----
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS builder

# Pinned uv release so dependency resolution is reproducible across rebuilds.
COPY --from=ghcr.io/astral-sh/uv:0.9.24 /uv /usr/local/bin/uv

# UV_LINK_MODE=copy avoids hardlink warnings when the cache and target differ.
# UV_PYTHON_DOWNLOADS=never forces use of the interpreter from the base image.
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# Copy only the dependency manifests first so this layer stays cached when
# application code changes but dependencies do not.
COPY src/pyproject.toml src/uv.lock ./
# The vendored papaia-kit wheel is a path dependency (../vendor from the
# project directory); uv.lock pins its SHA-256.
COPY vendor/ /vendor/

# --frozen fails the build if uv.lock is out of sync with pyproject.toml,
# guaranteeing the image is built against pinned, reproducible versions.
RUN uv sync --frozen --no-dev

# Two test vectors of the vendored kit carry token-shaped example values
# (inputs a receiver must refuse or replace; placeholder bodies, no
# credentials) that the secret scan of the image reports. Neither the server
# nor the kit reads them at runtime, so exactly these two files are removed
# from the installed package; every other file of the kit stays and the wheel
# itself is unchanged (its dist-info RECORD still lists them; nothing in the
# image verifies it). A missing file fails the build, so a kit update that
# moves or renames them is noticed in review.
RUN set -eu; \
    site=$(/opt/venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])'); \
    vectors="$site/papaia_kit/_data/vectors"; \
    for name in audit.v1.json correlation-id.json; do \
        test -f "$vectors/$name" || { echo "missing kit test vector: $vectors/$name" >&2; exit 1; }; \
        rm "$vectors/$name"; \
    done

# ---- runtime: minimal image with just the venv and the application code ----
FROM python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS runtime

# Debian security fixes the pinned base does not carry yet, taken as the exact
# fixed versions from the Debian archive (signature checks stay on; no other
# package is added or upgraded):
#   CVE-2026-124851 (HIGH) libzstd1 1.5.7+dfsg-1+deb13u1
#   CVE-2026-85091  (HIGH) zlib1g   1:1.3.dfsg+really1.3.1-1+deb13u1
#   CVE-2026-136270 (HIGH) libc6, libc-bin  2.41-12+deb13u6
#   CVE-2026-107494, CVE-2026-124709 (HIGH) libssl3t64, openssl,
#                   openssl-provider-legacy  3.5.10-1~deb13u1
#   CVE-2026-150246 (HIGH) passwd, login.defs  1:4.17.5-0+deb13u1
# docker/check-image-packages.sh asserts these versions in the built image.
# Drop a line once the pinned base carries its fix.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends --only-upgrade \
        libzstd1=1.5.7+dfsg-1+deb13u1 \
        zlib1g=1:1.3.dfsg+really1.3.1-1+deb13u1 \
        libc6=2.41-12+deb13u6 \
        libc-bin=2.41-12+deb13u6 \
        libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 \
        openssl-provider-legacy=3.5.10-1~deb13u1 \
        passwd=1:4.17.5-0+deb13u1 \
        login.defs=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*

# PATH puts the venv first; the two PYTHON* vars keep the container quiet and
# stateless (no .pyc files, unbuffered stdout for predictable log capture).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# The MCP server needs no root capabilities; run it as an unprivileged user.
# /telemetry is pre-created app-owned: a named volume mounted there inherits
# this ownership on first use — created on the fly by the engine it would be
# root-owned and every JSONL append would fail silently.
# UID/GID 999 are pinned so that USER can be numeric (hosts and Kubernetes'
# runAsNonRoot cannot resolve a name); 999 is what useradd --system assigned
# before, so existing /telemetry volumes keep their ownership.
RUN groupadd --system --gid 999 app \
    && useradd --system --uid 999 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /telemetry \
    && chown app:app /telemetry

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY src/ /app/

USER 999:999

# Ownership marker read by the MCP Registry at publish time; the value MUST
# equal the `name` field in server.json or the publish is rejected.
LABEL io.modelcontextprotocol.server.name="de.fidonis/papaia-knowledge-map"

# streamable-http transport default port (see MCP_PORT in docker/.env.example).
EXPOSE 8200

# /health is auth-exempt. sh -c lets the healthcheck read MCP_PORT at runtime
# so the check follows a changed listen port; the shipped compose files keep
# the container port at its 8200 default and only vary the published port.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["sh", "-c", "python -c 'import urllib.request,os,sys; sys.exit(0 if urllib.request.urlopen(\"http://localhost:\"+os.environ.get(\"MCP_PORT\",\"8200\")+\"/health\",timeout=3).status==200 else 1)'"]

# main.py uses relative imports, so the process must run from /app.
CMD ["python", "main.py"]
