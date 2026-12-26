"""Confere, dentro da imagem de produção, o que o usuário do serviço pode ler e gravar."""
import os
import shutil
from pathlib import Path

os.chdir('/app')

assert os.getuid() == 10001, f'O serviço deve rodar com o usuário 10001, e não com o {os.getuid()}'
assert not any(int(line.split()[1], 16) for line in Path('/proc/self/status').read_text().splitlines()
               if line.startswith('CapEff')), 'O processo não deve ter privilégios de administrador'

for path in ('cache', 'data', '/logs/tiles', '/tmp'):
    assert os.access(path, os.W_OK), f'{path} precisa aceitar gravação'
for path in ('.', 'app', 'main.py', '/opt/venv', '/opt/mapgrid'):
    assert os.access(path, os.R_OK) and not os.access(path, os.W_OK), f'{path} deve ser somente leitura'
for tool in ('g++', 'gcc', 'git'):
    assert shutil.which(tool) is None, f'{tool} não faz parte da execução'
assert Path('/opt/mapgrid/index.html').is_file()

import rasterio  # noqa: E402,F401

from app.core.database import Base, engine  # noqa: E402
import app.db_models  # noqa: E402,F401

Base.metadata.create_all(bind=engine)
assert Path('app/core/__pycache__').is_dir(), 'O código deve chegar compilado à imagem'
print('Usuário comum, código somente leitura e pastas de trabalho graváveis.')
