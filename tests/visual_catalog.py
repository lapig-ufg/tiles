"""Configuração visual usada pelos testes, no formato da coleção `vis_params`."""

LANDSAT = {
    "LANDSAT/LT05/C02/T1_L2": {"nir": "SR_B4", "swir": "SR_B5", "red": "SR_B3"},
    "LANDSAT/LE07/C02/T1_L2": {"nir": "SR_B4", "swir": "SR_B5", "red": "SR_B3"},
    "LANDSAT/LC08/C02/T1_L2": {"nir": "SR_B5", "swir": "SR_B6", "red": "SR_B4"},
    "LANDSAT/LC09/C02/T1_L2": {"nir": "SR_B5", "swir": "SR_B6", "red": "SR_B4"},
}

MAPPING = {
    "_id": "landsat_collections",
    "mappings": [
        {"start_year": 1985, "end_year": 2011, "collection": "LANDSAT/LT05/C02/T1_L2", "satellite": "Landsat 5"},
        {"start_year": 2012, "end_year": 2013, "collection": "LANDSAT/LE07/C02/T1_L2", "satellite": "Landsat 7"},
        {"start_year": 2014, "end_year": 2024, "collection": "LANDSAT/LC08/C02/T1_L2", "satellite": "Landsat 8"},
        {"start_year": 2025, "end_year": 2030, "collection": "LANDSAT/LC09/C02/T1_L2", "satellite": "Landsat 9"},
    ],
}


def _landsat(name, order, maximum, gamma):
    return {
        "_id": name,
        "name": name,
        "display_name": name,
        "category": "landsat",
        "satellite_configs": [
            {
                "collection_id": collection,
                "vis_params": {
                    "bands": [bands[band] for band in order],
                    "min": [0.05, 0.05, 0.03],
                    "max": maximum,
                    "gamma": [gamma],
                },
            }
            for collection, bands in LANDSAT.items()
        ],
    }


DOCUMENTS = {
    "landsat-tvi-false": _landsat("landsat-tvi-false", ("nir", "swir", "red"), [0.6, 0.55, 0.3], 1.2),
    "landsat-tvi-agri": _landsat("landsat-tvi-agri", ("swir", "nir", "red"), [0.5, 0.55, 0.3], 0.9),
    "tvi-green": {
        "_id": "tvi-green",
        "name": "tvi-green",
        "display_name": "tvi-green",
        "category": "sentinel2",
        "band_config": {"original_bands": ["B4", "B8A", "B11"], "mapped_bands": ["RED", "REDEDGE4", "SWIR1"]},
        "vis_params": {
            "bands": ["SWIR1", "REDEDGE4", "RED"],
            "min": [600.0, 700.0, 400.0],
            "max": [4300.0, 5400.0, 2800.0],
            "gamma": 1.1,
        },
    },
}


def read(name, include_landsat_mapping=False):
    return DOCUMENTS.get(name), MAPPING if include_landsat_mapping else None
