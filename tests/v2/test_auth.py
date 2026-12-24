import asyncio
import json
import time

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.v2.config import OIDC_AUDIENCE, OIDC_ISSUER

READINESS = "/api/v2/imagery/readiness"
DISCOVERY = f"{OIDC_ISSUER}/.well-known/openid-configuration"
JWKS = f"{OIDC_ISSUER}/protocol/openid-connect/certs"


@pytest.fixture
def settings(tmp_path):
    return {
        "TILES_V2_OIDC_ISSUER": OIDC_ISSUER,
        "TILES_V2_OIDC_AUDIENCE": OIDC_AUDIENCE,
        "TILES_V2_MONGO_DATABASE": "imagery_v2",
        "TILES_V2_LEGACY_MONGO_DATABASE": "archive",
        "TILES_V2_MONGO_URI_FILE": str(tmp_path / "mongo"),
        "TILES_V2_S3_BUCKET": "imagery-v2-private",
        "TILES_V2_LEGACY_S3_BUCKET": "archive",
        "TILES_V2_S3_ACCESS_KEY_FILE": str(tmp_path / "access"),
        "TILES_V2_S3_SECRET_KEY_FILE": str(tmp_path / "secret"),
        "TILES_V2_OIDC_SERVICE_ACCOUNTS": json.dumps(
            {"tvi": "account-a", "other": "account-b"}
        ),
    }


@pytest.fixture(scope="module")
def keys():
    return {
        kid: rsa.generate_private_key(public_exponent=65537, key_size=2048)
        for kid in ("first", "second")
    }


@pytest.fixture
def provider(keys):
    class Provider:
        calls = []
        active = "first"
        failure = None
        discovery = None
        now = 0

        async def respond(self, request):
            self.calls.append(str(request.url))
            await asyncio.sleep(0)
            if request.url == DISCOVERY:
                if self.discovery is not None:
                    return self.discovery
                return httpx.Response(200, json={"issuer": OIDC_ISSUER, "jwks_uri": JWKS})
            assert request.url == JWKS
            if self.failure:
                result = self.failure(request)
                return await result if asyncio.iscoroutine(result) else result
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(keys[self.active].public_key()))
            return httpx.Response(200, json={"keys": [dict(key, kid=self.active, alg="RS256", use="sig")]})

    return Provider()


@pytest.fixture
def client(settings, provider):
    from app.v2.config import V2Config
    from app.v2.main import V2Dependencies, create_app

    app = create_app(
        V2Config.from_env(settings),
        V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond), monotonic=lambda: provider.now),
    )
    with TestClient(app) as test_client:
        yield test_client


def token(keys, *, kid="first", signing_key="first", headers=None, **overrides):
    now = int(time.time())
    claims = dict(iss=OIDC_ISSUER, aud=OIDC_AUDIENCE, azp="tvi", sub="account-a",
                  iat=now - 1, exp=now + 60, nbf=now - 1, scope="imagery:read")
    claims.update(overrides)
    return jwt.encode(claims, keys[signing_key], algorithm="RS256", headers={"kid": kid, **(headers or {})})


def bearer(value):
    return {"Authorization": f"Bearer {value}"}


def test_readiness_requires_authentication_without_connecting_on_startup(settings):
    from app.v2.config import V2Config
    from app.v2.main import create_app

    with TestClient(create_app(V2Config.from_env(settings))) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get(READINESS).status_code == 401


def test_authenticated_readiness_reports_actual_unavailable_capabilities(client, keys, provider):
    response = client.get(READINESS, headers=bearer(token(keys)))
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "contract": "tvi-imagery-v2.2", "privateStorage": False, "snapshotImport": False,
        "historicalReferences": False, "frozenProfiles": False, "pointSeries": False, "sources": {"gee": False, "bdc": False},
    }
    assert provider.calls == [DISCOVERY, JWKS]


@pytest.mark.parametrize("authorization", ["Basic abc", "Bearer abc", "Bearer  a.b.c", "Bearer a.b.c, a.b.c", "Bearer a.b." ])
def test_malformed_authorization_is_rejected_before_network(client, provider, authorization):
    assert client.get(READINESS, headers={"Authorization": authorization}).status_code == 401
    assert provider.calls == []


def test_duplicate_authorization_is_rejected(client, provider, keys):
    header = ("Authorization", f"Bearer {token(keys)}")
    assert client.get(READINESS, headers=[header, header]).status_code == 401
    assert provider.calls == []


