FROM python:3.14-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS base

FROM base AS build
RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore uv==0.11.32
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
# Abhängigkeiten zuerst: Dieser Layer bleibt im Cache, solange uv.lock gleich bleibt.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY wordfinder ./wordfinder
# Ohne Cache: uv erkennt geänderten Quellcode bei gleicher Versionsnummer sonst nicht.
RUN uv sync --locked --no-dev --no-editable --no-cache

FROM base
# pip wird zur Laufzeit nicht gebraucht und bringt eigene, gealterte Pakete mit.
RUN pip uninstall -y --root-user-action=ignore pip \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
    && install -d -o app -g app /data
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    WF_HOST=0.0.0.0 WF_PORT=8080 WF_DATA_DIR=/data
USER app
WORKDIR /data
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]
CMD ["python", "-m", "wordfinder"]
