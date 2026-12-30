# syntax=docker/dockerfile:1
# VNPT Builder Harness — Track 2 (The Builder) Round 2 Private Submission Image
# Build: docker build --platform linux/amd64 -t harness:v1 .
# Lean offline runtime image for linux/amd64, Python 3.12, harbor==0.27.0,
# non-root UID 65534:65534, read-only rootfs, and isolated network execution.

FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONIOENCODING=UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ANONYMIZED_TELEMETRY=false \
    LITELLM_LOCAL_MODEL_COST_MAP=True \
    VNPT_ROUTING_PROFILE=private \
    HOME=/tmp \
    TMPDIR=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    PYTHONPATH=/harness

# Minimal runtime system packages for offline Tesseract 5 OCR, headless OpenCV / ONNX,
# and PDF utilities (no browser binaries or external downloads).
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    poppler-utils \
    tesseract-ocr \
    libglib2.0-0 \
    libgl1 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /harness

# Install pinned Harbor runtime and project dependencies declared in pyproject.toml.
COPY pyproject.toml /tmp/pyproject.toml
RUN python -c "import pathlib, tomllib; deps = tomllib.loads(pathlib.Path('/tmp/pyproject.toml').read_text(encoding='utf-8'))['project']['dependencies']; pathlib.Path('/tmp/requirements.txt').write_text('\n'.join(deps) + '\n', encoding='utf-8')" \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir "harbor==0.27.0" -r /tmp/requirements.txt \
    && rm -f /tmp/pyproject.toml /tmp/requirements.txt

# Place vnpt_harness/ directly under WORKDIR so
# `--agent-import-path vnpt_harness.harbor_agent:VNPTBuilderHarborAgent`
# imports cleanly and matches code.zip file-for-file, including bundled tessdata.
COPY src/vnpt_harness /harness/vnpt_harness

# Verify bundled Vietnamese tessdata and ensure world-readable permissions for UID 65534:65534.
RUN test -f /harness/vnpt_harness/assets/tessdata/vie.traineddata \
    && chmod -R a+rX /harness