@pytest.mark.parametrize("overrides", [
    {"iss": "https://other.invalid"}, {"aud": ["other"]}, {"aud": [OIDC_AUDIENCE, 1]},
    {"exp": 0}, {"exp": True}, {"exp": "9999999999"}, {"iat": 9999999999},
    {"iat": "0"}, {"iat": None}, {"nbf": 9999999999}, {"nbf": False}, {"nbf": None},
    {"nbf": 9999999999, "exp": 9999999998}, {"iat": 2, "exp": 1},
    {"sub": "human", "preferred_username": "service-account-tvi", "email": "tvi@example.invalid"},
    {"azp": "other"}, {"azp": []}, {"sub": 1}, {"azp": "tvi", "sub": "account-b"},
])
def test_rejects_invalid_claims_and_principal_pairs(client, keys, overrides):
    value = token(keys, **overrides)
    response = client.get(READINESS, headers=bearer(value))
    assert response.status_code == 401
    assert value not in response.text


@pytest.mark.parametrize("scope", ["", "cache:read cache:write", "imagery:reader", "cache:read\timagery:read"])
def test_readiness_requires_exact_scope(client, keys, scope):
    assert client.get(READINESS, headers=bearer(token(keys, scope=scope))).status_code == 403


def test_rejects_invalid_rsa_signature(client, keys):
    assert client.get(READINESS, headers=bearer(token(keys, signing_key="second"))).status_code == 401


@pytest.mark.parametrize("headers", [{"jku": "https://elsewhere.invalid"}, {"x5u": "https://elsewhere.invalid"}, {"crit": ["unknown"]}])
def test_rejects_token_key_urls_and_extensions(client, keys, provider, headers):
    assert client.get(READINESS, headers=bearer(token(keys, headers=headers))).status_code == 401
    assert provider.calls == []


@pytest.mark.parametrize("algorithm", ["none", "HS256"])
def test_rejects_algorithms_other_than_rs256(client, provider, algorithm):
    value = jwt.encode({"azp": "tvi"}, "" if algorithm == "none" else "x" * 32,
                       algorithm=algorithm, headers={"kid": "first"})
    assert client.get(READINESS, headers=bearer(value)).status_code == 401
    assert provider.calls == []


def test_accepts_keycloak_audience_list(client, keys):
    response = client.get(READINESS, headers=bearer(token(keys, aud=["account", OIDC_AUDIENCE])))
    assert response.json()["contract"] == "tvi-imagery-v2.2"


def test_unknown_key_refreshes_after_cooldown_and_revokes_previous_keys(client, provider, keys):
    assert client.get(READINESS, headers=bearer(token(keys))).json()["contract"]
    provider.active = "second"
    provider.now = 60
    value = token(keys, kid="second", signing_key="second")
    assert client.get(READINESS, headers=bearer(value)).json()["contract"]
    assert client.get(READINESS, headers=bearer(token(keys))).status_code == 401
    assert provider.calls == [DISCOVERY, JWKS] * 2


def test_outage_keeps_only_fresh_keys(client, provider, keys):
    assert client.get(READINESS, headers=bearer(token(keys))).json()["contract"]
    provider.now = 60
    provider.failure = lambda request: httpx.Response(500, text="synthetic-private-message")
    response = client.get(READINESS, headers=bearer(token(keys, kid="unknown")))
    assert response.status_code == 503
    assert "synthetic-private-message" not in response.text
    assert client.get(READINESS, headers=bearer(token(keys))).json()["contract"]
    provider.now = 600
    assert client.get(READINESS, headers=bearer(token(keys))).json() == {
        "detail": "Autenticação indisponível"
    }


@pytest.mark.parametrize("failure", ["redirect", "oversized", "timeout"])
def test_provider_failure_is_bounded_and_never_redirects(client, provider, keys, failure):
    def fail(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic-provider-message")
        if failure == "redirect":
            return httpx.Response(302, headers={"location": "https://elsewhere.invalid/"})
        return httpx.Response(200, content=b"x" * (128 * 1024 + 1))

    provider.failure = fail
    response = client.get(READINESS, headers=bearer(token(keys)))
    assert response.status_code == 503
    assert response.json() == {"detail": "Autenticação indisponível"}
    assert provider.calls == [DISCOVERY, JWKS]


def test_rejects_oversized_headers_and_unexpected_body(client, provider):
    assert client.get(READINESS, headers={"X-Test": "a" * 40000}).status_code == 431
    assert client.request("GET", READINESS, content=b"data").status_code == 413
    assert provider.calls == []


def test_empty_allowlist_never_accepts_a_service_principal(settings, provider, keys):
    from app.v2.config import V2Config
    from app.v2.main import V2Dependencies, create_app

    settings["TILES_V2_OIDC_SERVICE_ACCOUNTS"] = "{}"
    app = create_app(V2Config.from_env(settings), V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond)))
    with TestClient(app) as client:
        assert client.get(READINESS, headers=bearer(token(keys))).status_code == 401
    assert provider.calls == []


