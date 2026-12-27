import subprocess
import sys
import textwrap


def test_real_sdk_initialization_waits_for_admission_then_builds_image():
    result = subprocess.run([sys.executable, '-c', textwrap.dedent('''
        import threading
        from pathlib import Path
        from unittest.mock import patch

        import ee
        import fakeredis
        import httplib2
        from google.oauth2.credentials import Credentials
        from app.core import gee_admission as admission

        fixtures = Path(ee.__file__).parent / 'tests'
        coordinator = admission.RedisAdmission(fakeredis.FakeRedis(), admission.AdmissionLimits(
            max_concurrent=1, rate_per_second=50, interactive_reserve=0,
            interactive_rate_reserve=0, wait_seconds=0,
        ))
        occupied = coordinator.acquire()
        requests = []
        def respond(transport, uri, method, body, headers, **kwargs):
            requests.append(uri)
            assert admission.startup_remaining_seconds() is not None
            assert coordinator.redis.zcard('gee:{admission}:shared:active') == 1
            if '/algorithms' in uri:
                content = (fixtures / 'algorithms.json').read_bytes()
            elif 'discovery' in uri:
                content = (fixtures / 'cloud_api_discovery_document.json').read_bytes()
            else:
                raise AssertionError(uri)
            return httplib2.Response({'status': 200}), content

        def catalog(url, **kwargs):
            raise SystemExit(f'A partida depende de um endereço sem prazo: {url}')

        timer = threading.Timer(.1, occupied.release)
        timer.start()
        try:
            with patch.object(admission, 'get_admission_controller', return_value=coordinator), \\
                 patch.object(admission.GoogleAdmissionTransport, '_request_once', respond), \\
                 patch('urllib.request.urlopen', side_effect=catalog):
                with admission.gee_startup():
                    admission.initialize_gee_transport(Credentials(
                        token='test-token', quota_project_id='test-project'))
                image = ee.Image.constant(1).rename('test')
                assert 'test' in image.serialize()
                assert any('/algorithms' in uri for uri in requests)
                assert coordinator.redis.zcard('gee:{admission}:shared:active') == 0
        finally:
            timer.join()
            occupied.release()
    ''')], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_processo_inicia_com_projeto_restrito_e_conecta_no_primeiro_pedido():
    result = subprocess.run([sys.executable, '-c', textwrap.dedent('''
        import asyncio
        import json
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        import ee
        import fakeredis
        import httplib2
        from google.oauth2.credentials import Credentials
        from app.core import gee_admission as admission, gee_auth, gee_pool

        fixtures = Path(ee.__file__).parent / 'tests'
        coordinator = admission.RedisAdmission(fakeredis.FakeRedis(decode_responses=True),
                                               admission.AdmissionLimits(wait_seconds=1))
        restricted, requests = [True], []

        def respond(transport, uri, method, body, headers, **kwargs):
            requests.append(uri)
            if restricted[0] and 'discovery' not in uri:
                content = json.dumps({'error': {'message': 'Your project is in restricted mode.'}}).encode()
                return httplib2.Response({'status': 429}), content
            name = 'algorithms.json' if '/algorithms' in uri else 'cloud_api_discovery_document.json'
            return httplib2.Response({'status': 200}), (fixtures / name).read_bytes()

        pool = Mock()
        pool.acquire.return_value = SimpleNamespace(name='conta', credentials=Credentials(
            token='test-token', quota_project_id='test-project'))
        with patch.object(admission, 'get_admission_controller', return_value=coordinator), \\
             patch.object(admission, 'PACE_BACKOFF_MS', 50), \\
             patch.object(gee_auth, 'settings', {'TILES_ENV': 'production'}), \\
             patch.object(gee_pool.ServiceAccountPool, 'get_instance', return_value=pool), \\
             patch.object(admission.GoogleAdmissionTransport, '_request_once', respond):
            gee_auth.start_earth_engine('processo')
            assert gee_auth.get_gee_manager() is None
            assert coordinator.redis.pttl(coordinator._keys('test-project')[-1]) > 890_000
            restricted[0] = False
            asyncio.run(gee_auth.ensure_gee_initialized())
            assert gee_auth.get_gee_manager() is not None
            assert 'test' in ee.Image.constant(1).rename('test').serialize()
            gee_auth.shutdown_earth_engine()
    ''')], capture_output=True, text=True, timeout=40)
    assert result.returncode == 0, result.stderr
