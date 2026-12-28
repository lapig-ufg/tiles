"""Mapas do Earth Engine registrados na conta do responsável pela campanha."""
from __future__ import annotations

import hashlib
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import ee

from app.campaign import runner
from app.explore import owner as google
from app.visualization.indices import resolve_image_visualization
from app.visualization.landsat_image import build_landsat_image
from app.visualization.s2_image import build_s2_image
from app.visualization.vis_params_loader import get_landsat_collection

# Verdadeiro quando o pedido em curso passou do cache e chamou o Earth Engine.
generated: ContextVar[bool] = ContextVar("campaign_generated", default=False)


@dataclass(frozen=True)
class OwnerContext:
    """Campanha do pedido e a credencial de quem responde por ela.

    Sem credencial, a campanha está sem responsável válido: o pedido só é atendido pela imagem já
    guardada, e nada é registrado nem baixado do Earth Engine.
    """
    credential: google.Credential | None
    campaign: UUID


def require_credential(owner: OwnerContext) -> google.Credential:
    if owner.credential is None:
        raise google.OwnerFailure(409, "credential_required")
    return owner.credential


def owner_meta_key(path: str, owner: OwnerContext) -> str:
    """Chave do endereço de mapa, que só vale para a campanha e o projeto que o registraram.

    A imagem pronta é comum a todos; o endereço é cobrado do projeto que o registrou e, por isso,
    não se mistura com o da conta de serviço nem com o de outro responsável.
    """
    if owner.credential is None:
        # Nenhum endereço é guardado sob esta chave: o mapa de um responsável anterior não é reusado.
        return f"owner:{owner.campaign}:-:{path}"
    project = hashlib.sha256(owner.credential.projectId.encode()).hexdigest()[:12]
    return f"owner:{owner.campaign}:{project}:{path}"


def mosaic_image(layer: str, bbox: dict, dates: dict, vis: dict, composite_mode: str | None):
    """Imagem e visualização do mosaico, iguais às que a conta de serviço registra."""
    geom = ee.Geometry.BBox(bbox["w"], bbox["s"], bbox["e"], bbox["n"])
    if layer == "landsat":
        collection = get_landsat_collection(datetime.fromisoformat(dates["dtStart"]).year)
        return ee.Image(build_landsat_image(geom, dates, vis, collection, composite_mode)), vis
    return build_s2_image(geom, dates, vis), vis["visparam"]


def _register(owner: OwnerContext, build, *args) -> str:
    credential = require_credential(owner)
    image, vis = build(*args)
    return google.register_map(*resolve_image_visualization(image, vis), credential)


async def register(owner: OwnerContext, build, *args) -> str:
    """Registra na conta do responsável o mapa da imagem e da visualização que ``build`` devolve."""
    require_credential(owner)
    return await runner.run(_register, owner, build, *args)


async def mosaic_url(owner: OwnerContext, layer: str, bbox: dict, dates: dict, vis: dict,
                     composite_mode: str | None = None) -> str:
    return await register(owner, mosaic_image, layer, bbox, dates, vis, composite_mode)


def _register_thumbnail(owner: OwnerContext, build, *args) -> str:
    credential = require_credential(owner)
    return google.register_thumbnail(build(*args), credential)


async def thumbnail_url(owner: OwnerContext, build, *args) -> str:
    """Registra na conta do responsável a miniatura da imagem preparada que ``build`` devolve."""
    require_credential(owner)
    return await runner.run(_register_thumbnail, owner, build, *args)


async def compute(owner: OwnerContext, expression):
    return await runner.run(google.compute, expression, require_credential(owner))
