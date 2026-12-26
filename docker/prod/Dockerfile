FROM node:22-bookworm-slim AS mapgrid
WORKDIR /build
COPY tiles-client/package.json tiles-client/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tiles-client/ ./
RUN npm run build -- --configuration production --base-href /tiles/

FROM python:3.12-slim-bookworm AS dependencies
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /bin/uv
RUN apt-get update && apt-get install --no-install-recommends -y g++ && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /build/requirements.txt
RUN uv venv /opt/venv && \
    uv pip install --python /opt/venv/bin/python --compile-bytecode --no-cache-dir -r /build/requirements.txt

FROM python:3.12-slim-bookworm

LABEL maintainer="Jario Matos da Rocha <jairo@jairomr.com.br>"

# A montagem de /etc/localtime deve atingir um arquivo, sem substituir Etc/UTC.
RUN cp /etc/localtime /tmp/container-localtime && \
    rm /etc/localtime && mv /tmp/container-localtime /etc/localtime

RUN apt-get update && apt-get install --no-install-recommends -y curl htop libexpat1 nano && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --create-home --uid 10001 tiles && \
    install -d -o tiles -g tiles /logs/tiles

ENV TILES_ENV=production \
    PATH=/opt/venv/bin:$PATH

COPY --from=dependencies /opt/venv /opt/venv
COPY --from=mapgrid /build/dist/tiles/ /opt/mapgrid/

WORKDIR /app
COPY . .
# Sem escrita em /app, o Python não consegue guardar o código compilado durante a execução.
RUN python -m compileall -q app main.py gunicorn_conf.py && \
    install -d cache && chown -R tiles:tiles cache data

USER 10001
