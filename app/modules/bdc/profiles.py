import copy
import json
import re
from pathlib import Path

from .collection_policy import CMASK_COLLECTIONS, is_cbers
from .visualization import VIS

LABELS = {
    "tvi-green": "Vegetação e uso do solo",
    "tvi-red": "Infravermelho e vegetação",
    "tvi-rgb": "Cor natural",
    "tvi-ndvi": "NDVI",
    "landsat-tvi-true": "Cor natural",
    "landsat-tvi-agri": "Agricultura",
    "landsat-tvi-false": "Falsa cor",
    "landsat-tvi-ndvi": "NDVI",
}


def family(collection):
    name = collection["id"].lower()
    if name.startswith("mosaic"):
        return "Mosaicos"
    if collection.get("bdc:type") == "cube":
        return "Cubos"
    if "landsat" in name:
        return "Landsat"
    if name.startswith("s2") or "sentinel-2" in name:
        return "Sentinel-2"
    if name.startswith(("cb", "amz")):
        return "CBERS e Amazonia"
    if "sentinel-1" in name:
        return "Radar"
    return "Outros produtos"


def profiles(collection, item=None):
    source = collection["id"]
    assets = item.get("assets", {}) if item is not None else collection.get('item_assets', {})
    result = []
    if source in {"landsat-2", "LANDSAT-16D-1", "S2_L2A-1", "S2-16D-2"}:
        landsat = source.startswith(("landsat", "LANDSAT"))
        for name, (bands, minimum, maximum, gamma) in VIS.items():
            if name.startswith("landsat-") != landsat or name not in LABELS:
                continue
            if item is not None and not all(b in assets for b in bands):
                continue
            offset = 0
            if source == "S2_L2A-1" and item is None:
                offset = None
            elif source == "S2_L2A-1":
                match = re.search(r"_N(\d{4})_", item["id"])
                if not match:
                    continue
                offset = -1000 if int(match[1]) >= 400 else 0
            result.append(
                dict(
                    id=name,
                    label=LABELS[name],
                    bands=bands,
                    min=minimum,
                    max=maximum,
                    gamma=gamma,
                    scale=0.0000275
                    if source == "landsat-2"
                    else 0.0001
                    if source == "LANDSAT-16D-1"
                    else 1,
                    offset=-0.2 if source == "landsat-2" else offset,
                    ndvi=name.endswith("ndvi"),
                    fidelity="B"
                    if source == "LANDSAT-16D-1"
                    else "A candidato"
                    if landsat
                    else "C",
                    note="Mesmos limites do TVI; equivalência visual ainda em avaliação."
                    if landsat
                    else "BOA: aparência diferente do TOA servido pelo TVI. Offset explícito por produto/baseline.",
                )
            )
            if source == 'landsat-2' and name == 'landsat-tvi-true':
                result[-1]['sampling'] = 'pixel-center-v1'
        proposed_path = Path(__file__).parent / "proposed-visparams.json"
        if not landsat and proposed_path.exists():
            for name, value in json.loads(proposed_path.read_text()).items():
                base_name = name.removesuffix("-bdc-c-proposta")
                original = next((p for p in result if p["id"] == base_name), None)
                if original:
                    proposal = copy.deepcopy(original)
                    proposal.update(
                        id=name,
                        label=original["label"] + " (calibrado)",
                        min=value["min"],
                        max=value["max"],
                        note="Proposta experimental calibrada em Goiás e Pará. Não homologada para outras áreas.",
                    )
                    result.append(proposal)
        # Só os mosaicos de 16 dias declaram no catálogo uma composição que o TVI oferece às campanhas.
        return result + catalog_composites(collection, assets) if "-16D-" in source else result
    if source == "CB4A-WPM-PCA-FUSED-1":
        names = [name for name in ("rgb", "RGB", "tci") if name in assets]
        if len(names) == 1:
            return [
                dict(
                    id="catalog-rgb",
                    label="RGB fusionado",
                    bands=names,
                    min=[0] * 3,
                    max=[255] * 3,
                    gamma=1,
                    scale=1,
                    offset=0,
                    ndvi=False,
                    fidelity="D",
                    note="RGB fusionado pelo provedor; não equivale às composições multiespectrais do TVI.",
                )
            ]
    renders = collection.get("properties", {}).get("renders", {})
    if is_cbers(source) and source.startswith("mosaic-cbers"):
        bands = collection.get("properties", {}).get("eo:bands", [])
        visual = renders.get("visual", {})
        aliases = [name for name in ("visual", "VISUAL") if name in assets]
        if (visual.get("assets") == ["visual"] and len(aliases) == 1
                and "tiff" in assets[aliases[0]].get("type", "")
                and len(bands) == 3 and all(band.get("data_type") == "uint8"
                                          and band.get("min") == 0 and band.get("max") == 255 for band in bands)):
            return [dict(id="catalog-visual", label="Composição do catálogo", bands=aliases, native_rgb=True,
                         min=[0] * 3, max=[255] * 3, gamma=1, scale=1, offset=0,
                         ndvi=False, fidelity="D", note="Ativo multicanal de 8 bits declarado no catálogo BDC.")]
    return catalog_composites(collection, assets)


