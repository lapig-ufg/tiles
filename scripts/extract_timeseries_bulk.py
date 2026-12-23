#!/usr/bin/env python3
"""
Extração em lote de séries temporais (NDVI/NDWI) de pontos em CSV.

Consome os endpoints HTTP /api/timeseries/{satellite}/{lat}/{lon} e
/api/timeseries/ndwi/{satellite}/{lat}/{lon} da API de tiles, com paralelismo
balanceado (asyncio + httpx), retry com backoff exponencial, persistência
incremental em Parquet e checkpoint para retomada.

Uso típico:
    python scripts/extract_timeseries_bulk.py \\
        --csv docs/mapbiomas_85k_col3_amazonia_v1.csv \\
        --output ./timeseries_out \\
        --base-url https://tiles.lapig.iesa.ufg.br \\
        --concurrency 20

Aviso sobre CSV MapBiomas 85k Amazônia v1:
    As colunas estão rotuladas como `lat` e `lon` mas os valores aparecem
    invertidos (lat≈-52, lon≈-0.4 → na verdade é lon=-52, lat=-0.4). Use
    --lat-col lon --lon-col lat para inverter, ou confie na validação de
    range que aborta quando os valores extrapolam os limites geográficos.
"""
from __future__ import annotations

import asyncio
import csv
import json
import os
import random
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import click
import httpx
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from loguru import logger
from rich.console import Console
from rich.table import Table
from tqdm.asyncio import tqdm as tqdm_asyncio

console = Console()

VALID_SATELLITES = ("landsat", "modis", "sentinel2")
VALID_INDICES = ("ndvi", "ndwi")
VALID_METHODS = ("raw", "savgol", "whittaker", "spline", "loess")
DEFAULT_DATASETS = "landsat:ndvi,modis:ndvi,sentinel2:ndvi,landsat:ndwi,modis:ndwi,sentinel2:ndwi"

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


@dataclass
class Point:
    point_id: str
    lat: float
    lon: float
    csv_row_idx: int


@dataclass
class TaskKey:
    point_id: str
    satellite: str
    index: str

    def cp_key(self) -> str:
        return f"{self.point_id}:{self.satellite}:{self.index}"


@dataclass
class FetchResult:
    key: TaskKey
    lat: float
    lon: float
    status: str  # "ok" | "failed"
    timeseries_records: list[dict] = field(default_factory=list)
    precip_records: list[dict] = field(default_factory=list)
    error: str | None = None
    http_status: int | None = None
    attempts: int = 0
    elapsed_s: float = 0.0


def build_url(base_url: str, satellite: str, index: str, lat: float, lon: float) -> str:
    base = base_url.rstrip("/")
    if index == "ndvi":
        return f"{base}/api/timeseries/{satellite}/{lat}/{lon}"
    return f"{base}/api/timeseries/ndwi/{satellite}/{lat}/{lon}"


def parse_datasets(spec: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for token in spec.split(","):
        token = token.strip().lower()
        if not token:
            continue
        if ":" not in token:
            raise click.BadParameter(f"Dataset inválido '{token}': use formato sat:idx (ex: landsat:ndvi)")
        sat, idx = token.split(":", 1)
        if sat not in VALID_SATELLITES:
            raise click.BadParameter(f"Satélite inválido '{sat}'. Válidos: {VALID_SATELLITES}")
        if idx not in VALID_INDICES:
            raise click.BadParameter(f"Índice inválido '{idx}'. Válidos: {VALID_INDICES}")
        out.append((sat, idx))
    if not out:
        raise click.BadParameter("Nenhum dataset selecionado")
    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str]] = []
    for ds in out:
        if ds not in seen:
            seen.add(ds)
            deduped.append(ds)
    return deduped


