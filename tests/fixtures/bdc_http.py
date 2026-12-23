"""Servidor local de recortes sintéticos para o teste de contrato da API TVI."""

import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import uvicorn
from fastapi import Depends, FastAPI

from app.modules.bdc import auth
from app.modules.bdc.profiles import profiles
from app.modules.bdc.router import create_router
from app.modules.bdc.selection_jobs import create_selection_router
from app.modules.bdc.service import BdcService


class Selections:
    def submit(self, params, key, retry):
        return {
            "_id": key,
            "state": "ready",
            "params": params,
            "result": {
                "criterion": params["criterion"],
                "complete": True,
                "best_local_id": "SCENE",
                "rows": [{"eligible": True, "id": "SCENE"}],
            },
        }

    def reserve_dispatch(self, key):
        return False


@contextmanager
def store():
    yield Selections()


class SyntheticBdc(BdcService):
    @contextmanager
    def remote(self):
        yield SimpleNamespace(events=[])

    def detail(self, collection_id, item_id):
        if collection_id == "CB4A-WFI-L2-DN-1":
            catalog = Path(__file__).with_name("bdc_cbers_profiles.json")
            rows = json.loads(catalog.read_text())["collections"]
            collection = next(row for row in rows if row["id"] == collection_id)
            return {"item": {"id": item_id}, "profiles": profiles(collection)}
        return {"item": {"id": item_id}, "profiles": [{"id": "landsat-tvi-true"}]}

    def render_pixels(self, remote, item, profile, x, y, z, diagnostics=None):
        if profile["id"] == "catalog-rgb":
            assert profile["bands"] == ["BAND15", "BAND14", "BAND13"]
        return np.full((256, 256, 4), ord(item["id"][0]), dtype=np.uint8)

    def read_cached_tile(self, *args):
        return None

    def render(self, *args):
        return super().render(*args, _offline_lookup=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        auth.service_token = lambda: "fixture" * 6
        app = FastAPI()
        app.include_router(create_selection_router(store), prefix="/api/bdc")
        app.include_router(
            create_router(SyntheticBdc(Path(folder))),
            prefix="/api/bdc",
            dependencies=[Depends(auth.verify_bdc_service)],
        )
        uvicorn.run(app, host="127.0.0.1", port=58213, access_log=False)
