"""Ritmo reduzido de um projeto do Earth Engine em modo restrito."""
import importlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import fakeredis
import pytest

RESTRICTED = json.dumps({'error': {'message': 'Your project is in restricted mode.'}}).encode()


@pytest.fixture
def admission():
    return importlib.import_module('app.core.gee_admission')


@pytest.fixture
def client():
    url = os.environ.get('GEE_PACE_TEST_REDIS_URL')
    if not url:
        yield fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        return
    import redis
    connection = redis.Redis.from_url(url, decode_responses=True)
    assert connection.dbsize() == 0, 'o banco de teste precisa estar vazio'
    yield connection
    connection.flushdb()


@pytest.fixture
def build(admission, client):
    def make(**limits):
        values = dict(max_concurrent=20, rate_per_second=1000, interactive_reserve=15,
                      interactive_rate_reserve=10, wait_seconds=0, background_wait_seconds=0)
        return admission.RedisAdmission(client, admission.AdmissionLimits(**{**values, **limits}))
    return make


def pace_key(controller, project='p'):
    return controller._keys(project)[-1].replace(':pause', ':pace')


def pace(controller, project='p'):
    return controller.redis.hgetall(pace_key(controller, project))


def restrict(admission, controller, project='p', lease=None, **options):
    lease = lease or controller.acquire(project=project, **options)
    with pytest.raises(admission.GoogleAdmissionError) as error:
        lease.response(429, content=RESTRICTED)
    lease.release()
    assert error.value.reason == 'project_restricted'
    assert error.value.http_status == 429
    return error.value


def end_backoff(controller, project='p'):
    controller.redis.hset(pace_key(controller, project), 'until', 0)


def accept(controller, times=1, project='p'):
    for _ in range(times):
        lease = controller.acquire(project=project)
        lease.response(200)
        lease.release()


def refusal(admission, controller, **options):
    with pytest.raises(admission.GoogleAdmissionError) as error:
        controller.acquire(**{'project': 'p', **options})
    return error.value


def test_projeto_restrito_continua_com_quatro_vagas_depois_do_recuo(admission, build):
    controller = build()
    assert restrict(admission, controller).retry_after <= 2
    waiting = refusal(admission, controller)
    assert waiting.reason == 'project_restricted'
    assert 1 < waiting.retry_after <= 2
    end_backoff(controller)
    leases = [controller.acquire(project='p') for _ in range(4)]
    assert refusal(admission, controller).reason == 'project_restricted'
    leases.pop().release()
    controller.acquire(project='p').release()
    for lease in leases:
        lease.release()


def test_recusas_de_chamadas_simultaneas_reduzem_uma_unica_vez(admission, build):
    controller = build()
    first = [controller.acquire(project='p') for _ in range(4)]
    for lease in first:
        restrict(admission, controller, lease=lease)
    assert pace(controller)['limit'] == '4'
    end_backoff(controller)
    second = [controller.acquire(project='p') for _ in range(4)]
    for lease in second:
        restrict(admission, controller, lease=lease)
    assert pace(controller)['limit'] == '2'


def test_reducao_vai_ate_uma_vaga_e_o_recuo_dobra_ate_um_minuto(admission, build):
    controller = build()
    seen = []
    for _ in range(8):
        delay = restrict(admission, controller).retry_after
        seen.append((int(pace(controller)['limit']), round(delay)))
        end_backoff(controller)
    assert seen == [(4, 2), (2, 4), (1, 8), (1, 16), (1, 32), (1, 60), (1, 60), (1, 60)]


def test_resposta_aceita_zera_o_recuo(admission, build):
    controller = build()
    for _ in range(3):
        restrict(admission, controller)
        end_backoff(controller)
    accept(controller)
    assert round(restrict(admission, controller).retry_after) == 2


def test_limite_sobe_uma_vaga_a_cada_dez_respostas_por_vaga(admission, build):
    controller = build()
    restrict(admission, controller)
    end_backoff(controller)
    accept(controller, 39)
    assert pace(controller)['limit'] == '4'
    accept(controller)
    assert pace(controller)['limit'] == '5'
    accept(controller, 49)
    assert pace(controller)['limit'] == '5'
    accept(controller)
    assert pace(controller)['limit'] == '6'