def load_points(csv_path: Path, id_col: str, lat_col: str, lon_col: str, limit: int | None) -> list[Point]:
    df = pd.read_csv(csv_path, dtype={id_col: str}, usecols=lambda c: c in {id_col, lat_col, lon_col})
    missing = {id_col, lat_col, lon_col} - set(df.columns)
    if missing:
        raise click.BadParameter(f"Colunas ausentes no CSV: {missing}. Colunas presentes: {list(df.columns)}")

    df[lat_col] = pd.to_numeric(df[lat_col], errors="coerce")
    df[lon_col] = pd.to_numeric(df[lon_col], errors="coerce")
    bad = df[df[lat_col].isna() | df[lon_col].isna()]
    if not bad.empty:
        logger.warning(f"{len(bad)} linhas com lat/lon não numérico foram descartadas")
        df = df.dropna(subset=[lat_col, lon_col])

    out_of_lat = df[(df[lat_col] < -90) | (df[lat_col] > 90)]
    out_of_lon = df[(df[lon_col] < -180) | (df[lon_col] > 180)]
    if not out_of_lat.empty or not out_of_lon.empty:
        sample_lat = df[lat_col].iloc[0] if len(df) > 0 else None
        sample_lon = df[lon_col].iloc[0] if len(df) > 0 else None
        raise click.BadParameter(
            f"Coordenadas fora do range válido: {len(out_of_lat)} pts com |lat|>90, "
            f"{len(out_of_lon)} pts com |lon|>180. Exemplo: lat={sample_lat}, lon={sample_lon}. "
            "Verifique se as colunas --lat-col e --lon-col não estão trocadas."
        )

    points: list[Point] = []
    for idx, row in df.iterrows():
        points.append(Point(
            point_id=str(row[id_col]),
            lat=float(row[lat_col]),
            lon=float(row[lon_col]),
            csv_row_idx=int(idx),
        ))

    if limit is not None and limit > 0:
        points = points[:limit]
    return points


