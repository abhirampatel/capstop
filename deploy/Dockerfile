# Synced with ../Dockerfile (check 1 and check 40 use backend/Dockerfile).
# Publish only on loopback. Do not point a smoke test at a live provider.
# Hardened in T3-11 / T3-24: digest-pinned base, hashed deps, non-root 10001,
# no secret ARG/ENV, HEALTHCHECK /healthz (S6).
FROM python:3.13.5-slim-bookworm@sha256:4c2cf9917bd1cbacc5e9b07320025bdb7cdf2df7b0ceaccb55e9dd7e30987419 AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/opt/venv/bin:$PATH

RUN python -m venv /opt/venv
WORKDIR /src
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml ./
COPY capstop ./capstop
# G1: deploy image never contains capstop/_test_image.py (unconditional; ignores CAPSTOP_TEST_IMAGE).
RUN rm -f capstop/_test_image.py
RUN pip install --no-cache-dir --no-deps --no-build-isolation . \
    && rm -rf /src/build /root/.cache /tmp/*

FROM python:3.13.5-slim-bookworm@sha256:4c2cf9917bd1cbacc5e9b07320025bdb7cdf2df7b0ceaccb55e9dd7e30987419

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/opt/venv/bin:$PATH

RUN useradd --create-home --uid 10001 capstop \
    && mkdir -p /data /app \
    && chown capstop:capstop /data \
    && chown root:root /app && chmod 755 /app

COPY --from=builder /opt/venv /opt/venv

USER 10001
WORKDIR /data
EXPOSE 8787

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=2)"

# No secrets on the command line (S6). Runtime config comes from env / files.
ENTRYPOINT ["capstop", "serve", "--host", "0.0.0.0", "--allow-remote", "--db", "/data/capstop.db"]
CMD ["--upstream", "https://api.openai.com"]
