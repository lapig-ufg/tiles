import asyncio
import importlib
import time
from concurrent.futures import ThreadPoolExecutor

import fakeredis
import pytest

from app.caller import CallerShare, FairSlots, calling, current_caller, submit


@pytest.fixture
def admission():
    return importlib.import_module('app.core.gee_admission')


@pytest.fixture
def build(admission):
    def make(share=CallerShare(), **limits):
        values = {'max_concurrent': 20, 'rate_per_second': 1000, 'interactive_reserve': 5,
                  'interactive_rate_reserve': 10, 'wait_seconds': 0, **limits}
        client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        return admission.RedisAdmission(client, admission.AdmissionLimits(**values), share=share)
    return make


@pytest.fixture(autouse=True)
def leases():
    # As concessões alimentam métricas globais do processo.
    opened.clear()
    yield
    for lease in opened:
        lease.release()


opened = []


def take(controller, person, count=1, **options):
    with calling(person):
        granted = [controller.acquire(project='p', **options) for _ in range(count)]
    opened.extend(granted)
    return granted


def refused(admission, controller, person):
    with pytest.raises(admission.GoogleAdmissionError) as error:
        take(controller, person)
    return error.value.reason


def test_uma_pessoa_nao_alcanca_as_vagas_dos_demais(admission, build):
    controller = build()
    ana = take(controller, 'ana', 15)
    assert refused(admission, controller, 'ana') == 'caller_share'
    take(controller, 'bia', 5)
    assert refused(admission, controller, 'caio') == 'concurrency'

    ana.pop().release()
    assert refused(admission, controller, 'ana') == 'caller_share'
    assert refused(admission, controller, 'bia') == 'caller_share'
    take(controller, 'caio')


def test_liberar_zera_a_contagem_da_pessoa(build):
    controller = build()
    for lease in take(controller, 'ana', 15):
        lease.release()
    assert not controller.redis.keys('*caller*active')
    take(controller, 'ana', 15)


def test_sem_pessoa_identificada_vale_apenas_o_limite_comum(admission, build):
    controller = build()
    take(controller, None, 20)
    assert refused(admission, controller, None) == 'concurrency'


def test_segundo_plano_nao_conta_para_a_pessoa(build):
    controller = build()
    take(controller, 'ana', 10, background=True)
    take(controller, 'ana', 5)


def test_reserva_zero_desliga_a_regra(build):
    take(build(CallerShare(reserve=0)), 'ana', 20)


def test_taxa_por_segundo_segue_a_mesma_proporcao(admission, build):
    controller = build(max_concurrent=20, rate_per_second=40)
    for _ in range(30):
        take(controller, 'ana')[0].release()
    assert refused(admission, controller, 'ana') == 'caller_share'
    for _ in range(10):
        take(controller, 'bia')[0].release()
    assert refused(admission, controller, 'caio') == 'rate'


def test_concessao_longa_continua_contando(build, admission):
    controller = build(max_concurrent=2, interactive_reserve=0, lease_seconds=.3,
                       share=CallerShare(share=1, reserve=1))
    lease, = take(controller, 'ana')
    time.sleep(.6)
    assert refused(admission, controller, 'ana') == 'caller_share'
    lease.release()


def test_identificador_da_pessoa_nao_chega_ao_redis(build):
    controller = build()
    take(controller, 'f3b1c2d4-usuario')
    stored = ' '.join(controller.redis.keys('*'))
    stored += ' '.join(str(controller.redis.zrange(key, 0, -1)) for key in controller.redis.keys('*')
                       if controller.redis.type(key) == 'zset')
    assert 'usuario' not in stored


def test_limites_por_pessoa_ficam_fora_da_politica_gravada(admission):
    assert set(vars(admission.AdmissionLimits())) == {
        'max_concurrent', 'rate_per_second', 'interactive_reserve', 'interactive_rate_reserve',
        'wait_seconds', 'background_wait_seconds', 'lease_seconds', 'cooldown_seconds',
        'restricted_cooldown_seconds'}


@pytest.mark.parametrize('values', [{'share': 0}, {'reserve': -1}, {'share': True}, {'reserve': 1.5}])
def test_recusa_parte_invalida(values):
    with pytest.raises(ValueError):
        CallerShare(**values)


def test_fila_do_processo_reserva_lugar_aos_demais():
    slots = FairSlots(6, CallerShare(share=2, reserve=2))
    assert [slots.acquire('ana') for _ in range(5)] == [True] * 4 + [False]
    assert slots.acquire('bia') and slots.acquire(None)
    assert not slots.acquire('caio')
    slots.release('ana')
    assert not slots.acquire('ana')
    assert slots.acquire('caio')


def test_thread_do_executor_conhece_a_pessoa():
    with ThreadPoolExecutor(1) as pool:
        with calling('ana'):
            expected = current_caller()
            assert submit(pool, current_caller).result() == expected
        assert submit(pool, current_caller).result() is None


def test_montagem_da_camada_conhece_a_pessoa():
    layers = importlib.import_module('app.api.layers')

    async def build_layer():
        with calling('ana'):
            return current_caller(), await layers._run_ee_builder(current_caller)

    expected, seen = asyncio.run(build_layer())
    assert expected and seen == expected