def load_checkpoint(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError:
        logger.warning(f"Checkpoint corrompido em {path}, ignorando")
        return {}


def save_checkpoint_atomic(path: Path, data: dict[str, str]) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def parse_plotly_response(payload: list[dict]) -> tuple[list[dict], list[dict], str | None]:
    """
    Extrai séries de uma resposta Plotly da API de timeseries.

    Retorna (records_index, records_precip, method_detected) onde:
      - records_index: dicts com {date, value, smoothed} para o índice (NDVI/NDWI)
      - records_precip: dicts com {date, precip_mm}
      - method_detected: nome do método de suavização extraído do trace
    """
    raw_dict: dict[str, float | None] = {}
    smoothed_dict: dict[str, float | None] = {}
    precip_records: list[dict] = []
    method: str | None = None

    if not isinstance(payload, list):
        return [], [], None

    for trace in payload:
        if not isinstance(trace, dict):
            continue
        name = str(trace.get("name", ""))
        x = trace.get("x") or []
        y = trace.get("y") or []
        if len(x) != len(y):
            continue

        nlow = name.lower()
        if "original" in nlow:
            for d, v in zip(x, y):
                raw_dict[str(d)] = _to_float(v)
        elif "precipita" in nlow:
            for d, v in zip(x, y):
                fv = _to_float(v)
                if fv is None:
                    continue
                precip_records.append({"date": str(d), "precip_mm": fv})
        elif "média" in nlow or "media" in nlow or "mean" in nlow:
            continue
        elif "(" in name and ")" in name:
            try:
                method = name.split("(", 1)[1].rsplit(")", 1)[0].strip().lower()
            except IndexError:
                method = None
            for d, v in zip(x, y):
                smoothed_dict[str(d)] = _to_float(v)

    all_dates = sorted(set(raw_dict.keys()) | set(smoothed_dict.keys()))
    ts_records: list[dict] = []
    for d in all_dates:
        ts_records.append({
            "date": d,
            "value": raw_dict.get(d),
            "smoothed": smoothed_dict.get(d),
        })

    return ts_records, precip_records, method


def _to_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


async def fetch_one(
    client: httpx.AsyncClient,
    point: Point,
    satellite: str,
    index: str,
    base_url: str,
    method: str | None,
    data_inicio: str | None,
    data_fim: str | None,
    timeout: float,
    retries: int,
    semaphore: asyncio.Semaphore,
) -> FetchResult:
    key = TaskKey(point_id=point.point_id, satellite=satellite, index=index)
    url = build_url(base_url, satellite, index, point.lat, point.lon)
    params: dict[str, str] = {}
    if method:
        params["method"] = method
    if data_inicio:
        params["data_inicio"] = data_inicio
    if data_fim:
        params["data_fim"] = data_fim

    last_error: str | None = None
    last_status: int | None = None
    started = time.monotonic()

    async with semaphore:
        for attempt in range(1, retries + 1):
            try:
                resp = await client.get(url, params=params, timeout=timeout)
            except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                last_status = None
                if attempt >= retries:
                    break
                await asyncio.sleep(_backoff_seconds(attempt))
                continue

            last_status = resp.status_code
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except ValueError:
                    last_error = "Resposta não-JSON"
                    if attempt >= retries:
                        break
                    await asyncio.sleep(_backoff_seconds(attempt))
                    continue

                ts_records, precip_records, _detected_method = parse_plotly_response(payload)
                # anexar metadata em cada registro
                for r in ts_records:
                    r["point_id"] = point.point_id
                    r["satellite"] = satellite
                    r["index"] = index
                    r["method"] = method or _detected_method or "whittaker"
                for r in precip_records:
                    r["point_id"] = point.point_id
                    r["satellite"] = satellite

                return FetchResult(
                    key=key,
                    lat=point.lat,
                    lon=point.lon,
                    status="ok",
                    timeseries_records=ts_records,
                    precip_records=precip_records,
                    attempts=attempt,
                    elapsed_s=time.monotonic() - started,
                    http_status=200,
                )

            if resp.status_code in RETRYABLE_STATUS:
                last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if attempt >= retries:
                    break
                # Respeitar Retry-After se presente (circuit breaker)
                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = _backoff_seconds(attempt)
                else:
                    delay = _backoff_seconds(attempt)
                await asyncio.sleep(min(delay, 60.0))
                continue

            # 4xx não-retryable
            last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            break

    return FetchResult(
        key=key,
        lat=point.lat,
        lon=point.lon,
        status="failed",
        error=last_error or "unknown",
        http_status=last_status,
        attempts=retries,
        elapsed_s=time.monotonic() - started,
    )


def _backoff_seconds(attempt: int) -> float:
    return min(60.0, (2 ** attempt) + random.uniform(0, 1))


# ---- Parquet writers ----

TIMESERIES_SCHEMA = pa.schema([
    pa.field("point_id", pa.string(), nullable=False),
    pa.field("date", pa.date32(), nullable=False),
    pa.field("value", pa.float64()),
    pa.field("smoothed", pa.float64()),
    pa.field("method", pa.string()),
    pa.field("extracted_at", pa.timestamp("us", tz="UTC")),
])

PRECIP_SCHEMA = pa.schema([
    pa.field("point_id", pa.string(), nullable=False),
    pa.field("satellite", pa.string(), nullable=False),
    pa.field("date", pa.date32(), nullable=False),
    pa.field("precip_mm", pa.float64()),
])

POINTS_SCHEMA = pa.schema([
    pa.field("point_id", pa.string(), nullable=False),
    pa.field("lat", pa.float64(), nullable=False),
    pa.field("lon", pa.float64(), nullable=False),
    pa.field("csv_row_idx", pa.int64()),
])


class ParquetSink:
    """Writer Parquet com flush incremental e schema fixo."""

    def __init__(self, path: Path, schema: pa.Schema):
        self.path = path
        self.schema = schema
        self._writer: pq.ParquetWriter | None = None

    def _ensure_writer(self) -> pq.ParquetWriter:
        if self._writer is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._writer = pq.ParquetWriter(self.path, self.schema, compression="snappy")
        return self._writer

    def append(self, records: list[dict]) -> int:
        if not records:
            return 0
        # Sanitiza datas: aceita strings ISO ou objetos date
        for r in records:
            if isinstance(r.get("date"), str):
                try:
                    r["date"] = datetime.strptime(r["date"][:10], "%Y-%m-%d").date()
                except ValueError:
                    r["date"] = None
        # Filtra registros sem date válida
        clean = [r for r in records if r.get("date") is not None and r.get("point_id")]
        if not clean:
            return 0
        table = pa.Table.from_pylist(clean, schema=self.schema)
        self._ensure_writer().write_table(table)
        return len(clean)

    def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None


class FailureLog:
    def __init__(self, path: Path):
        self.path = path
        self._file = None
        self._writer = None

    def _ensure(self):
        if self._file is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new_file = not self.path.exists()
            self._file = self.path.open("a", newline="", encoding="utf-8")
            self._writer = csv.writer(self._file)
            if new_file:
                self._writer.writerow(["point_id", "satellite", "index", "attempts", "http_status", "error", "ts"])

    def record(self, fr: FetchResult) -> None:
        self._ensure()
        assert self._writer is not None
        self._writer.writerow([
            fr.key.point_id, fr.key.satellite, fr.key.index, fr.attempts,
            fr.http_status if fr.http_status is not None else "",
            (fr.error or "")[:500], datetime.now(timezone.utc).isoformat(),
        ])
        if self._file is not None:
            self._file.flush()

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


# ---- Orquestração ----

async def run_extraction(
    points: list[Point],
    datasets: list[tuple[str, str]],
    output_dir: Path,
    base_url: str,
    method: str | None,
    data_inicio: str | None,
    data_fim: str | None,
    concurrency: int,
    timeout: float,
    retries: int,
    flush_every: int,
    quiet: bool,
    resume: bool,
) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    cp_path = output_dir / "checkpoint.json"
    checkpoint = load_checkpoint(cp_path) if resume else {}

    # Persiste metadata de pontos (sobrescreve sempre — barato e idempotente)
    points_table = pa.Table.from_pylist(
        [{"point_id": p.point_id, "lat": p.lat, "lon": p.lon, "csv_row_idx": p.csv_row_idx} for p in points],
        schema=POINTS_SCHEMA,
    )
    pq.write_table(points_table, output_dir / "points.parquet", compression="snappy")

    # Sinks por dataset + precipitation
    ts_sinks: dict[tuple[str, str], ParquetSink] = {}
    for sat, idx in datasets:
        ts_sinks[(sat, idx)] = ParquetSink(output_dir / f"{idx}_{sat}.parquet", TIMESERIES_SCHEMA)
    precip_sink = ParquetSink(output_dir / "precipitation.parquet", PRECIP_SCHEMA)
    failure_log = FailureLog(output_dir / "failures.csv")

    # Constrói lista de tasks pendentes (já filtra checkpoint)
    pending: list[tuple[Point, str, str]] = []
    skipped = 0
    for p in points:
        for sat, idx in datasets:
            cp_k = TaskKey(p.point_id, sat, idx).cp_key()
            if resume and checkpoint.get(cp_k) == "ok":
                skipped += 1
                continue
            pending.append((p, sat, idx))

    # Embaralha com seed determinística para distribuir carga entre satélites
    rng = random.Random(42)
    rng.shuffle(pending)

    total_pending = len(pending)
    logger.info(f"Total: {total_pending} requisições pendentes ({skipped} já feitas) — concurrency={concurrency}")
    if total_pending == 0:
        logger.success("Nada a fazer (todos os pontos já estão no checkpoint)")
        return {"ok": 0, "failed": 0, "skipped": skipped}

    semaphore = asyncio.Semaphore(concurrency)
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency)
    transport = httpx.AsyncHTTPTransport(retries=0)
    async with httpx.AsyncClient(limits=limits, transport=transport, http2=False) as client:

        completed = 0
        ok_count = 0
        fail_count = 0
        ts_buffer: dict[tuple[str, str], list[dict]] = {ds: [] for ds in datasets}
        precip_buffer: list[dict] = []
        latencies_by_ds: dict[tuple[str, str], list[float]] = {ds: [] for ds in datasets}
        extracted_at_const = datetime.now(timezone.utc)

        async def _process(point: Point, sat: str, idx: str) -> FetchResult:
            return await fetch_one(
                client, point, sat, idx, base_url, method, data_inicio, data_fim,
                timeout, retries, semaphore,
            )

        coros = [_process(p, s, i) for (p, s, i) in pending]
        iterable: Iterable
        if quiet:
            iterable = asyncio.as_completed(coros)
        else:
            iterable = tqdm_asyncio.as_completed(coros, total=total_pending, desc="Timeseries", unit="req")

        for fut in iterable:
            fr: FetchResult = await fut
            completed += 1
            ds = (fr.key.satellite, fr.key.index)

            if fr.status == "ok":
                ok_count += 1
                latencies_by_ds[ds].append(fr.elapsed_s)
                # carimba extracted_at
                for r in fr.timeseries_records:
                    r["extracted_at"] = extracted_at_const
                ts_buffer[ds].extend(fr.timeseries_records)
                precip_buffer.extend(fr.precip_records)
                checkpoint[fr.key.cp_key()] = "ok"
            else:
                fail_count += 1
                failure_log.record(fr)
                checkpoint[fr.key.cp_key()] = "failed"

            if completed % flush_every == 0:
                _flush_buffers(ts_sinks, ts_buffer, precip_sink, precip_buffer)
                save_checkpoint_atomic(cp_path, checkpoint)

        # flush final
        _flush_buffers(ts_sinks, ts_buffer, precip_sink, precip_buffer)
        save_checkpoint_atomic(cp_path, checkpoint)

    for sink in ts_sinks.values():
        sink.close()
    precip_sink.close()
    failure_log.close()

    return {
        "ok": ok_count,
        "failed": fail_count,
        "skipped": skipped,
        "latencies_by_ds": latencies_by_ds,
    }


