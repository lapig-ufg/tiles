"""Configuração mínima de testes.

Stubs de módulos externos (earthengine-api, valkey, pymongo, etc.) são injetados
antes de qualquer import do pacote `app` para permitir rodar testes unitários
sem dependências de produção.
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("TILES_ENV", "test")
os.environ.setdefault("SKIP_GEE_INIT", "true")


# Módulos que guardam estado global (prometheus registry, contextvars) e
# **não podem ser re-importados** durante um mesmo processo de teste.
# Fixtures de integração usam `reset_app_imports()` para limpar sys.modules
# preservando estes.
PROTECTED_MODULES: tuple[str, ...] = (
    "app.cache.metrics",
    "app.core.metrics",        # Counter/Histogram não permitem duplicate registration
    "app.middleware.request_id",  # ContextVar identity precisa ser estável entre fixtures
)


def reset_app_imports() -> None:
    """Remove módulos `app.*` de sys.modules para forçar re-import com stubs
    frescos. Preserva módulos globalmente estatefuis (ver PROTECTED_MODULES)."""
    loaded = snapshot_app_imports()
    for m, module in loaded.items():
        if any(m == p or m.startswith(p + ".") for p in PROTECTED_MODULES):
            continue
        del sys.modules[m]
        # `from app.x import y` lê o atributo do pacote antes de consultar sys.modules.
        parent, _, child = m.rpartition(".")
        if parent in loaded and vars(loaded[parent]).get(child) is module:
            delattr(loaded[parent], child)


def snapshot_app_imports() -> dict:
    """Entradas `app.*` de sys.modules antes de uma fixture instalar stubs."""
    return {m: mod for m, mod in sys.modules.items() if m == "app" or m.startswith("app.")}


def restore_app_imports(snapshot: dict) -> None:
    """Remove os stubs `app.*` deixados por uma fixture e devolve os módulos
    salvos por `snapshot_app_imports()`. Sem isso, `patch("app.x.y")` em testes
    posteriores encontra o stub em vez do módulo real."""
    reset_app_imports()
    sys.modules.update(snapshot)
    for name, module in snapshot.items():
        parent, _, child = name.rpartition(".")
        if parent in snapshot:
            setattr(snapshot[parent], child, module)


@pytest.fixture(autouse=True)
def _isolamento_de_modulos_app():
    """Cada teste começa e termina com as mesmas entradas `app.*` em sys.modules.

    Fixtures que chamam `reset_app_imports()` e instalam stubs não os removem;
    sem este isolamento, um `patch("app.x.y")` ou uma importação tardia em
    teste posterior encontra o stub (ou uma classe reimportada) em vez do
    módulo original."""
    snapshot = snapshot_app_imports()
    database = snapshot.get("app.core.database")
    metadata = getattr(getattr(database, "Base", None), "metadata", None)
    tables = set(metadata.tables) if metadata is not None else set()
    celery = getattr(snapshot.get("app.tasks.celery_app"), "celery_app", None)
    tasks = set(celery._tasks) if celery is not None else set()
    yield
    # O Celery reaproveita a tarefa já registrada com o mesmo nome, que apontaria para o módulo descartado.
    if celery is not None:
        for name in set(celery._tasks) - tasks:
            del celery._tasks[name]
    # A restauração dos módulos também descarta tabelas registradas no Base preexistente pelo teste.
    if metadata is not None:
        for key in set(metadata.tables) - tables:
            metadata.remove(metadata.tables[key])
    restore_app_imports(snapshot)


def _stub(name: str, attrs: dict | None = None) -> types.ModuleType:
    mod = types.ModuleType(name)
    for key, val in (attrs or {}).items():
        setattr(mod, key, val)
    sys.modules[name] = mod
    return mod


if "ee" not in sys.modules:
    ee = _stub("ee")

    class EEException(Exception):
        pass

    class _Chainable:
        """Objeto chainable de mentira — qualquer método/atributo retorna ele mesmo.
        Suficiente para os testes que só precisam que o EE-side não exploda até
        `ee.data.getMapId`, que é o ponto onde mockamos o comportamento real."""

        def __call__(self, *_a, **_k): return self
        def __getattr__(self, _name): return self

    _CHAIN = _Chainable()

    ee.EEException = EEException
    ee.Geometry = type("Geometry", (), {"BBox": staticmethod(lambda *_a, **_k: _CHAIN)})
    ee.Image = type("Image", (), {
        "constant": staticmethod(lambda *_a, **_k: _CHAIN),
        "__init__": lambda self, *_a, **_k: None,
        "__getattr__": lambda self, _name: _CHAIN,
    })
    ee.ImageCollection = lambda *_a, **_k: _CHAIN
    ee.Filter = type("Filter", (), {"lt": staticmethod(lambda *_a, **_k: _CHAIN),
                                     "eq": staticmethod(lambda *_a, **_k: _CHAIN),
                                     "inList": staticmethod(lambda *_a, **_k: _CHAIN),
                                     "notNull": staticmethod(lambda *_a, **_k: _CHAIN)})
    ee.Reducer = type("Reducer", (), {"min": staticmethod(lambda: _CHAIN)})
    ee.List = lambda *_a, **_k: _CHAIN
    ee.Algorithms = type("Algorithms", (), {"If": staticmethod(lambda *_a, **_k: _CHAIN)})

    data = _stub("ee.data")
    data.getMapId = lambda *_a, **_k: {"tile_fetcher": type("T", (), {"url_format": ""})()}
    ee.data = data
    ee.deprecation = _stub("ee.deprecation")

    serializer = _stub("ee.serializer")
    serializer.encode = lambda *_a, **_k: {}
    ee.serializer = serializer


@pytest.fixture
def visual_catalog(monkeypatch):
    """Configuração visual fixa, no lugar da leitura do MongoDB."""
    from app.modules.stac import service
    from tests.visual_catalog import read

    # O módulo pode ter sido reimportado por outra fixture: troca no que o serviço usa de fato.
    monkeypatch.setitem(service.resolve_landsat_config_sync.__globals__, "_read_catalog", read)
    monkeypatch.setitem(service.resolve_s2_config_sync.__globals__, "_read_catalog", read)
