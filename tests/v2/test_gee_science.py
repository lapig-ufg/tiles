import copy
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from app.v2 import gee_catalog
from app.v2.gee_science import select_scenes
from test_manifests import api, keys, mongo, provider, settings


def projection():
    entry = {
        "collection_id": "LANDSAT/LC08/C02/T1_L2",
        "vis_params": {
            "bands": ["SR_B4", "SR_B3", "SR_B2"],
            "min": [0, 0, 0],
            "max": [0.3, 0.3, 0.3],
            "gamma": [1.1],
        },
    }
    return {
        "revision": 1,
        "mappings": [{"start_year": 1984, "end_year": 2024, "collection": entry["collection_id"]}],
        "profiles": [
            {"name": "rgb", "display_name": "Cor natural", "category": "landsat", "satellite_configs": [entry]},
            {
                "name": "s2-rgb",
                "display_name": "Cor natural",
                "category": "sentinel",
                "band_config": {"original_bands": ["B4", "B3", "B2"]},
                "vis_params": {"bands": ["B4", "B3", "B2"], "min": [0, 0, 0], "max": [3000, 3000, 3000]},
            },
        ],
    }


def test_catalog_revision_is_atomic(api):
    _, db = api
    source = projection()
    with ThreadPoolExecutor(3) as pool:
        digests = list(pool.map(lambda _: gee_catalog.publish(db, source), range(3)))
    assert len(set(digests)) == 1
    changed = copy.deepcopy(source)
    changed["profiles"][0]["satellite_configs"][0]["vis_params"]["min"] = [0.05, 0.05, 0.05]
    with pytest.raises(HTTPException):
        gee_catalog.publish(db, changed)
    changed["revision"] = 2
    gee_catalog.publish(db, changed)
    with pytest.raises(HTTPException):
        gee_catalog.publish(db, source)
    assert gee_catalog.load(db)["data"] == changed
    invalid = copy.deepcopy(changed)
    invalid["revision"] = 3
    invalid["mappings"].append(dict(invalid["mappings"][0]))
    with pytest.raises(HTTPException):
        gee_catalog.publish(db, invalid)
    assert gee_catalog.load(db)["data"]["revision"] == 2


def test_real_gee_sdk_comparison():
    import subprocess
    import sys
    from pathlib import Path

    path = Path(__file__).with_name("gee_sdk_cases.py")
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--confcutdir=" + str(path.parent), str(path)],
        check=True,
        timeout=90,
    )


def test_fallback_is_distinct_from_empty_and_from_unversioned():
    collection = "LANDSAT/LC08/C02/T1_L2"
    feature = {"id": collection + "/known", "bands": [{"id": "SR_B1"}], "version": 7}
    assert select_scenes([feature], collection, ["SR_B2"])["mode"] == "fallback"
    assert select_scenes([], collection, ["SR_B2"])["scenes"] == []
    complete = [dict(feature, id=f"{collection}/{name}", bands=[{"id": "SR_B2"}]) for name in ("nublada", "limpa")]
    chosen = select_scenes([*complete, feature], collection, ["SR_B2"])
    assert chosen == {"mode": "best", "scenes": [{"id": collection + "/limpa", "version": 7}]}
    with pytest.raises(HTTPException):
        select_scenes([dict(feature, version=None)], collection, ["SR_B2"])


