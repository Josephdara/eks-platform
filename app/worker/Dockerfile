# syntax=docker/dockerfile:1
# Build with scripts/build-worker-image.sh, which pins the base by digest,
# gates on database age and sets the labels.
ARG CLAMAV_BASE

FROM ${CLAMAV_BASE} AS signatures
ARG SIGNATURES_FETCH_ID
COPY <<EOF /etc/clamav/freshclam.conf
DatabaseDirectory /var/lib/clamav
DatabaseOwner clamav
DatabaseMirror database.clamav.net
EOF
RUN echo "signatures fetch ${SIGNATURES_FETCH_ID}" && \
    freshclam --config-file=/etc/clamav/freshclam.conf --stdout

FROM ${CLAMAV_BASE}
RUN apt-get update && \
    apt-get install -y --no-install-recommends python3 python3-venv libvips-tools ffmpeg && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# pyvips is published only as source: its build tools come from a hashed lock,
# and the build runs without fetching anything else.
COPY build-requirements.txt requirements.txt /tmp/deps/
RUN python3 -m venv /tmp/build-env && \
    /tmp/build-env/bin/pip install --no-cache-dir --disable-pip-version-check \
      --require-hashes --only-binary=:all: -r /tmp/deps/build-requirements.txt && \
    /tmp/build-env/bin/pip wheel --no-cache-dir --disable-pip-version-check --no-build-isolation \
      --require-hashes --only-binary=:all: --no-binary=pyvips -r /tmp/deps/requirements.txt -w /tmp/wheels && \
    python3 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check --no-index --no-deps /tmp/wheels/*.whl && \
    rm -rf /tmp/build-env /tmp/wheels /tmp/deps

COPY --from=signatures --chown=clamav:clamav /var/lib/clamav /var/lib/clamav
COPY clamd.conf /etc/clamav/clamd.conf
RUN install -d -o clamav -g clamav -m 0750 /run/clamav
COPY media_worker /opt/app/media_worker
ENV PYTHONPATH=/opt/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIPS_BLOCK_UNTRUSTED=1

ARG CLAMAV_BASE
ARG GIT_REVISION
ARG CLAMAV_ENGINE_VERSION
ARG DB_DAILY_VERSION
ARG DB_DAILY_BUILT
ARG DB_MAIN_VERSION
ARG DB_BYTECODE_VERSION
LABEL org.opencontainers.image.source="https://github.com/Josephdara/eks-platform" \
      org.opencontainers.image.revision="${GIT_REVISION}" \
      org.opencontainers.image.base.name="${CLAMAV_BASE}" \
      io.eks-platform.clamav.engine="${CLAMAV_ENGINE_VERSION}" \
      io.eks-platform.clamav.daily.version="${DB_DAILY_VERSION}" \
      io.eks-platform.clamav.daily.built="${DB_DAILY_BUILT}" \
      io.eks-platform.clamav.main.version="${DB_MAIN_VERSION}" \
      io.eks-platform.clamav.bytecode.version="${DB_BYTECODE_VERSION}"

HEALTHCHECK NONE
USER 1000:1000
ENTRYPOINT []
# The clamd container uses this default; the worker container runs
# /opt/venv/bin/python -m media_worker.
CMD ["clamd", "--config-file=/etc/clamav/clamd.conf"]
