import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def settings(tmp_path):
    return {
        "TILES_V2_OIDC_ISSUER": "https://auth.lapig.iesa.ufg.br/realms/lapig",
        "TILES_V2_OIDC_AUDIENCE": "imagery-v2-api",
        "TILES_V2_MONGO_DATABASE": "imagery_v2",
        "TILES_V2_LEGACY_MONGO_DATABASE": "archive_custom",
        "TILES_V2_MONGO_URI_FILE": str(tmp_path / "mongo-uri"),
        "TILES_V2_S3_BUCKET": "imagery-v2-private",
        "TILES_V2_LEGACY_S3_BUCKET": "archive-custom",
        "TILES_V2_S3_ACCESS_KEY_FILE": str(tmp_path / "s3-access-key"),
        "TILES_V2_S3_SECRET_KEY_FILE": str(tmp_path / "s3-secret-key"),
    }


def test_bootstrap_imports_only_v2_application_modules():
    code = """
import sys
from app.v2.main import create_app
assert {name for name in sys.modules if name.startswith('app.') and
        not (name == 'app.v2' or name.startswith('app.v2.'))} == set()
assert not {'main', 'ee', 'motor', 'pymongo', 'boto3', 'celery', 'dynaconf'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[2], check=True)


def test_rejects_missing_settings_without_using_legacy_fallbacks(settings):
    from app.v2.config import ConfigError, V2Config

    for key in settings:
        incomplete = {name: value for name, value in settings.items() if name != key}
        incomplete["MONGODB_DB"] = "legacy_db"
        incomplete["S3_BUCKET"] = "legacy-bucket"
        with pytest.raises(ConfigError, match=key):
            V2Config.from_env(incomplete)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("TILES_V2_OIDC_ISSUER", "https://different.test/realms/lapig"),
        ("TILES_V2_OIDC_AUDIENCE", "tvi"),
        ("TILES_V2_MONGO_DATABASE", "tvi"),
        ("TILES_V2_MONGO_DATABASE", "admin"),
        ("TILES_V2_MONGO_DATABASE", "config"),
        ("TILES_V2_MONGO_DATABASE", "local"),
        ("TILES_V2_S3_BUCKET", "tiles-cache"),
        ("TILES_V2_S3_BUCKET", "cache"),
        ("TILES_V2_S3_BUCKET", "private/bucket"),
        ("TILES_V2_MONGO_DATABASE", "imagery/v2"),
        ("TILES_V2_LEGACY_MONGO_DATABASE", " "),
        ("TILES_V2_LEGACY_S3_BUCKET", " "),
        ("TILES_V2_S3_ACCESS_KEY_FILE", "relative-secret"),
        ("TILES_V2_MONGO_URI_FILE", "mongodb://placeholder.invalid"),
        ("TILES_V2_S3_SECRET_KEY_FILE", "/"),
        ("TILES_V2_S3_SECRET_KEY_FILE", "/run/secrets/a/../b"),
    ],
)
def test_rejects_invalid_settings(settings, key, value):
    from app.v2.config import ConfigError, V2Config

    settings[key] = value
    with pytest.raises(ConfigError, match=key):
        V2Config.from_env(settings)


@pytest.mark.parametrize(
    ("destination", "legacy", "name"),
    [
        ("MONGO_DATABASE", "LEGACY_MONGO_DATABASE", "archive_custom"),
        ("MONGO_DATABASE", "LEGACY_MONGO_DATABASE", "ARCHIVE_CUSTOM"),
        ("S3_BUCKET", "LEGACY_S3_BUCKET", "archive-custom"),
    ],
)
def test_rejects_collision_with_custom_legacy_destination(settings, destination, legacy, name):
    from app.v2.config import ConfigError, V2Config

    key = f"TILES_V2_{destination}"
    distinct = V2Config.from_env(settings)
    assert getattr(distinct, destination.lower()) != getattr(distinct, legacy.lower())

    settings[key] = name
    with pytest.raises(ConfigError, match=key):
        V2Config.from_env(settings)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Cookie": "session=legacy-session"},
        {"Authorization": "Basic bGVnYWN5OnBsYWNlaG9sZGVy"},
        {"Authorization": "Bearer bdc-service-placeholder"},
        {"X-BDC-Service-Token": "bdc-service-placeholder"},
    ],
)
def test_bootstrap_keeps_v2_closed_regardless_of_credentials(settings, headers):
    from app.v2.config import V2Config
    from app.v2.main import create_app

    dependencies = object()
    app = create_app(V2Config.from_env(settings), dependencies)
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/api/bdc/best-images").status_code == 404
        for method, path in (
            ("GET", "/api/v2"),
            ("GET", "/api/v2/campaigns/example/imagery"),
            ("POST", "/api/v2/campaigns/example/executions"),
            ("OPTIONS", "/api/v2/campaigns/example/imagery"),
        ):
            response = client.request(method, path, headers=headers)
            assert response.status_code == 503
            assert response.headers["Cache-Control"] == "no-store"
    assert app.state.dependencies is dependencies


def test_no_argument_entrypoint_validates_configuration(monkeypatch, settings):
    from app.v2.config import ConfigError
    from app.v2.main import create_app

    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    assert TestClient(create_app()).get("/healthz").status_code == 200
    monkeypatch.delenv("TILES_V2_OIDC_AUDIENCE")
    with pytest.raises(ConfigError, match="TILES_V2_OIDC_AUDIENCE"):
        create_app()
