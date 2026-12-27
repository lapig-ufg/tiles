"""
Autenticação do Google Earth Engine com suporte a pool de service accounts.

Delega ao ServiceAccountPool (gee_pool.py) para coordenação de múltiplas SAs
entre workers Gunicorn/Celery via Redis. Mantém retrocompatibilidade com
chamadas existentes (sem argumentos).
"""
from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.core.config import settings, logger


_manager = None
_manager_lock = threading.RLock()

# Processo que iniciou sem conexão, a tentativa em andamento e a última recusa (válida até, motivo).
_deferred: str | None = None
_connection = None
_connection_lock = threading.Lock()
_connector = ThreadPoolExecutor(max_workers=1, thread_name_prefix='gee-connect')
_refused = (0, '')


def _default_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def initialize_earth_engine(worker_id: str | None = None, *, interactive: bool = False) -> None:
    """Inicializa o Google Earth Engine com uma SA do pool.

    Se GEE_SA_DIRECTORY estiver configurado e contiver mais de uma SA,
    utiliza o pool com coordenação Redis. Caso contrário, usa o modo
    legado com arquivo único (GEE_SERVICE_ACCOUNT_FILE).

    Args:
        worker_id: Identificador único do worker. Se None, gera automaticamente.
        interactive: Conecta com a prioridade e a espera de quem aguarda uma resposta.
    """
    global _manager

    with _manager_lock:
        if _manager is not None:
            return

        if settings.get("SKIP_GEE_INIT", False):
            logger.warning("Inicialização do GEE ignorada (SKIP_GEE_INIT=true)")
            return

        if not worker_id:
            worker_id = _default_worker_id()

        manager = None
        try:
            from app.core.gee_admission import gee_startup
            from app.core.gee_pool import ServiceAccountPool, WorkerGEEManager

            with gee_startup(interactive=interactive):
                pool = ServiceAccountPool.get_instance()
                manager = WorkerGEEManager(pool)
                manager.initialize(worker_id)
            _manager = manager
        except Exception as exc:
            if manager is not None:
                try:
                    manager.shutdown()
                except Exception as cleanup_error:
                    logger.warning(f"Falha ao liberar inicialização do GEE: {cleanup_error}")
            logger.error(f"Falha ao inicializar GEE via pool: {exc}")
            if settings.get("TILES_ENV") != "development":
                raise
            logger.warning("Executando em modo desenvolvimento sem GEE")


def get_gee_manager():
    """Retorna o WorkerGEEManager do worker atual (ou None)."""
    return _manager


def shutdown_earth_engine() -> None:
    """Libera a SA do worker atual e para o heartbeat."""
    global _manager
    with _manager_lock:
        if _manager is not None:
            try:
                _manager.shutdown()
            except Exception as exc:
                logger.warning(f"Erro ao encerrar GEE manager: {exc}")
            _manager = None


def start_earth_engine(worker_id: str | None = None) -> None:
    """Conecta na partida do processo web.

    Uma recusa passageira do orçamento, como a do projeto em modo restrito, adia a conexão para o
    primeiro pedido que precisar dela: o processo segue servindo o que está em cache.
    """
    from app.core.gee_admission import GoogleAdmissionError

    global _deferred
    if _deferred is not None:
        return
    try:
        initialize_earth_engine(worker_id)
    except GoogleAdmissionError as exc:
        if exc.reason == 'policy_mismatch':
            raise
        _deferred = worker_id or _default_worker_id()
        logger.warning('Conexão ao Earth Engine adiada na partida: {}', exc.reason)


def _connect_deferred() -> None:
    from app.core.gee_admission import GoogleAdmissionError

    global _deferred, _refused
    try:
        initialize_earth_engine(_deferred, interactive=True)
    except Exception as exc:
        refusal = exc if isinstance(exc, GoogleAdmissionError) else GoogleAdmissionError(5, 'startup_failed')
        _refused = (time.monotonic() + min(refusal.retry_after, 5), refusal.reason)
        raise refusal from (None if refusal is exc else exc)
    _deferred = None


async def ensure_gee_initialized() -> None:
    """Conclui a conexão adiada na partida; sem adiamento, não faz nada."""
    from app.core.gee_admission import GoogleAdmissionError

    global _connection
    if _deferred is None:
        return
    until, reason = _refused
    remaining = until - time.monotonic()
    if remaining > 0:
        raise GoogleAdmissionError(remaining, reason)
    with _connection_lock:
        if _connection is None or _connection.done():
            _connection = _connector.submit(_connect_deferred)
        connection = _connection
    # O cancelamento de um pedido não pode interromper a conexão que os demais aguardam.
    await asyncio.shield(asyncio.wrap_future(connection))
