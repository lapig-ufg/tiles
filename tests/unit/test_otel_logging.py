import logging
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from loguru import logger


@pytest.fixture
def collector():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.rfile.read(int(self.headers['Content-Length']))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_port}', received
    server.shutdown()
    server.server_close()


def test_registros_chegam_ao_coletor_sem_a_verificacao_de_saude(collector, monkeypatch):
    from app.core import otel

    endpoint, received = collector
    monkeypatch.setenv('OTEL_EXPORTER_OTLP_ENDPOINT', endpoint)
    monkeypatch.setenv('OTEL_EXPORTER_OTLP_COMPRESSION', 'none')
    monkeypatch.setattr(otel, '_logger_provider', None)
    root = logging.getLogger()
    handlers = list(root.handlers)
    otel.setup_otel_logging()
    sink = logger.add(otel.create_loguru_otel_sink(), level='INFO')
    try:
        logger.warning('peça recusada pela origem')
        logging.getLogger('uvicorn.access').warning('GET /health/light 200')
    finally:
        logger.remove(sink)
        otel.shutdown_otel_logging()
        root.handlers[:] = handlers

    assert {path for path, _ in received} == {'/v1/logs'}
    body = b''.join(content for _, content in received)
    assert 'peça recusada pela origem'.encode() in body
    assert b'/health/light' not in body
