import os
import re
import sys

from dynaconf import Dynaconf
from loguru import logger

from app.core.stac_runtime import configure as configure_stac
from app.core.otel import setup_otel_logging, create_loguru_otel_sink

_LINE_BREAKS = re.compile(r"[\r\n\v\f\x1b\x85\u2028\u2029]")


def _prepare_record(record):
    """Enriquece todos os records Loguru com `extra["request_id"]` e mantém cada um em uma linha.

    Quebras de linha vindas da requisição criariam linhas de log falsas.

    Valor default `-` quando fora de contexto de request (ex: lifespan,
    warm-up). Dentro de request, vem do `RequestIdMiddleware`.
    """
    try:
        from app.middleware.request_id import request_id_var
        record["extra"]["request_id"] = request_id_var.get()
    except Exception:
        record["extra"]["request_id"] = "-"
    record["message"] = _LINE_BREAKS.sub(lambda found: repr(found[0])[1:-1], record["message"])


logger.configure(patcher=_prepare_record)


def start_logger():
    type_logger = "development"
    if os.environ.get("TILES_ENV") == "production":
        type_logger = "production"

    # Inicializa OTEL logging (exporta via OTLP se configurado)
    setup_otel_logging()

    # Adiciona sink do Loguru -> OTLP (se OTEL estiver ativo)
    otel_sink = create_loguru_otel_sink()
    if otel_sink is not None:
        logger.add(otel_sink, level="INFO", diagnose=False)
        logger.info("OTEL logging ativado - exportando logs via OTLP")

    logger.info(f"The system is operating in mode {type_logger}")


confi_format = (
    "[ {time} | process: {process.id} | rid: {extra[request_id]} | "
    "{level: <8}] {module}.{function}:{line} {message}"
)
rotation = "500 MB"


if os.environ.get("TILES_ENV") == "production":
    logger.remove()
    logger.add(sys.stderr, level="INFO", format=confi_format, diagnose=False)


def add_file_sink(name, level):
    """O arquivo complementa a saída padrão: sem pasta gravável, o serviço continua sem ele.

    Com `diagnose`, o Loguru grava o valor das variáveis de cada chamada, inclusive credenciais.
    """
    for directory in ("/logs/tiles", "./logs/tiles"):
        try:
            logger.add(f"{directory}/{name}", rotation=rotation, level=level, diagnose=False)
            return
        except OSError:
            continue
    logger.warning("Sem permissão para gravar {} em /logs/tiles nem em ./logs/tiles", name)


add_file_sink("tiles.log", "INFO")
add_file_sink("tiles_WARNING.log", "WARNING")

settings = Dynaconf(
    envvar_prefix=False,  # Sem prefixo - usa variáveis de ambiente diretamente
    settings_files=[
        "settings.toml",
        ".secrets.toml",
        "../settings.toml",
        "/data/settings.toml",
    ],
    environments=True,
    load_dotenv=True,
)

configure_stac(settings)

# Configuração unificada do Redis
# Use REDIS_URL do ambiente ou padrão para container valkey
REDIS_URL = settings.get("REDIS_URL", "redis://valkey:6379")
