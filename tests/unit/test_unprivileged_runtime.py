"""O serviço roda com um usuário comum: pastas e arquivos do servidor podem não ser dele."""
import json
from unittest.mock import Mock

import pytest


def test_registro_em_arquivo_sem_permissao_nao_interrompe_a_partida(monkeypatch):
    from app.core import config

    added = Mock(side_effect=PermissionError(13, 'Permission denied'))
    warning = Mock()
    monkeypatch.setattr(config.logger, 'add', added)
    monkeypatch.setattr(config.logger, 'warning', warning)

    config.add_file_sink('tiles.log', 'INFO')

    assert [call.args[0] for call in added.call_args_list] == ['/logs/tiles/tiles.log', './logs/tiles/tiles.log']
    warning.assert_called_once()


def test_registro_em_arquivo_usa_a_primeira_pasta_gravavel(monkeypatch):
    from app.core import config

    added = Mock(side_effect=[PermissionError(13, 'Permission denied'), 7])
    monkeypatch.setattr(config.logger, 'add', added)

    config.add_file_sink('tiles.log', 'INFO')

    assert added.call_count == 2


@pytest.fixture
def discover(tmp_path):
    from app.core.gee_pool import ServiceAccountPool

    pool = object.__new__(ServiceAccountPool)
    pool._sa_directory = str(tmp_path)
    pool._accounts = {}
    return pool


def test_conta_ilegivel_aparece_no_erro_de_partida(discover, tmp_path):
    path = tmp_path / 'conta.json'
    path.write_text(json.dumps({'type': 'service_account', 'client_email': 'a@b'}))
    path.chmod(0)
    with pytest.raises(RuntimeError, match='1 arquivo.*sem permissão de leitura'):
        discover._discover_accounts()


def test_pasta_de_contas_ilegivel_nao_parece_pasta_vazia(discover, tmp_path):
    (tmp_path / 'conta.json').write_text('{}')
    tmp_path.chmod(0)
    try:
        with pytest.raises(RuntimeError, match='sem permissão de leitura'):
            discover._discover_accounts()
    finally:
        tmp_path.chmod(0o700)


def test_agenda_do_celery_fica_na_pasta_gravavel():
    from app.tasks.celery_app import celery_app

    assert celery_app.conf.beat_schedule_filename == 'data/celerybeat-schedule'
