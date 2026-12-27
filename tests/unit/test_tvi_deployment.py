import re
from dataclasses import asdict
from pathlib import Path

import yaml

from app.explore.runner import WORKERS
from app.v2.gateway import GatewayConfig

ROOT = Path(__file__).resolve().parents[2]
# Workers que consomem as filas do pré-aquecimento com a credencial da campanha.
WARMING = ('celery_worker_default_high', 'celery_worker_default_low', 'celery_worker_high_priority')
SECRET = 'tiles_keycloak_client_secret'


def stack(name='prod.compose.yml'):
    return yaml.safe_load((ROOT / 'config/swarm' / name).read_text())


def resolved(environment, variables):
    """Aplica a interpolação ``${NOME:-padrão}`` do Compose."""
    return {key: re.sub(r'\$\{(\w+):-([^}]*)\}', lambda found: variables.get(found[1]) or found[2], str(value))
            for key, value in environment.items()}


def test_entrada_recebe_as_variaveis_da_v2_com_os_padroes_do_codigo():
    environment = stack()['services']['tile']['environment']
    assert asdict(GatewayConfig.from_env(resolved(environment, {}))) == asdict(GatewayConfig.from_env({}))
    chosen = {'TILES_V1_PUBLIC': 'false', 'TILES_V2_CLIENTS': 'tvi-app,tvi-sa',
              'TILES_V2_SERVICE_CLIENTS': 'tvi-sa', 'TILES_V2_AUDIENCES': 'imagery-v2-api'}
    assert asdict(GatewayConfig.from_env(resolved(environment, chosen))) == asdict(GatewayConfig.from_env(chosen))
    assert set(chosen) <= set(environment)


def test_conta_de_servico_do_tvi_e_aceita_sem_configuracao_extra():
    config = GatewayConfig.from_env({})
    assert 'tvi-sa' in config.clients and 'tvi-sa' in config.services


def test_entrada_recebe_a_quantidade_de_threads_da_exploracao():
    environment = stack()['services']['tile']['environment']
    assert int(resolved(environment, {})['EXPLORE_WORKERS']) == WORKERS
    assert resolved(environment, {'EXPLORE_WORKERS': '8'})['EXPLORE_WORKERS'] == '8'


def test_pre_aquecimento_recebe_o_endereco_e_o_client_da_tvi_api():
    services = stack()['services']
    for name in WARMING:
        environment = resolved(services[name]['environment'], {})
        assert environment['TVI_API_URL'] == '' and environment['TILES_KEYCLOAK_CLIENT_ID'] == 'tiles-sa'
        assert 'TILES_KEYCLOAK_CLIENT_SECRET' not in environment


def test_segredo_do_client_entra_por_arquivo_sem_ser_exigido_de_quem_nao_o_usa():
    assert SECRET not in stack()['secrets']
    overlay = stack('prod.tvi.compose.yml')
    assert set(overlay['services']) == set(WARMING)
    for service in overlay['services'].values():
        assert service['environment'] == {'TILES_KEYCLOAK_CLIENT_SECRET_FILE': f'/run/secrets/{SECRET}'}
        assert service['secrets'] == [{'source': SECRET, 'target': SECRET}]
    declared = overlay['secrets'][SECRET]
    assert declared['external'] is True and declared['name'].startswith('${TILES_KEYCLOAK_SECRET_NAME:?')
