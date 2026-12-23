# Built and run locally as capstop:s3; default entrypoint serves GET /healthz.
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
# G1 (BUILD.md snippet): test image only. Default build never contains capstop/_test_image.py.
ARG CAPSTOP_TEST_IMAGE
RUN rm -f capstop/_test_image.py \
    && if [ "$CAPSTOP_TEST_IMAGE" = 1 ]; then echo "# G1" > capstop/_test_image.py; fi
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

# G1: libfaketime in the test image only (CAPSTOP_TEST_IMAGE=1). Default image has none.
# .debs are pinned in tools/vendor-test/SHA256SUMS (fetch.sh verifies them against Debian's signed index).
# Bind mount, not COPY: nothing from vendor-test lands in either image's layers.
ARG CAPSTOP_TEST_IMAGE
RUN --mount=type=bind,source=tools/vendor-test,target=/vendor-test \
    if [ "$CAPSTOP_TEST_IMAGE" = 1 ]; then \
      cd /vendor-test && sha256sum -c SHA256SUMS \
      && dpkg -i libfaketime_0.9.10-2.1_amd64.deb faketime_0.9.10-2.1_amd64.deb; \
    fi

USER 10001
WORKDIR /data
EXPOSE 8787

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/healthz', timeout=2)"

# No secrets on the command line (S6). Runtime config comes from env / files.
ENTRYPOINT ["capstop", "serve", "--host", "0.0.0.0", "--allow-remote", "--db", "/data/capstop.db"]
CMD ["--upstream", "https://api.openai.com"]
