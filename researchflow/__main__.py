"""`python -m researchflow`: serve on RF_HOST/RF_PORT (defaults 127.0.0.1:8000)."""

import uvicorn

from researchflow.config import get_settings

if __name__ == "__main__":
    settings = get_settings()
    uvicorn.run("researchflow.api.app:app", host=settings.host, port=settings.port)
