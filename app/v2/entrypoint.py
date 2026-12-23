import os
import sys
from pathlib import Path
from time import time
from urllib.request import urlopen

HEARTBEAT = Path("/tmp/tiles-v2-worker-heartbeat")


def main():
    role = sys.argv[1:] or ["api"]
    if role == ["api"]:
        os.execvp(
            "uvicorn",
            [
                "uvicorn",
                "app.v2.main:create_app",
                "--factory",
                "--host",
                "0.0.0.0",
                "--port",
                "8000",
                "--no-access-log",
                "--timeout-graceful-shutdown",
                "15",
            ],
        )
    if role == ["worker"]:
        from app.v2.worker import main as worker

        worker()
    elif role == ["health"]:
        if HEARTBEAT.exists():
            return int(time() - HEARTBEAT.stat().st_mtime > 15)
        with urlopen("http://127.0.0.1:8000/healthz", timeout=2) as response:
            return int(response.status != 200)
    else:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