@pytest.mark.parametrize("value", ["null", "[]", '{"tvi":""}', '{"tvi":"bad space"}', '{"tvi":"a","tvi":"b"}'])
def test_invalid_allowlist_fails_with_sanitized_config_error(settings, value):
    from app.v2.config import ConfigError, V2Config

    settings["TILES_V2_OIDC_SERVICE_ACCOUNTS"] = value
    with pytest.raises(ConfigError, match="TILES_V2_OIDC_SERVICE_ACCOUNTS"):
        V2Config.from_env(settings)


def test_concurrent_unknown_keys_share_one_refresh(settings, provider, keys):
    from app.v2.config import V2Config
    from app.v2.main import V2Dependencies, create_app

    app = create_app(
        V2Config.from_env(settings),
        V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond), monotonic=lambda: provider.now),
    )

    async def requests():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get(READINESS, headers=bearer(token(keys)))).json()["contract"]
            provider.now = 60
            responses = await asyncio.gather(*(
                client.get(READINESS, headers=bearer(token(keys, kid=f"unknown-{index}")))
                for index in range(12)
            ))
            assert {response.status_code for response in responses} == {401}
            response = await client.get(READINESS, headers=bearer(token(keys, kid="another")))
            assert response.status_code == 401

    asyncio.run(requests())
    assert provider.calls == [DISCOVERY, JWKS] * 2


def test_protects_readiness_from_unframed_asgi_request_body(settings, provider, keys):
    from app.v2.config import V2Config
    from app.v2.main import V2Dependencies, create_app

    app = create_app(
        V2Config.from_env(settings), V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond))
    )

    async def send_body():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            request = client.build_request("GET", READINESS, headers=bearer(token(keys)), content=b"data")
            del request.headers["content-length"]
            response = await client.send(request)
            assert response.status_code == 413

    asyncio.run(send_body())
    assert provider.calls == []


def test_rejects_discovery_url_outside_the_fixed_key_endpoint(client, provider, keys):
    provider.discovery = httpx.Response(
        200, json={"issuer": OIDC_ISSUER, "jwks_uri": "https://elsewhere.invalid/keys"}
    )
    assert client.get(READINESS, headers=bearer(token(keys))).json() == {
        "detail": "Autenticação indisponível"
    }
    assert provider.calls == [DISCOVERY]


def test_applies_total_deadline_to_a_stalled_provider(client, provider, keys, monkeypatch):
    from app.v2 import jwks

    async def stall(request):
        await asyncio.sleep(1)
        return httpx.Response(200)

    monkeypatch.setattr(jwks, "REFRESH_TIMEOUT", 0.01)
    provider.failure = stall
    assert client.get(READINESS, headers=bearer(token(keys))).json() == {
        "detail": "Autenticação indisponível"
    }
    assert provider.calls == [DISCOVERY, JWKS]


@pytest.mark.parametrize(
    ("host", "root_path"),
    [
        ("[", ""),
        ("tiles.invalid?", ""),
        ("tiles.invalid", "/mounted"),
        ("tiles.invalid", "/mounted.v2"),
    ],
)
def test_readiness_guards_follow_the_asgi_route(settings, provider, keys, host, root_path):
    from app.v2.config import V2Config
    from app.v2.main import V2Dependencies, create_app

    app = create_app(
        V2Config.from_env(settings),
        V2Dependencies(oidc_transport=httpx.MockTransport(provider.respond)),
    )
    # Starlette resolves the mounted path from ASGI scope independently of Host.
    path = f"{root_path}{READINESS}"

    async def request_readiness():
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, root_path=root_path), base_url="http://test"
        ) as client:
            headers = {"Host": host, **bearer(token(keys))}
            response = await client.get(path, headers={**headers, "X-Test": "a" * 40000})
            assert response.status_code == 431
            response = await client.request("GET", path, headers=headers, content=b"data")
            assert response.status_code == 413
            response = await client.get(path, headers={"Host": host})
            assert response.status_code == 401
            assert provider.calls == []
            response = await client.get(path, headers=headers)
            assert response.status_code == 503
            assert response.json()["contract"] == "tvi-imagery-v2.2"

    asyncio.run(request_readiness())
    assert provider.calls == [DISCOVERY, JWKS]


def test_queda_do_provedor_tolera_chaves_recem_vencidas(client, provider, keys):
    assert client.get(READINESS, headers=bearer(token(keys))).json()["contract"]
    provider.failure = lambda request: httpx.Response(500)
    provider.now = 301
    assert client.get(READINESS, headers=bearer(token(keys))).json()["contract"]
    unknown = client.get(READINESS, headers=bearer(token(keys, kid="unknown")))
    assert unknown.json() == {"detail": "Autenticação indisponível"}
    provider.now = 601
    assert client.get(READINESS, headers=bearer(token(keys))).json() == {"detail": "Autenticação indisponível"}
