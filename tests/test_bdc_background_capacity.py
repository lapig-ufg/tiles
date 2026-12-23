import urllib.request
from contextlib import ExitStack, contextmanager

import mongomock
import pytest

from app.caller import calling, current_caller
from app.modules.bdc import selection_jobs
from app.modules.bdc.service import BdcService
from app.modules.bdc.transport import RangeBridge


@pytest.mark.parametrize('slots', [2, 4, 6, 8])
def test_background_preserves_one_global_slot_for_interactive_requests(monkeypatch, slots):
    monkeypatch.setattr(selection_jobs, 'ORIGIN_SLOTS', slots)
    database = mongomock.MongoClient().tiles
    with ExitStack() as stack:
        for _ in range(slots - max(1, slots // 4)):
            stack.enter_context(selection_jobs.SelectionJobStore(database).origin_admission(background=True))
        with pytest.raises(selection_jobs.OriginBusy):
            with selection_jobs.SelectionJobStore(database).origin_admission(background=True):
                pass
        for _ in range(max(1, slots // 4)):
            stack.enter_context(selection_jobs.SelectionJobStore(database).origin_admission())
        with pytest.raises(selection_jobs.OriginBusy):
            with selection_jobs.SelectionJobStore(database).origin_admission():
                pass
    with selection_jobs.SelectionJobStore(database).origin_admission(background=True):
        pass


@pytest.mark.parametrize('background', [False, True])
def test_service_propagates_workload_category_to_origin_admission(tmp_path, monkeypatch, background):
    calls = []

    class Store:
        @contextmanager
        def origin_admission(self, background=False):
            calls.append(background)
            yield lambda: None

    @contextmanager
    def factory():
        yield Store()

    monkeypatch.setattr(selection_jobs, 'selection_store', factory)
    service = BdcService(tmp_path, background=background)
    with service.remote() as remote:
        with remote.origin_admission():
            pass
    assert calls == [background]


@pytest.fixture
def origin(monkeypatch):
    database = mongomock.MongoClient().tiles

    def configure(slots):
        monkeypatch.setattr(selection_jobs, 'ORIGIN_SLOTS', slots)
        return database.bdc_origin_leases

    def enter(stack, person, **options):
        with calling(person):
            stack.enter_context(selection_jobs.SelectionJobStore(database).origin_admission(**options))

    configure.enter = enter
    return configure


def test_leitura_do_gdal_pela_ponte_conta_para_quem_pediu_a_imagem():
    seen = []

    class Remote:
        def request(self, url, method, byte_range):
            seen.append(current_caller())
            return {'status': 206, 'headers': {'Content-Length': '1'}}, b'x'

    with calling('ana'), RangeBridge(Remote()) as bridge:
        expected = current_caller()
        address = bridge.url('https://data.inpe.br/bdc/a.tif')
        request = urllib.request.Request(address, headers={'Range': 'bytes=0-0'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as response:
            assert response.read() == b'x'
    assert seen == [expected] and expected is not None


@pytest.mark.parametrize('slots', [2, 4, 8])
def test_ultima_vaga_fica_para_quem_nao_tem_nenhuma(origin, slots):
    origin(slots)
    with ExitStack() as stack:
        for _ in range(slots - 1):
            origin.enter(stack, 'ana')
        for _ in range(2):
            with pytest.raises(selection_jobs.OriginSaturated):
                origin.enter(stack, 'ana')
        origin.enter(stack, 'bia')
    with ExitStack() as stack:
        origin.enter(stack, 'ana')


def test_vaga_unica_continua_utilizavel(origin):
    origin(1)
    with ExitStack() as stack:
        origin.enter(stack, 'ana')


def test_segundo_plano_nao_conta_para_a_pessoa(origin):
    origin(4)
    with ExitStack() as stack:
        for _ in range(3):
            origin.enter(stack, 'ana', background=True)
        origin.enter(stack, 'ana')


def test_vaga_guarda_so_o_resumo_da_pessoa_enquanto_ocupada(origin):
    leases = origin(2)
    with ExitStack() as stack:
        origin.enter(stack, 'ana')
        caller = leases.find_one({'_id': 'origin:0'})['caller']
        assert len(caller) == 64 and 'ana' not in caller
    assert 'caller' not in leases.find_one({'_id': 'origin:0'})
