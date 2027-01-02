# Multi-target Dockerfile for agent-cli Whisper ASR server
# Supports both CUDA (GPU) and CPU-only builds
#
# Build examples:
#   docker build -f docker/whisper.Dockerfile --target cuda -t agent-cli-whisper:cuda .
#   docker build -f docker/whisper.Dockerfile --target cuda-transformers -t agent-cli-whisper:cuda-transformers .
#   docker build -f docker/whisper.Dockerfile --target cpu -t agent-cli-whisper:cpu .
#
# Run examples:
#   docker run -p 10300:10300 -p 10301:10301 --gpus all agent-cli-whisper:cuda
#   docker run -p 10300:10300 -p 10301:10301 agent-cli-whisper:cpu

# =============================================================================
# Builder stage - install dependencies and project
# =============================================================================
FROM python:3.13-slim AS builder

RUN apt-get update && \
    apt-get install -y --no-install-recommends git && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY .git ./.git
COPY agent_cli ./agent_cli
COPY scripts ./scripts
RUN uv sync --frozen --no-dev --no-editable --extra server --extra faster-whisper --extra wyoming

# =============================================================================
# CUDA target: GPU-accelerated with faster-whisper
# =============================================================================
FROM nvcr.io/nvidia/cuda:12.9.2-cudnn-runtime-ubuntu24.04 AS cuda

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg git && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

ENV UV_PYTHON_INSTALL_DIR=/opt/python
RUN uv python install 3.13

# Delete pre-existing ubuntu user (UID 1000) and create whisper user for uniformity with CPU target
RUN userdel -r ubuntu && \
    groupadd -g 1000 whisper && \
    useradd -m -u 1000 -g 1000 whisper

WORKDIR /app

# Keep the environment writable so agent-cli can auto-install backend extras.
COPY --chown=whisper:whisper --from=builder /app/.venv /app/.venv

RUN ln -sf $(uv python find 3.13) /app/.venv/bin/python && \
    ln -s /app/.venv/bin/agent-cli /usr/local/bin/agent-cli && \
    mkdir -p /home/whisper/.cache && chown -R whisper:whisper /home/whisper

USER whisper

EXPOSE 10300 10301

ENV WHISPER_HOST=0.0.0.0 \
    WHISPER_PORT=10301 \
    WHISPER_WYOMING_PORT=10300 \
    WHISPER_MODEL=large-v3 \
    WHISPER_TTL=300 \
    WHISPER_LOG_LEVEL=info \
    WHISPER_DEVICE=cuda

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD /app/.venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://localhost:${WHISPER_PORT}/health')" || exit 1

ENTRYPOINT ["sh", "-c", "agent-cli server asr \
    --host ${WHISPER_HOST} \
    --port ${WHISPER_PORT} \
    --wyoming-port ${WHISPER_WYOMING_PORT} \
    --model ${WHISPER_MODEL} \
    --ttl ${WHISPER_TTL} \
    --device ${WHISPER_DEVICE} \
    --log-level ${WHISPER_LOG_LEVEL} \
    ${WHISPER_EXTRA_ARGS:-}"]

# =============================================================================
# CUDA transformers target: CUDA target plus HuggingFace transformers (Qwen3-ASR)
# =============================================================================
FROM cuda AS cuda-transformers

RUN UV_NO_CACHE=1 agent-cli install-extras whisper-transformers

# Word times for Cohere Transcribe 2.0. Not part of the extra, because a build for
# another CUDA version than the installed torch breaks loading the model.
RUN uv pip install --no-cache --python /app/.venv/bin/python --no-deps torchaudio==2.11.0

ENV WHISPER_MODEL=Qwen/Qwen3-ASR-1.7B-hf \
    WHISPER_EXTRA_ARGS="--backend transformers"

# =============================================================================
# CPU target: CPU-only with faster-whisper
# =============================================================================
FROM python:3.13-slim AS cpu

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

RUN groupadd -g 1000 whisper && useradd -m -u 1000 -g 1000 whisper

WORKDIR /app

# Keep the environment writable so agent-cli can auto-install backend extras.
COPY --chown=whisper:whisper --from=builder /app/.venv /app/.venv

# Install git for runtime extras and imageio-ffmpeg for a bundled static ffmpeg binary.
RUN apt-get update && \
    apt-get install -y --no-install-recommends git && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    uv pip install --python /app/.venv/bin/python imageio-ffmpeg && \
    ln -s $(/app/.venv/bin/python -c "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())") /usr/local/bin/ffmpeg && \
    ln -s /app/.venv/bin/agent-cli /usr/local/bin/agent-cli && \
    mkdir -p /home/whisper/.cache && chown -R whisper:whisper /home/whisper

USER whisper

EXPOSE 10300 10301

ENV WHISPER_HOST=0.0.0.0 \
    WHISPER_PORT=10301 \
    WHISPER_WYOMING_PORT=10300 \
    WHISPER_MODEL=large-v3 \
    WHISPER_TTL=300 \
    WHISPER_LOG_LEVEL=info \
    WHISPER_DEVICE=cpu

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:${WHISPER_PORT}/health')" || exit 1

ENTRYPOINT ["sh", "-c", "agent-cli server asr \
    --host ${WHISPER_HOST} \
    --port ${WHISPER_PORT} \
    --wyoming-port ${WHISPER_WYOMING_PORT} \
    --model ${WHISPER_MODEL} \
    --ttl ${WHISPER_TTL} \
    --device ${WHISPER_DEVICE} \
    --log-level ${WHISPER_LOG_LEVEL} \
    ${WHISPER_EXTRA_ARGS:-}"]
