import hmac

from fastapi import Request

from researchflow.errors import ErrorCode, RFError


async def require_api_key(request: Request) -> str:
    """Validate `Authorization: Bearer <RF_API_KEY>` and return the MVP single user id (ADR-005)."""
    settings = request.app.state.settings
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), settings.api_key.encode()):
        raise RFError(401, ErrorCode.UNAUTHORIZED, "Missing or invalid API key")
    return settings.default_user_id