def test_resposta_de_chamada_anterior_nao_conta_para_a_subida(admission, build):
    controller = build()
    old = controller.acquire(project='p')
    restrict(admission, controller)
    end_backoff(controller)
    old.response(200)
    old.release()
    assert pace(controller)['ok'] == '0'


@pytest.mark.parametrize('status', [500, 503])
def test_falha_do_google_nao_conta_como_aceite(admission, build, status):
    controller = build()
    restrict(admission, controller)
    end_backoff(controller)
    lease = controller.acquire(project='p')
    lease.response(status)
    lease.release()
    assert pace(controller)['ok'] == '0'


def test_chegar_ao_teto_volta_ao_normal_e_libera_o_segundo_plano(admission, build):
    controller = build(max_concurrent=5, interactive_reserve=3)
    restrict(admission, controller)
    end_backoff(controller)
    assert refusal(admission, controller, background=True).retry_after > 890
    accept(controller, 40)
    assert not pace(controller)
    controller.acquire(project='p', background=True).release()
    leases = [controller.acquire(project='p') for _ in range(5)]
    assert refusal(admission, controller).reason == 'concurrency'
    for lease in leases:
        lease.release()


def test_uma_hora_sem_recusa_volta_ao_normal(admission, build):
    controller = build()
    restrict(admission, controller)
    remaining = int(pace(controller)['expires']) - time.time() * 1000
    assert 3590_000 < remaining <= 3600_000
    controller.redis.hset(pace_key(controller), 'expires', 1)
    controller.redis.delete(controller._keys('p')[-1])
    controller.acquire(project='p').release()
    assert not pace(controller)


def test_o_estado_vence_sozinho(admission, build):
    controller = build()
    restrict(admission, controller)
    assert 0 < controller.redis.pttl(pace_key(controller)) <= 7200_000


def test_projeto_restrito_nao_reduz_outro_projeto(admission, build):
    controller = build()
    restrict(admission, controller)
    healthy = [controller.acquire(project='q') for _ in range(20)]
    for lease in healthy:
        lease.release()


def test_espera_do_projeto_restrito_nao_ocupa_a_fila_dos_demais(admission, build):
    controller = build(wait_seconds=1.5)
    restrict(admission, controller)
    end_backoff(controller)
    held = [controller.acquire(project='p') for _ in range(4)]

    def wait():
        with pytest.raises(admission.GoogleAdmissionError) as error:
            controller.acquire(project='p')
        return error.value.reason

    with ThreadPoolExecutor(max_workers=32) as executor:
        waiting = [executor.submit(wait) for _ in range(32)]
        time.sleep(.6)
        started = time.monotonic()
        for _ in range(5):
            controller.acquire(project='q').release()
        elapsed = time.monotonic() - started
        assert {future.result() for future in waiting} == {'project_restricted'}
    assert elapsed < .5
    for lease in held:
        lease.release()
    assert controller._pending._used == controller._paced_pending._used == 0


@pytest.mark.asyncio
async def test_espera_assincrona_nao_ocupa_a_fila_dos_demais(admission, build):
    import asyncio
    controller = build(wait_seconds=1.5)
    restrict(admission, controller)
    end_backoff(controller)
    held = [controller.acquire(project='p') for _ in range(4)]
    waiting = [asyncio.create_task(controller.acquire_async(project='p')) for _ in range(32)]
    await asyncio.sleep(.6)
    lease = await controller.acquire_async(project='q')
    lease.release()
    errors = await asyncio.gather(*waiting, return_exceptions=True)
    assert {error.reason for error in errors} == {'project_restricted'}
    for lease in held:
        lease.release()
    assert controller._pending._used == controller._paced_pending._used == 0


def test_quem_espera_recebe_a_vaga_que_abre(admission, build):
    controller = build(wait_seconds=3)
    restrict(admission, controller)
    end_backoff(controller)
    held = [controller.acquire(project='p') for _ in range(4)]
    with ThreadPoolExecutor(max_workers=1) as executor:
        waiting = executor.submit(controller.acquire, project='p')
        time.sleep(.2)
        held.pop().release()
        held.append(waiting.result(timeout=2))
    for lease in held:
        lease.release()