def test_private_transport_uses_existing_global_budget(monkeypatch, tmp_path):
    import subprocess
    import time

    import httpx
    import redis

    from app.core.gee_admission import AdmissionLimits, GoogleAdmissionError, RedisAdmission
    from app.v2.gee_science import PrivateGeeTransport
    from app.v2.science_runtime import background_traffic

    container = subprocess.check_output(
        ["docker", "run", "-d", "--rm", "-p", "127.0.0.1::6379", "valkey/valkey:8.1.11"], text=True
    ).strip()
    try:
        port = (
            subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True).strip().split(":")[-1]
        )
        conn = redis.Redis(host="127.0.0.1", port=int(port), decode_responses=True, socket_timeout=0.5)
        for _ in range(50):
            try:
                if conn.ping():
                    break
            except redis.ConnectionError:
                time.sleep(0.1)
        limits = AdmissionLimits(
            max_concurrent=1,
            rate_per_second=50,
            interactive_reserve=0,
            interactive_rate_reserve=0,
            wait_seconds=0,
        )
        legacy = RedisAdmission(conn, limits)
        private = PrivateGeeTransport("private-project", RedisAdmission(conn, limits, require_policy=True))
        with pytest.raises(GoogleAdmissionError):
            private.controller.acquire(project="private-project", operation="sdk", background=False)
        from app.core.gee_admission import POLICY_KEY, provision_policy
        from dataclasses import replace

        assert provision_policy(conn, limits) == provision_policy(conn, limits)
        changed = replace(limits, lease_seconds=limits.lease_seconds + 1)
        with pytest.raises(GoogleAdmissionError):
            provision_policy(conn, changed)
        for strict in (False, True):
            with pytest.raises(GoogleAdmissionError):
                RedisAdmission(conn, changed, require_policy=strict).acquire(project="p")
        from concurrent.futures import ThreadPoolExecutor

        alternate = replace(limits, wait_seconds=0.3)
        conn.delete(POLICY_KEY)
        with ThreadPoolExecutor(2) as pool:
            attempts = [pool.submit(provision_policy, conn, candidate) for candidate in (limits, alternate)]
            assert sum(future.exception() is None for future in attempts) == 1
        conn.delete(POLICY_KEY)
        provision_policy(conn, limits)
        import sys

        uri_file = tmp_path / "valkey-uri"
        uri_file.write_text(f"redis://127.0.0.1:{port}/1")
        args = [sys.executable, "-m", "app.v2.provision_admission", "gee", "--uri-file", str(uri_file)]
        registered = subprocess.check_output(args, text=True).strip()
        assert len(registered) == 64 and subprocess.check_output(args, text=True).strip() == registered
        script = """import sys,redis
from app.core.gee_admission import RedisAdmission, AdmissionLimits, GoogleAdmissionError
try: RedisAdmission(redis.Redis(port=int(sys.argv[1])),AdmissionLimits(max_concurrent=2,interactive_reserve=0,wait_seconds=0),require_policy=True).acquire(project='p')
except GoogleAdmissionError as e: sys.exit(0 if e.reason=='policy_mismatch' else 2)
sys.exit(1)"""
        subprocess.run([sys.executable, "-c", script, port], check=True)
        held = legacy.acquire(project="private-project", operation="sdk", background=False)
        try:
            with pytest.raises(GoogleAdmissionError):
                private.request("https://oauth2.googleapis.com/token", method="POST")
        finally:
            held.release()
        calls = []
        client = httpx.Client

        def respond(request):
            for key in legacy._keys("private-project")[::5]:
                assert conn.zcard(key) == 1
                assert conn.zcard(key.replace(":active", ":active_bg")) == 1
            calls.append(request.url.path)
            return httpx.Response(200, content=b"ok")

        monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond)))
        token = background_traffic.set(True)
        try:
            for path in (
                "https://oauth2.googleapis.com/token",
                "https://earthengine.googleapis.com/$discovery/rest",
                "https://earthengine.googleapis.com/v1/projects/private-project/value:compute",
                "https://earthengine.googleapis.com/v1/projects/private-project/maps",
                "https://earthengine.googleapis.com/v1/projects/private-project/maps/f/tiles/10/512/512",
            ):
                _, data = private.request(path)
                assert data == b"ok"
        finally:
            background_traffic.reset(token)
        assert len(calls) == 5
        conn.close()
    finally:
        subprocess.run(["docker", "rm", "-f", container], check=True, stdout=subprocess.DEVNULL)


def test_catalog_cli(api, tmp_path):
    import json
    import os
    import subprocess
    import sys
    from dataclasses import fields

    client, db = api
    config = client.app.state.config
    environ = {"PYTHONPATH": os.environ.get("PYTHONPATH", ""), "PATH": os.defpath}
    environ.update(
        {"TILES_V2_" + f.name.upper(): str(getattr(config, f.name)) for f in fields(config) if f.init}
    )
    source = tmp_path / "catalog.json"
    source.write_text(json.dumps(projection()))
    args = [sys.executable, "-m", "app.v2.import_catalog", str(source)]
    first = subprocess.run(args, env=environ, capture_output=True, text=True, check=True)
    assert json.loads(first.stdout)["digest"] == gee_catalog.load(db)["digest"]
    assert subprocess.run(args, env=environ, capture_output=True, text=True, check=True).stdout == first.stdout
    source.write_text('{"revision":1,"revision":2}')
    assert subprocess.run(args, env=environ, capture_output=True).returncode == 1
