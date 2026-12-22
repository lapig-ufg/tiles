from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.stac_runtime import configure
from app.mapgrid import mount_mapgrid
from app.modules.stac.transport import Unavailable, _route


def test_swarm_stac(monkeypatch):
    stack = yaml.safe_load(Path("config/swarm/prod.compose.yml").read_text())
    values = stack["services"]["tile"]["environment"]
    for name in ("STAC_INTERNAL_ONLY", "STAC_BUDGETS", "STAC_SERVICE_TOKEN_FILE"):
        monkeypatch.setenv(name, values[name])
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: "x" * 64)
    assert not any(k.startswith("S3_") and k.endswith("_FILE") for k in values)
    settings = dict(values)
    settings["STAC_AWS_FALLBACK"] = yaml.safe_load(values["STAC_AWS_FALLBACK"])
    configure(settings)
    for key, value in (("STAC_LANDSAT_SOURCE", "aws"), ("STAC_SENTINEL_SOURCE", "aws"),
                       ("STAC_AWS_FALLBACK", True), ("S3_ENDPOINT", "https://s3.amazonaws.com")):
        with pytest.raises(RuntimeError):
            configure(dict(settings, **{key: value}))
    with pytest.raises(Unavailable):
        _route("https://usgs-landsat.s3.us-west-2.amazonaws.com/collection02/level-2/standard/path")
    monkeypatch.setenv("STAC_BUDGETS", '{"earth":{},"microsoft":{},"aws":{}}')
    with pytest.raises(RuntimeError):
        configure(settings)


def test_mapgrid_routes(tmp_path):
    (tmp_path / "index.html").write_text("grid")
    (tmp_path / "main.js").write_text("bundle")
    app = FastAPI()
    mount_mapgrid(app, tmp_path)
    with TestClient(app) as client:
        for path in ("/tiles/", "/tiles/landsat", "/tiles/sentinel"):
            assert client.get(path).text == "grid"
        assert client.get("/tiles/main.js").text == "bundle"
        assert client.get("/api/missing").status_code == 404