def test_segundo_plano_espera_a_pausa_e_nunca_toma_a_ultima_vaga(admission, build):
    controller = build()
    restrict(admission, controller)
    end_backoff(controller)
    paused = refusal(admission, controller, background=True)
    assert paused.reason == 'project_restricted'
    assert 890 < paused.retry_after <= 900
    controller.redis.delete(controller._keys('p')[-1])
    first = controller.acquire(project='p', background=True)
    second = refusal(admission, controller, background=True)
    assert second.reason == 'project_restricted'
    assert second.retry_after == 900
    interactive = [controller.acquire(project='p') for _ in range(3)]
    first.release()
    assert refusal(admission, controller, background=True).reason == 'project_restricted'
    controller.acquire(project='p').release()
    for lease in interactive:
        lease.release()


def test_recusa_do_segundo_plano_informa_a_pausa_inteira(admission, build):
    assert restrict(admission, build(), background=True).retry_after == 900


def test_pausa_da_versao_anterior_vira_ritmo_reduzido(admission, build):
    controller = build()
    controller.redis.set(controller._keys('p')[-1], 'project_restricted', px=900_000)
    leases = [controller.acquire(project='p') for _ in range(4)]
    assert refusal(admission, controller).reason == 'project_restricted'
    assert refusal(admission, controller, background=True).retry_after > 890
    for lease in leases:
        lease.release()


def test_versao_anterior_entende_a_pausa_gravada(admission, build):
    controller = build()
    restrict(admission, controller)
    key = controller._keys('p')[-1]
    assert controller.redis.get(key) == 'project_restricted'
    assert 890_000 < controller.redis.pttl(key) <= 900_000


def test_limite_comum_durante_o_ritmo_conta_so_como_recuo(admission, build):
    controller = build()
    restrict(admission, controller)
    end_backoff(controller)
    lease = controller.acquire(project='p')
    lease.response(429, '7')
    lease.release()
    assert lease.retry_after == 7
    assert pace(controller)['limit'] == '4'
    waiting = refusal(admission, controller)
    assert 6 < waiting.retry_after <= 7


def test_espera_pedida_pelo_google_prevalece_sobre_o_recuo(admission, build):
    controller = build()
    lease = controller.acquire(project='p')
    with pytest.raises(admission.GoogleAdmissionError) as error:
        lease.response(429, '40', content=RESTRICTED)
    lease.release()
    assert error.value.retry_after == 40
    assert 39 < refusal(admission, controller).retry_after <= 40


def test_cota_propria_recusa_na_hora_e_mantem_o_motivo(admission, build):
    controller = build(wait_seconds=5)
    restrict(admission, controller, own_quota=True)
    started = time.monotonic()
    assert refusal(admission, controller, own_quota=True).reason == 'project_restricted'
    end_backoff(controller)
    held = [controller.acquire(project='p', own_quota=True) for _ in range(4)]
    assert refusal(admission, controller, own_quota=True).reason == 'project_restricted'
    assert time.monotonic() - started < 1
    for lease in held:
        lease.release()


def test_restricao_sem_projeto_identificado_nao_para_a_plataforma(admission, build):
    controller = build()
    restrict(admission, controller, project=None)
    waiting = refusal(admission, controller, project='q')
    assert waiting.reason == 'cooldown'
    assert waiting.retry_after <= 5


def test_projeto_em_dia_nao_faz_chamada_a_mais_ao_coordenador(admission, build, monkeypatch):
    controller = build()
    calls = []
    original = controller.redis.eval
    monkeypatch.setattr(controller.redis, 'eval', lambda *args: calls.append(1) or original(*args))
    accept(controller)
    assert len(calls) == 2


def test_disputa_nao_ultrapassa_o_limite(admission, build):
    controller = build(wait_seconds=6)
    restrict(admission, controller)
    end_backoff(controller)
    active, peak = [], []
    done = Event()

    def work():
        lease = controller.acquire(project='p')
        active.append(1)
        peak.append(len(active))
        done.wait(.02)
        active.pop()
        lease.release()

    with ThreadPoolExecutor(max_workers=30) as executor:
        for future in [executor.submit(work) for _ in range(30)]:
            future.result()
    assert max(peak) <= 4


