"""Servidores compatíveis com S3 podem recusar as somas de verificação que o botocore envia por padrão."""
import importlib

import boto3
import pytest
from botocore.awsrequest import AWSResponse


@pytest.fixture
def hybrid(monkeypatch):
    module = importlib.import_module('app.cache.cache_hybrid')
    cache = object.__new__(module.HybridTileCache)
    cache.s3_endpoint = 'http://s3.test:8333'
    params = cache._s3_client_params()
    return boto3.client(**{**params, 'aws_access_key_id': 'teste', 'aws_secret_access_key': 'teste'})


@pytest.fixture
def sync():
    from app.cache.sync_cache import SyncTileCache

    with SyncTileCache() as cache:
        yield cache.s3


@pytest.fixture
def private(tmp_path):
    from types import SimpleNamespace

    from app.v2.artifact_store import private_client

    for name in ('access', 'secret'):
        (tmp_path / name).write_text('teste')
    return private_client(
        SimpleNamespace(s3_access_key_file=tmp_path / 'access', s3_secret_key_file=tmp_path / 'secret'),
        'http://127.0.0.1:9000',
    )


@pytest.mark.parametrize('origin', ['hybrid', 'sync', 'private'])
def test_envio_e_leitura_nao_exigem_soma_de_verificacao(request, origin):
    client = request.getfixturevalue(origin)
    sent = []

    def capture(request, **_):
        sent.append({key.lower() for key in request.headers.keys()})
        return AWSResponse(request.url, 200, {}, None)

    class Raw:
        def stream(self, *_, **__):
            return iter(())

    def respond(request, **kwargs):
        response = capture(request, **kwargs)
        response.raw = Raw()
        return response

    client.meta.events.register('before-send.s3', respond)
    client.put_object(Bucket='cache', Key='peca.png', Body=b'PNG')
    client.get_object(Bucket='cache', Key='peca.png')

    assert len(sent) == 2
    for headers in sent:
        assert not {name for name in headers if 'checksum' in name or name == 'x-amz-trailer'}
        assert 'content-encoding' not in headers
