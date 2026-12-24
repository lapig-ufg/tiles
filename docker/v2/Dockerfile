FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ && rm -rf /var/lib/apt/lists/*
COPY requirements-v2.txt /build/requirements.txt
COPY docker/v2/constraints.txt /build/constraints.txt
RUN pip wheel --no-cache-dir --wheel-dir /wheels -c /build/constraints.txt -r /build/requirements.txt

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
WORKDIR /opt/tiles
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
COPY --from=build /wheels /wheels
RUN pip install --no-index /wheels/*.whl && rm -rf /wheels && useradd --create-home --uid 10001 tiles && mkdir -p logs/tiles && chown -R tiles:tiles logs
COPY app/__init__.py app/caller.py app/db_models.py app/
COPY app/v2/*.py app/v2/
COPY app/cache/__init__.py app/cache/campaign_manifest.py app/cache/errors.py app/cache/keys.py app/cache/
COPY app/core/*.py app/core/
COPY app/models/*.py app/models/
COPY app/modules/__init__.py app/modules/timeseries_data.py app/modules/timeseries_expressions.py app/modules/
COPY app/utils/smoothing/*.py app/utils/smoothing/
COPY app/modules/bdc/*.py app/modules/bdc/proposed-visparams.json app/modules/bdc/
COPY app/visualization/*.py app/visualization/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
HEALTHCHECK --interval=20s --timeout=8s CMD ["python", "-m", "app.v2.entrypoint", "health"]
ENTRYPOINT ["python", "-m", "app.v2.entrypoint"]
CMD ["api"]
