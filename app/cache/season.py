"""Escolha da imagem de estação gravada sob o mês do pedido."""
import math
import time
from collections.abc import Sequence
from datetime import datetime

from app.cache.keys import SeasonKeys


def queue_season(pipeline, season: SeasonKeys) -> None:
    for key in season.pngs:
        pipeline.hgetall(f"tile:{key}")
        pipeline.pttl(f"tile:{key}")


def latest_season(season: SeasonKeys, rows: Sequence) -> tuple[str, dict, float] | None:
    """Chave, registro e validade da gravação mais recente; ``rows`` responde a ``queue_season``."""
    now, latest, found = time.time(), None, None
    for key, meta, remaining_ms in zip(season.pngs, rows[::2], rows[1::2]):
        if not meta.get(b's3_key') or remaining_ms <= 0:
            continue
        expiry = now + remaining_ms / 1000
        try:
            created = datetime.fromisoformat(meta.get(b'created', b'').decode()).replace(tzinfo=None)
            if b'expires_at' in meta:
                expiry = min(expiry, float(meta[b'expires_at']))
        except ValueError:
            continue
        if not math.isfinite(expiry) or expiry <= now or created.date() <= season.ended:
            continue
        if latest is None or created > latest:
            latest, found = created, (key, meta, expiry)
    return found