def _flush_buffers(
    ts_sinks: dict[tuple[str, str], ParquetSink],
    ts_buffer: dict[tuple[str, str], list[dict]],
    precip_sink: ParquetSink,
    precip_buffer: list[dict],
) -> None:
    for ds, recs in ts_buffer.items():
        if recs:
            ts_sinks[ds].append(recs)
            recs.clear()
    if precip_buffer:
        precip_sink.append(precip_buffer)
        precip_buffer.clear()


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(p * (len(s) - 1)))))
    return s[k]


def _print_summary(result: dict, datasets: list[tuple[str, str]], total_seconds: float) -> None:
    table = Table(title="Resumo da extração")
    table.add_column("Métrica", style="cyan")
    table.add_column("Valor", style="green")
    table.add_row("Sucessos", str(result["ok"]))
    table.add_row("Falhas", str(result["failed"]))
    table.add_row("Pulados (checkpoint)", str(result["skipped"]))
    table.add_row("Tempo total", f"{total_seconds:.1f}s")
    if total_seconds > 0:
        rate = result["ok"] / total_seconds
        table.add_row("Throughput", f"{rate:.2f} req/s")
    console.print(table)

    lat_by_ds = result.get("latencies_by_ds") or {}
    if lat_by_ds:
        ds_table = Table(title="Latência por dataset")
        ds_table.add_column("Dataset", style="cyan")
        ds_table.add_column("N", style="white")
        ds_table.add_column("p50 (s)", style="yellow")
        ds_table.add_column("p95 (s)", style="red")
        for ds in datasets:
            lats = lat_by_ds.get(ds, [])
            ds_table.add_row(
                f"{ds[1]}_{ds[0]}",
                str(len(lats)),
                f"{_percentile(lats, 0.5):.2f}",
                f"{_percentile(lats, 0.95):.2f}",
            )
        console.print(ds_table)


