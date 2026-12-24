import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# A imagem leva módulos compartilhados com a aplicação principal que a V2 não usa. Precisam importar os
# próprios módulos da V2 e tudo o que eles importam, inclusive dentro de funções.
IMPORT_WHAT_V2_USES = """
import ast
import importlib
from pathlib import Path

names = set()
for path in Path('app/v2').glob('*.py'):
    names.add('.'.join(path.with_suffix('').parts).removesuffix('.__init__'))
    for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names if alias.name.startswith('app.'))
        elif isinstance(node, ast.ImportFrom) and (node.module or '').startswith('app.'):
            names.add(node.module)
            names.update(f'{node.module}.{alias.name}' for alias in node.names
                         if Path(*node.module.split('.'), alias.name + '.py').exists()
                         or Path(*node.module.split('.'), alias.name).is_dir())
for name in sorted(names):
    importlib.import_module(name)
"""


def test_modulos_da_imagem_importam_apenas_com_os_arquivos_copiados(tmp_path):
    for line in (ROOT / "docker/v2/Dockerfile").read_text().splitlines():
        if not line.startswith("COPY ") or "--from=" in line:
            continue
        for pattern in line.split()[1:-1]:
            if not pattern.startswith("app/"):
                continue
            for source in ROOT.glob(pattern):
                target = tmp_path / source.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(source, target)
    result = subprocess.run([sys.executable, "-c", IMPORT_WHAT_V2_USES], cwd=tmp_path, capture_output=True, text=True,
                            timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]
