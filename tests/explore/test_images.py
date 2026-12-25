import subprocess
import sys
from pathlib import Path


def test_expressoes_com_o_sdk_real():
    path = Path(__file__).with_name("sdk_cases.py")
    # O restante da suíte troca o `ee` por um substituto; a expressão só se prova com o SDK.
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--confcutdir=" + str(path.parent),
         str(path)],
        check=True,
        timeout=120,
    )
