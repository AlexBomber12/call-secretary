FROM python:3.12-slim-bookworm AS prompt
RUN apt-get update && apt-get install -y --no-install-recommends espeak-ng
COPY src /src
RUN PYTHONPATH=/src python -c "from pathlib import Path; from call_secretary.fallback_audio import local_phrase; Path('/service-prompt.pcm').write_bytes(local_phrase())"

FROM python:3.12-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr tesseract-ocr-rus tesseract-ocr-ita tesseract-ocr-eng util-linux \
    && rm -rf /var/lib/apt/lists/*
COPY --from=prompt /service-prompt.pcm ./
COPY pyproject.toml README.md requirements.lock ./
COPY src/ ./src/
RUN pip install --no-cache-dir --constraint requirements.lock .
ENTRYPOINT ["/bin/sh", "-ec", "umask 007; exec call-secretary --profiles /config/family.yaml --env-file /config/secretary.env \"$@\"", "--"]

