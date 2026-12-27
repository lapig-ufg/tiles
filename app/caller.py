"""Quem pediu a imagem e a parte da capacidade que cabe a cada pessoa."""
from __future__ import annotations

import hashlib
import threading
import time
from collections import Counter
from concurrent.futures import Executor, Future
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass

_caller: ContextVar[str | None] = ContextVar('caller', default=None)
# Momento em que o trabalho foi entregue a outra thread, anterior à espera por uma livre.
asked_at: ContextVar[float | None] = ContextVar('asked_at', default=None)


def current_caller() -> str | None:
    """Resumo do usuário autenticado; ausente na V1, no segundo plano e na conta de serviço."""
    return _caller.get()


@contextmanager
def calling(subject: str | None):
    digest = hashlib.sha256(subject.encode()).hexdigest() if subject else None
    token = _caller.set(digest)
    try:
        yield
    finally:
        _caller.reset(token)


def submit(executor: Executor, function, *args) -> Future:
    """Executa em outra thread preservando o contexto, que ``Executor.submit`` descarta."""
    context = copy_context()
    context.run(asked_at.set, time.monotonic())
    return executor.submit(context.run, function, *args)


@dataclass(frozen=True)
class CallerShare:
    """Quem já ocupa ``share`` vagas não toma as últimas ``reserve``, que ficam para os demais."""
    share: int = 5
    reserve: int = 5

    def __post_init__(self):
        for name, minimum in (('share', 1), ('reserve', 0)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f'{name} deve ser inteiro a partir de {minimum}')

    def exceeded(self, mine: int, used: int, total: int) -> bool:
        return self.reserve > 0 and mine >= self.share and used >= total - self.reserve


class FairSlots:
    """Vagas de um processo, com a mesma regra de parte garantida."""

    def __init__(self, total: int, policy: CallerShare = CallerShare()):
        self.total = total
        self.policy = policy
        self._used = 0
        self._mine: Counter[str] = Counter()
        self._lock = threading.Lock()

    def acquire(self, caller: str | None = None) -> bool:
        with self._lock:
            if self._used >= self.total:
                return False
            if caller and self.policy.exceeded(self._mine[caller], self._used, self.total):
                return False
            self._used += 1
            if caller:
                self._mine[caller] += 1
            return True

    def release(self, caller: str | None = None) -> None:
        with self._lock:
            if self._used == 0:
                raise ValueError('Vaga liberada mais de uma vez')
            self._used -= 1
            if caller:
                self._mine[caller] -= 1
                if self._mine[caller] <= 0:
                    del self._mine[caller]
