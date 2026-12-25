FROM node:24-bookworm-slim AS pi-runtime
RUN npm install --prefix /opt/pi --no-audit --no-fund --ignore-scripts @earendil-works/pi-coding-agent@1.11.0

FROM python:3.12-slim-bookworm AS libredwg-builder

ARG LIBREDWG_VERSION=0.15
ARG LIBREDWG_SHA256=0be320387464f1ef272cd0fdfe89ef3cebe2f9e01de53371a98e4baf6e7784ac

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        pkg-config \
        xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL --connect-timeout 15 --max-time 120 --retry 2 --retry-delay 2 \
        "https://ftpmirror.gnu.org/libredwg/libredwg-${LIBREDWG_VERSION}.tar.xz" \
        -o /tmp/libredwg.tar.xz \
    && echo "${LIBREDWG_SHA256}  /tmp/libredwg.tar.xz" | sha256sum -c - \
    && mkdir -p /tmp/libredwg \
    && tar -xJf /tmp/libredwg.tar.xz -C /tmp/libredwg --strip-components=1 \
    && cd /tmp/libredwg \
    && ./configure --disable-docs --disable-bindings --disable-shared \
    && make -j4 -C src \
    && make -j4 -C programs dwg2dxf \
    && install -m 0755 programs/dwg2dxf /usr/local/bin/dwg2dxf \
    && dwg2dxf --version

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONPATH="/app" \
    PATH="/app/.venv/bin:/opt/pi/node_modules/.bin:${PATH}"

RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 libglib2.0-0 tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir uv==0.12.17

COPY --from=libredwg-builder /usr/local/bin/dwg2dxf /usr/local/bin/dwg2dxf

COPY --from=pi-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=pi-runtime /opt/pi /opt/pi
RUN pi --version

WORKDIR /app

COPY pyproject.toml uv.lock alembic.ini README.md SKILL.md ./
COPY pv_topology ./pv_topology
COPY pv_agent ./pv_agent
COPY pv_service ./pv_service

RUN uv sync --frozen --no-dev --extra service --no-install-project \
    && useradd --system --uid 10001 --home-dir /app pv \
    && mkdir -p /var/lib/pv/work \
    && chown -R pv:pv /app /var/lib/pv/work

USER pv

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "pv_service.api:app", "--host", "0.0.0.0", "--port", "8000"]