def test_falha_do_coordenador_ao_contar_o_aceite_nao_perde_a_resposta(admission, build, monkeypatch):
    import redis
    controller = build()
    restrict(admission, controller)
    end_backoff(controller)
    lease = controller.acquire(project='p')
    original = controller.redis.eval

    def unavailable(script, *args):
        if script == admission._ACCEPTED:
            raise redis.ConnectionError('indisponível')
        return original(script, *args)

    monkeypatch.setattr(controller.redis, 'eval', unavailable)
    lease.response(200)
    lease.release()


def test_eventos_do_ritmo_sao_contados_sem_identificar_o_projeto(admission, build, monkeypatch):
    from prometheus_client import REGISTRY
    lines = []
    monkeypatch.setattr(admission.logger, 'warning', lambda message, *args: lines.append(message.format(*args)))
    monkeypatch.setattr(admission.logger, 'info', lambda message, *args: lines.append(message.format(*args)))

    def count(event):
        return REGISTRY.get_sample_value('gee_restricted_events_total', {'event': event}) or 0

    before = {event: count(event) for event in ('entered', 'reduced', 'raised', 'left')}
    controller = build(max_concurrent=4, interactive_reserve=2)
    lines.clear()
    restrict(admission, controller, project='projeto-secreto')
    end_backoff(controller, 'projeto-secreto')
    restrict(admission, controller, project='projeto-secreto')
    end_backoff(controller, 'projeto-secreto')
    accept(controller, 50, 'projeto-secreto')
    assert {event: count(event) - before[event] for event in before} == {
        'entered': 1, 'reduced': 1, 'raised': 1, 'left': 1}
    assert len(lines) == 4
    assert not [line for line in lines if 'projeto-secreto' in line]


def test_recusas_saem_somadas_em_uma_linha_por_minuto_sem_perder_as_ultimas(admission, monkeypatch):
    lines, timers = [], []
    monkeypatch.setattr(admission.logger, 'warning', lambda message, *args: lines.append(message.format(*args)))

    class Timer:
        def __init__(self, seconds, function):
            assert seconds == 60
            self.function = function

        def start(self):
            timers.append(self.function)

    log = admission.RefusalLog(timer=Timer)
    for _ in range(5):
        log.add('concurrency')
    log.add('project_restricted')
    assert (len(lines), len(timers)) == (0, 1)
    timers.pop()()
    assert len(lines) == 1
    assert 'concurrency=5' in lines[0] and 'project_restricted=1' in lines[0]
    log.add('rate')
    timers.pop()()
    assert len(lines) == 2 and 'concurrency' not in lines[1]


def test_espera_em_fila_no_processo_conta_desde_o_pedido(admission, build):
    from threading import RLock
    from app.caller import submit

    controller = build(wait_seconds=1)
    restrict(admission, controller)
    end_backoff(controller)
    held = [controller.acquire(project='p') for _ in range(4)]
    lock = RLock()

    def create_map():
        with lock:
            controller.acquire(project='p')

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = [submit(executor, create_map) for _ in range(12)]
        reasons = {future.exception().reason for future in pending}
    assert reasons == {'project_restricted'}
    assert time.monotonic() - started < 2
    for lease in held:
        lease.release()


def test_coordenador_indisponivel_na_recusa_mantem_a_espera(admission, build, monkeypatch):
    import redis
    controller = build()
    lease = controller.acquire(project='p')
    original = controller.redis.eval

    def unavailable(script, *args):
        if script == admission._REFUSED:
            raise redis.ConnectionError('indisponível')
        return original(script, *args)

    monkeypatch.setattr(controller.redis, 'eval', unavailable)
    with pytest.raises(admission.GoogleAdmissionError) as error:
        lease.response(429, content=RESTRICTED)
    lease.release()
    assert error.value.reason == 'coordinator_unavailable'
    assert error.value.retry_after == 2


def test_saida_por_tempo_vale_com_pausa_configurada_maior(admission, build):
    controller = build(restricted_cooldown_seconds=7200)
    restrict(admission, controller)
    controller.redis.hset(pace_key(controller), 'expires', 1)
    controller.acquire(project='p').release()
    assert not pace(controller)
    controller.acquire(project='p', background=True).release()
