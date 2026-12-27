from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / '.github/workflows/prod.yml'


def test_imagem_so_e_publicada_depois_dos_testes():
    jobs = yaml.safe_load(WORKFLOW.read_text())['jobs']
    commands = '\n'.join(step.get('run', '') for step in jobs['tests']['steps'])
    for requirements in ('requirements.txt', 'requirements-dev.txt', 'requirements-v2.txt'):
        assert f'-r {requirements}' in commands
    assert 'python -m pytest -q tests' in commands
    assert set(jobs['tests']['services']) == {'redis', 'mongo'}
    assert jobs['build']['needs'] == 'tests' and jobs['deploy']['needs'] == 'build'


def test_v2_usa_as_mesmas_versoes_do_servico_principal():
    root = WORKFLOW.parents[2]

    def versions(path):
        lines = (line.split('#')[0].strip() for line in (root / path).read_text().splitlines())
        return dict(line.split('==') for line in lines if '==' in line)

    main = versions('requirements.txt')
    locked = versions('docker/v2/constraints.txt')
    direct = {name.split('[')[0].lower(): version for name, version in versions('requirements-v2.txt').items()}
    assert {name: main.get(name) for name in locked} == locked
    assert {name: locked.get(name) for name in direct} == direct


@pytest.mark.parametrize('workflow, job', [('prod.yml', 'build'), ('tiles-edge.yml', 'image')])
def test_imagem_publica_e_conferida_antes_do_envio(workflow, job):
    steps = yaml.safe_load((ROOT / '.github/workflows' / workflow).read_text())['jobs'][job]['steps']
    build = next(i for i, step in enumerate(steps) if 'build-push-action' in step.get('uses', ''))
    check = next(i for i, step in enumerate(steps) if 'scripts/conferir-imagem.sh' in step.get('run', ''))
    sends = [i for i, step in enumerate(steps)
             if 'docker push' in step.get('run', '') or 'imagetools create' in step.get('run', '')]
    assert steps[build]['with'].get('load') is True and 'push' not in steps[build]['with']
    assert build < check < min(sends)


def test_imagem_nao_leva_arquivos_de_implantacao():
    ignored = (ROOT / '.dockerignore').read_text().splitlines()
    assert {'docker/', 'docker-compose*.yml', 'DEPLOY-PROD.md', 'scripts/*conferir-imagem.sh'} <= set(ignored)
