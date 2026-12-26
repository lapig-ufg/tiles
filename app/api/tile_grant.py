"""O que o token apresentado pode ver, para o tiles-edge entregar sozinho as imagens em cache."""
import time

from fastapi import APIRouter, HTTPException, Request

from app.middleware.rate_limiter import RATE_LIMITS
from app.utils.capabilities import get_capabilities_provider
from app.v2.auth import CLOCK_SKEW
from app.v2.gateway import principal
from app.visualization.validation import KNOWN_LANDSAT_VISPARAMS, validate_landsat_request
from app.visualization.vis_params_loader import get_visparams

LAYERS = ("landsat", "s2_harmonized")
IMAGES_PER_MINUTE = int(RATE_LIMITS["landsat"].split("/")[0])

router = APIRouter()


def _permission(collection: dict, known) -> dict | None:
    """As mesmas condições da rota de imagem; camada em que nada passaria fica de fora."""
    visparams = [name for name in collection["visparam"] if name in known]
    years = collection["year"]
    if collection["name"] == "landsat":
        visparams = [name for name in visparams if name in KNOWN_LANDSAT_VISPARAMS]
        years = [year for year in years
                 if visparams and validate_landsat_request(year, visparams[0], "BEST_IMAGE") is None]
    if not visparams or not years:
        return None
    return {"years": {"start": min(years), "end": max(years)},
            "periods": collection["period"], "visParams": visparams}


@router.get("/api/tile-grant")
async def tile_grant(request: Request) -> dict:
    identity = principal(request)
    if identity is None:
        raise HTTPException(404)
    collections = (await get_capabilities_provider().get_capabilities())["collections"]
    known = await get_visparams()
    layers = {collection["name"]: _permission(collection, known)
              for collection in collections if collection["name"] in LAYERS}
    return {
        "person": identity.subject,
        "imagesPerMinute": IMAGES_PER_MINUTE,
        # A conta de serviço trabalha por todos: contá-la como uma pessoa travaria a plataforma inteira.
        "unlimited": identity.service,
        # Pelo relógio deste servidor, o mesmo que confere o token nas demais rotas.
        "tokenSeconds": max(0.0, identity.expires_at + CLOCK_SKEW - time.time()),
        "layers": {name: permission for name, permission in layers.items() if permission},
    }
