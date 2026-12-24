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
