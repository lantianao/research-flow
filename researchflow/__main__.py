"""`python -m researchflow`: serve on RF_HOST/RF_PORT (defaults 127.0.0.1:8000)."""

import logging
import os

import uvicorn

from researchflow.config import get_settings

if __name__ == "__main__":
    # ResearchFlow has no logging config of its own, and our records only reach
    # stdout today because backend/chat/chat.py calls basicConfig as an import
    # side effect. With RF_MOUNT_UPSTREAM=false that import never happens and
    # every log below WARNING disappears -- fatal for debugging a container.
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = get_settings()
    # One process, always: InProcessTaskRunner, recover_orphans() and the SSE
    # publisher assume it.
    uvicorn.run("researchflow.api.app:app", host=settings.host, port=settings.port)