def catalog_composites(collection, assets):
    """Composições que a coleção declara no catálogo (extensão ``renders`` do STAC)."""
    result = []
    for name, spec in collection.get("properties", {}).get("renders", {}).items():
        bands = spec.get("assets", [])
        ranges = spec.get("rescale", [])
        if len(bands) == 1 and not ranges and not is_cbers(collection["id"]):
            asset = assets.get(bands[0], {})
            if "tiff" in asset.get("type", "") and "cloud-optimized" in asset.get("type", ""):
                result.append(dict(id="catalog-visual" if bands[0] == "visual" else "catalog-rgb",
                                   label=spec.get("title", name), bands=bands, native_rgb=True,
                                   min=[0] * 3, max=[255] * 3, gamma=1, scale=1, offset=0, ndvi=False,
                                   fidelity="D", note="Ativo multicanal de 8 bits declarado no catálogo BDC."))
            continue
        if len(bands) == 1 and len(ranges) == 1:
            # O renderizador exige três canais; a banda única alimenta R, G e B.
            bands = bands * 3
            ranges = ranges * 3
        if len(bands) != 3 or len(ranges) != 3:
            continue
        if not all(b in assets and "tiff" in assets[b].get("type", "") for b in bands):
            continue
        if not all(len(pair) == 2 and pair[0] < pair[1] for pair in ranges):
            continue
        result.append(
            dict(
                id="catalog-" + name,
                label=spec.get("title", name),
                bands=bands,
                min=[r[0] for r in ranges],
                max=[r[1] for r in ranges],
                gamma=1,
                scale=1,
                offset=0,
                ndvi=False,
                fidelity="D",
                note="Composição e limites declarados no catálogo BDC.",
            )
        )
    return result


def collection_summary(collection):
    assets = collection.get("item_assets", {})
    strategies = []
    if collection["id"] in {"landsat-2", "S2_L2A-1"}:
        strategies = ["local_cloud", "local_unusable"]
    elif is_cbers(collection["id"]):
        strategies = (["local_cloud", "catalog_cloud"]
                      if collection["id"] in CMASK_COLLECTIONS else ["catalog_cloud"])
    return dict(
        id=collection["id"],
        title=collection.get("title", collection["id"]),
        description=collection.get("description", ""),
        family=family(collection),
        license=collection.get("license", "Não declarada"),
        extent=collection.get("extent", {}),
        summaries=collection.get("summaries", {}),
        providers=collection.get("providers", []),
        bands=collection.get("properties", {}).get("eo:bands", []),
        formats=sorted({a.get("type", "Não declarado") for a in assets.values()}),
        has_cog=any("tiff" in a.get("type", "") for a in assets.values()),
        public=collection.get("bdc:public", None),
        profiles=profiles(collection),
        selectionStrategies=strategies,
    )