@click.command(context_settings={"max_content_width": 120})
@click.option("--csv", "csv_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="Arquivo CSV de entrada com colunas id, lat, lon")
@click.option("--output", "output_dir", default="./timeseries_out", type=click.Path(path_type=Path),
              help="Diretório de saída para Parquets, checkpoint e logs")
@click.option("--base-url", default="https://tiles.lapig.iesa.ufg.br",
              help="URL base da API (default: produção)")
@click.option("--datasets", default=DEFAULT_DATASETS, show_default=True,
              help="Combinações sat:idx separadas por vírgula. Sat: landsat|modis|sentinel2. Idx: ndvi|ndwi.")
@click.option("--method", default="whittaker", type=click.Choice(VALID_METHODS),
              help="Método de suavização aplicado pela API")
@click.option("--data-inicio", default=None, help="YYYY-MM-DD (default: 50/20/4.5 anos atrás dependendo do satélite)")
@click.option("--data-fim", default=None, help="YYYY-MM-DD (default: hoje)")
@click.option("--id-col", default="id", show_default=True, help="Nome da coluna de ID no CSV")
@click.option("--lat-col", default="lat", show_default=True, help="Nome da coluna de latitude no CSV")
@click.option("--lon-col", default="lon", show_default=True, help="Nome da coluna de longitude no CSV")
@click.option("--concurrency", default=20, show_default=True, type=int,
              help="Requisições simultâneas (recomendado: 10 para começar, escalonar até 30)")
@click.option("--timeout", default=120.0, show_default=True, type=float, help="Timeout HTTP por request (segundos)")
@click.option("--retries", default=3, show_default=True, type=int, help="Tentativas por request")
@click.option("--flush-every", default=500, show_default=True, type=int,
              help="Flush em Parquet a cada N requisições concluídas")
@click.option("--limit", default=None, type=int, help="Processa só os N primeiros pontos do CSV (teste)")
@click.option("--resume/--no-resume", default=True, show_default=True,
              help="Pula tasks marcadas 'ok' no checkpoint (--no-resume sobrescreve)")
@click.option("--quiet", is_flag=True, default=False, help="Suprime barra de progresso")
def main(
    csv_path: Path,
    output_dir: Path,
    base_url: str,
    datasets: str,
    method: str,
    data_inicio: str | None,
    data_fim: str | None,
    id_col: str,
    lat_col: str,
    lon_col: str,
    concurrency: int,
    timeout: float,
    retries: int,
    flush_every: int,
    limit: int | None,
    resume: bool,
    quiet: bool,
):
    """Extrai timeseries em lote dos pontos de um CSV via API de tiles."""
    output_dir = output_dir.resolve()
    log_path = output_dir / "extract.log"
    output_dir.mkdir(parents=True, exist_ok=True)
    logger.remove()
    logger.add(sys.stderr, level="INFO", format="<green>{time:HH:mm:ss}</green> <level>{level}</level> {message}")
    logger.add(log_path, level="DEBUG", rotation="50 MB", retention=3, enqueue=True)

    ds_list = parse_datasets(datasets)
    logger.info(f"Datasets selecionados: {[f'{s}_{i}' for s, i in ds_list]}")

    if not resume:
        for ds in ds_list:
            f = output_dir / f"{ds[1]}_{ds[0]}.parquet"
            if f.exists():
                if not click.confirm(f"--no-resume: sobrescrever {f}?", default=False):
                    raise click.Abort()
                f.unlink()
        cp = output_dir / "checkpoint.json"
        if cp.exists():
            cp.unlink()
        precip_f = output_dir / "precipitation.parquet"
        if precip_f.exists():
            precip_f.unlink()

    points = load_points(csv_path, id_col, lat_col, lon_col, limit)
    logger.info(f"CSV: {csv_path} → {len(points)} pontos válidos (após validação de range)")

    started = time.monotonic()

    def _signal_handler(signum, _frame):  # noqa: ARG001
        logger.warning(f"Sinal {signum} recebido — aguardando flush antes de sair")
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    try:
        result = asyncio.run(run_extraction(
            points=points,
            datasets=ds_list,
            output_dir=output_dir,
            base_url=base_url,
            method=method,
            data_inicio=data_inicio,
            data_fim=data_fim,
            concurrency=concurrency,
            timeout=timeout,
            retries=retries,
            flush_every=flush_every,
            quiet=quiet,
            resume=resume,
        ))
    except KeyboardInterrupt:
        logger.warning("Execução interrompida — checkpoint preservado, use --resume para retomar")
        sys.exit(130)

    elapsed = time.monotonic() - started
    _print_summary(result, ds_list, elapsed)
    logger.success(f"Extração concluída em {elapsed:.1f}s")


if __name__ == "__main__":
    main()
