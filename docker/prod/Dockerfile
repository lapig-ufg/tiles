FROM node:22-bookworm-slim AS mapgrid
WORKDIR /build
COPY tiles-client/package.json tiles-client/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tiles-client/ ./
RUN npm run build -- --configuration production --base-href /tiles/

FROM python:3.12-slim-bookworm

# A montagem de /etc/localtime deve atingir um arquivo, sem substituir Etc/UTC.
RUN cp /etc/localtime /tmp/container-localtime && \
    rm /etc/localtime && mv /tmp/container-localtime /etc/localtime
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /bin/uv


ENV TILES_ENV=production
    
LABEL maintainer="Jario Matos da Rocha <jairo@jairomr.com.br>"

WORKDIR /app

COPY . .
COPY --from=mapgrid /build/dist/tiles/ /opt/mapgrid/

RUN apt-get update && apt-get install --no-install-recommends -y curl build-essential git nano htop && \
    uv pip install --system --no-cache-dir -r requirements.txt



