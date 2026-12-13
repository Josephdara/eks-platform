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

COPY --from=signatures --chown=clamav:clamav /var/lib/clamav /var/lib/clamav
COPY clamd.conf /etc/clamav/clamd.conf
RUN install -d -o clamav -g clamav -m 0750 /run/clamav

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
CMD ["clamd", "--config-file=/etc/clamav/clamd.conf"]
