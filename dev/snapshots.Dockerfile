# The image the snapshot tests render in, locally and in CI, so the goldens in tests/images/ are drawn on one
# platform. Built from the repository root as the context (dev/snapshots.sh does). It holds the OS, Python, the locked
# third-party packages and the one downloaded font; the repo is mounted at run time, never copied in.

# Pinned by digest: the manifest list, so linux/amd64 and linux/arm64 both resolve from it.
ARG PYTHON_IMAGE=python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d
FROM ${PYTHON_IMAGE}

# fribidi turns on Pillow's Raqm text layout, which the snapshots are drawn with.
# gcc, libc6-dev and make build lupa (fakeredis[lua]'s Lua), which has no cp315 wheel for manylinux x86_64 or aarch64
# yet, so uv builds it from source. Drop them once lupa ships one.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libfribidi0 gcc libc6-dev make \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH

# The locked packages, in a layer that only a change to a pyproject or uv.lock rebuilds. Our own packages aren't
# installed: the mounted repo's src/ directories are put on PYTHONPATH instead (dev/snapshots.sh).
WORKDIR /work
COPY pyproject.toml uv.lock ./
COPY api/pyproject.toml api/
COPY shared/pyproject.toml shared/
COPY renderer/pyproject.toml renderer/
COPY providers/pyproject.toml providers/
RUN uv sync --frozen --no-install-workspace --no-group lint

# Material Symbols, the one font the renderer downloads (utils.google_symbols), from a pinned commit and checked
# against its hash. Copied to the mounted repo's fonts/ at run time, where the renderer looks for it.
ARG SYMBOLS_COMMIT=49d4db35df873165d6bd6ba09b063c7dafbac2f4
ARG SYMBOLS_SHA256=77ff1c20896afc6f1abf7d57fc408234dfd021ab050b63e0442e71d6c9f0d6b8
RUN python - <<'PY'
import hashlib, os, pathlib, urllib.request
name = "MaterialSymbolsOutlined[FILL,GRAD,opsz,wght].ttf"
url = (
    "https://github.com/google/material-design-icons/raw/"
    f"{os.environ['SYMBOLS_COMMIT']}/variablefont/MaterialSymbolsOutlined%5BFILL,GRAD,opsz,wght%5D.ttf"
)
data = urllib.request.urlopen(url, timeout=60).read()
digest = hashlib.sha256(data).hexdigest()
print("Material Symbols sha256:", digest)
expected = os.environ.get("SYMBOLS_SHA256", "")
if not expected:
    raise SystemExit("SYMBOLS_SHA256 is empty: the font can't be verified")
if digest != expected:
    raise SystemExit(f"Material Symbols changed: {digest} != {expected}")
out = pathlib.Path("/opt/fonts")
out.mkdir()
(out / name).write_bytes(data)
PY
