# rentalkit web interface + scheduled sync, for an always-on host (a home server or NAS).
# Override the base when Docker Hub is not reachable, e.g.
#   --build-arg PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE} AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[web,ocr,assistant]"
# The recogniser model for passports and ID cards: the file `rentalkit guests setup-reader`
# installs, from the address and with the checksum the package pins.
RUN mkdir -p /opt/rentalkit/tessdata \
 && PYTHONPATH="$(echo /install/lib/python*/site-packages)" python -c "\
import hashlib, urllib.request; \
from rentalkit.services import idscan; \
data = urllib.request.urlopen(idscan.MRZ_MODEL_URL, timeout=120).read(); \
assert hashlib.sha256(data).hexdigest() == idscan.MRZ_MODEL_SHA256, 'wrong checksum'; \
open('/opt/rentalkit/tessdata/ocrb.traineddata', 'wb').write(data)"

FROM ${PYTHON_IMAGE}
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    RENTALKIT_CONFIG=/data/config.toml \
    RENTALKIT_SECRETS_FILE=/data/secrets.enc \
    RENTALKIT_MASTER_KEY_FILE=/run/secrets/rentalkit_master_key
# Reads guest documents inside the container: nothing is sent to an outside service.
# The package index is fetched over HTTPS: some networks block plain HTTP.
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' \
        /etc/apt/sources.list.d/*.sources /etc/apt/sources.list 2>/dev/null; \
    apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build /install /usr/local
COPY --from=build /opt/rentalkit /opt/rentalkit
# A command writes a file it was given no path for (`rentalkit export run`) into the folder
# it runs in. That is the data folder: the host sees it, and the rest of the filesystem is
# read-only. It is created for the user below, so that it can be written also when Docker
# makes the volume by itself.
RUN mkdir -p /data && chown 1000:1000 /data
USER 1000:1000
WORKDIR /data
VOLUME /data
EXPOSE 8765
# -I: commands run in /data, and a plain `python -c` would look there first for the
# modules it imports. The data folder is for data.
# The commit the image was built from: the Overview shows it, and after an update it
# tells the new version from the old. Last, so that it costs no layer of the build.
ARG RENTALKIT_REVISION=""
ENV RENTALKIT_REVISION=${RENTALKIT_REVISION}
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-I", "-c", "import urllib.request as u, sys; sys.exit(0 if u.urlopen('http://127.0.0.1:8765/healthz', timeout=3).status == 200 else 1)"]
CMD ["rentalkit", "web", "serve", "--host", "0.0.0.0", "--port", "8765", "--sync-every", "20"]
