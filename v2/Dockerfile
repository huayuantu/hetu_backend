FROM debian:bookworm-slim AS dwg-builder
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl gcc libc6-dev make xz-utils \
    && curl -fsSL https://github.com/LibreDWG/libredwg/releases/download/0.13.3/libredwg-0.13.3.tar.xz \
    | tar -xJ -C /tmp \
    && cd /tmp/libredwg-0.13.3 \
    && ./configure --disable-bindings --disable-python --disable-write --disable-werror --prefix=/usr/local \
    && make -j"$(nproc)" \
    && make install

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
COPY --from=dwg-builder /usr/local/bin/dwgread /usr/local/bin/dwgread
COPY --from=dwg-builder /usr/local/lib/libredwg* /usr/local/lib/
RUN ldconfig
WORKDIR /app
COPY pyproject.toml uv.lock alembic.ini ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app
COPY alembic ./alembic
COPY scripts ./scripts
CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001", "--no-access-log"]
