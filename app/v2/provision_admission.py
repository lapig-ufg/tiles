import argparse
import sys
from pathlib import Path
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser(description="Registrar a política de admissão efetiva da origem")
    parser.add_argument("origem", choices=("gee", "bdc"))
    parser.add_argument("--uri-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        with args.uri_file.open("rb") as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError
        uri = raw.decode("utf-8").strip()
        if args.origem == "gee":
            from redis import Redis
            from app.core.gee_admission import configured_limits, provision_policy

            if urlsplit(uri).scheme not in ("redis", "rediss"):
                raise ValueError
            with Redis.from_url(
                uri, decode_responses=True, socket_connect_timeout=2, socket_timeout=3
            ) as client:
                signature = provision_policy(client, configured_limits())
        else:
            from pymongo import MongoClient
            from app.modules.bdc.selection_jobs import OriginAdmission

            if not uri.startswith("mongodb://"):
                raise ValueError
            with MongoClient(uri, serverSelectionTimeoutMS=2000, socketTimeoutMS=3000) as client:
                signature = OriginAdmission(client.get_default_database().bdc_origin_leases).provision_policy()
        print(signature)
    except Exception:
        print("Política de admissão indisponível ou divergente.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
