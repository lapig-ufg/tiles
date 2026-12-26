"""O FastAPI recusa, por padrão, o JSON sem Content-Type que os clientes atuais podem enviar."""
import ast
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[2]


class Body(BaseModel):
    value: int


@pytest.mark.parametrize('source', ['main.py', 'app/v2/main.py'])
def test_aplicacao_le_json_sem_content_type(source):
    call = next(node for node in ast.walk(ast.parse((ROOT / source).read_text()))
                if isinstance(node, ast.Call) and getattr(node.func, 'id', None) == 'FastAPI')
    options = {item.arg: item.value.value for item in call.keywords if isinstance(item.value, ast.Constant)}
    app = FastAPI(**{'strict_content_type': options.get('strict_content_type', True)})

    @app.post('/')
    async def read(body: Body):
        return body

    response = TestClient(app).post('/', content=b'{"value": 1}')

    assert response.status_code == 200, response.text
    assert response.json() == {'value': 1}
