# syntax=docker/dockerfile:1
ARG PYTHON_BASE

FROM ${PYTHON_BASE} AS build
COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check \
      --require-hashes --only-binary=:all: -r /tmp/requirements.txt

FROM ${PYTHON_BASE}
ARG GIT_REVISION
ARG PYTHON_BASE
COPY --from=build /opt/venv /opt/venv
COPY media_api /opt/app/media_api
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/opt/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.title="eks-platform-api" \
      org.opencontainers.image.revision="${GIT_REVISION}" \
      org.opencontainers.image.base.name="${PYTHON_BASE}"
USER 1000:1000
EXPOSE 8080
CMD ["uvicorn", "media_api.routes:app", "--host", "0.0.0.0", "--port", "8080"]
