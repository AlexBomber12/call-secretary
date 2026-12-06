FROM python:3.12-slim-bookworm
WORKDIR /app
COPY pyproject.toml README.md requirements.lock ./
COPY src/ ./src/
RUN pip install --no-cache-dir --constraint requirements.lock .
ENTRYPOINT ["/bin/sh", "-ec", "umask 007; exec call-secretary --profiles /config/family.yaml --env-file /config/secretary.env \"$@\"", "--"]

