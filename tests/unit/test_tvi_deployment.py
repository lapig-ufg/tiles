import re
from dataclasses import asdict
from pathlib import Path

import yaml

from app.explore.runner import WORKERS
from app.v2.gateway import GatewayConfig

ROOT = Path(__file__).resolve().parents[2]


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


def test_nenhum_servico_busca_credencial_de_campanha_na_tvi_api():
    files = sorted((ROOT / 'config/swarm').glob('*.yml')) + [ROOT / 'settings.toml', ROOT / '.env.example']
    assert len(files) > 2
    for file in files:
        text = file.read_text()
        assert 'TVI_API_URL' not in text and 'TILES_KEYCLOAK_CLIENT' not in text, file.name
