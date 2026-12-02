# rentalkit web interface + scheduled sync, for an always-on host (a home server or NAS).
# Override the base when Docker Hub is not reachable, e.g.
#   --build-arg PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE} AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[web]"

FROM ${PYTHON_IMAGE}
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    RENTALKIT_CONFIG=/data/config.toml \
    RENTALKIT_SECRETS_FILE=/data/secrets.enc \
    RENTALKIT_MASTER_KEY_FILE=/run/secrets/rentalkit_master_key
COPY --from=build /install /usr/local
USER 1000:1000
VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import urllib.request as u, sys; sys.exit(0 if u.urlopen('http://127.0.0.1:8765/healthz', timeout=3).status == 200 else 1)"]
CMD ["rentalkit", "web", "serve", "--host", "0.0.0.0", "--port", "8765", "--sync-every", "20"]
