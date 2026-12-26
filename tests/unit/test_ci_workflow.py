from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/prod.yml'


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
