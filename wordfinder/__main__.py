import logging
import os
import sys

import uvicorn

from .config import ConfigError, load
from .web import create_app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("WF_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = load()
    except ConfigError as e:
        sys.exit(f"Konfigurationsfehler: {e}")
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("WF_HOST", "127.0.0.1"),
        port=int(os.environ.get("WF_PORT", "8080")),
        access_log=False,
        log_config=None,
        server_header=False,
        # Nur diesen Absendern werden X-Forwarded-*-Header geglaubt (Reverse Proxy).
        forwarded_allow_ips=os.environ.get("WF_TRUSTED_PROXIES", "127.0.0.1"),
        timeout_graceful_shutdown=8,
    )


if __name__ == "__main__":
    main()
