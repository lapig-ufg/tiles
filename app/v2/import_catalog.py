import argparse
import json
import sys
from pathlib import Path

from app.v2.config import V2Config
from app.v2.gee_catalog import publish
from app.v2.manifest_routes import unique_fields
from app.v2.manifest_store import Store


def main():
    parser = argparse.ArgumentParser(description="Publicar uma revisão privada do catálogo científico GEE")
    parser.add_argument("arquivo", type=Path)
    args = parser.parse_args()
    store = Store(V2Config.from_env())
    try:
        with args.arquivo.open("rb") as source:
            raw = source.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        digest = publish(store.connect(), data)
        print(json.dumps({"revision": data["revision"], "digest": digest}))
    except Exception:
        print("Falha ao validar ou publicar a revisão do catálogo GEE.", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
