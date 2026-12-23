import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import PurePosixPath
from types import MappingProxyType


OIDC_ISSUER = "https://auth.lapig.iesa.ufg.br/realms/lapig"
OIDC_AUDIENCE = "imagery-v2-api"
RESERVED_DATABASES = frozenset({"tvi", "admin", "config", "local"})
LEGACY_BUCKETS = frozenset({"tiles-cache", "cache"})
SERVICE_IDENTIFIER = re.compile(r"[A-Za-z0-9._:@~-]{1,255}")
MONGO_DATABASE_NAME = re.compile(r"[a-zA-Z0-9_-]{1,63}")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class V2Config:
    oidc_issuer: str
    oidc_audience: str
    mongo_database: str
    legacy_mongo_database: str
    mongo_uri_file: str
    s3_bucket: str
    legacy_s3_bucket: str
    s3_access_key_file: str
    s3_secret_key_file: str
    oidc_service_accounts: str = "{}"
    service_accounts: Mapping[str, str] = field(init=False, repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "V2Config":
        source = os.environ if environ is None else environ
        return cls(**{
            field.name: source.get(f"TILES_V2_{field.name.upper()}", "" if field.name != "oidc_service_accounts" else "{}")
            for field in fields(cls) if field.init
        })

    def __post_init__(self) -> None:
        if self.oidc_issuer != OIDC_ISSUER:
            raise ConfigError("TILES_V2_OIDC_ISSUER deve indicar o emissor institucional")
        if self.oidc_audience != OIDC_AUDIENCE:
            raise ConfigError("TILES_V2_OIDC_AUDIENCE deve ser imagery-v2-api")
        if not MONGO_DATABASE_NAME.fullmatch(self.legacy_mongo_database):
            raise ConfigError("TILES_V2_LEGACY_MONGO_DATABASE deve indicar o banco em uso no serviço legado")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.legacy_s3_bucket):
            raise ConfigError("TILES_V2_LEGACY_S3_BUCKET deve indicar o bucket em uso no serviço legado")
        if (
            not MONGO_DATABASE_NAME.fullmatch(self.mongo_database)
            or self.mongo_database.lower() in RESERVED_DATABASES
            or self.mongo_database.lower() == self.legacy_mongo_database.lower()
        ):
            raise ConfigError("TILES_V2_MONGO_DATABASE deve identificar um banco exclusivo da API V2")
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", self.s3_bucket)
            or self.s3_bucket in LEGACY_BUCKETS
            or self.s3_bucket == self.legacy_s3_bucket
        ):
            raise ConfigError("TILES_V2_S3_BUCKET deve identificar um bucket exclusivo da API V2")
        for field in ("mongo_uri_file", "s3_access_key_file", "s3_secret_key_file"):
            value = getattr(self, field)
            path = PurePosixPath(value)
            if (
                not path.is_absolute()
                or not path.name
                or ".." in path.parts
                or "\0" in value
                or value != str(path)
            ):
                raise ConfigError(f"TILES_V2_{field.upper()} deve indicar o caminho absoluto de um arquivo")

        object.__setattr__(self, "service_accounts", _service_accounts(self.oidc_service_accounts))


def _service_accounts(raw: str) -> Mapping[str, str]:
    def unique_pairs(pairs: list[tuple[str, str]]) -> dict[str, str]:
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        return values

    try:
        if len(raw) > 16384:
            raise ValueError
        value = json.loads(raw, object_pairs_hook=unique_pairs)
        if (
            not isinstance(value, dict) or len(value) > 32
            or any(
                not SERVICE_IDENTIFIER.fullmatch(client_id)
                or not isinstance(subject, str)
                or not SERVICE_IDENTIFIER.fullmatch(subject)
                for client_id, subject in value.items()
            )
        ):
            raise ValueError
        return MappingProxyType(value)
    except (TypeError, ValueError, RecursionError):
        raise ConfigError("TILES_V2_OIDC_SERVICE_ACCOUNTS deve associar clientes a subjects de serviço") from None
