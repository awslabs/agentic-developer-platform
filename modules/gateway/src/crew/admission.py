"""Per-user rate admission for both Crew dashboard transports."""

from fastapi import HTTPException
from starlette.requests import HTTPConnection

from src.ratelimit.service import RateLimitService
from src.shared.schemas.auth import TokenContext


def crew_rate_service(connection: HTTPConnection) -> RateLimitService:
    service = getattr(connection.app.state, "ratelimit_service", None)
    if service is None:
        raise HTTPException(503, detail={"error": "crew_rate_limit_unavailable"})
    return service


async def admit_crew_rate(service: RateLimitService, identity: TokenContext) -> None:
    try:
        result = await service.check_rate_limit(identity)
        if result.allowed:
            result = await service.consume_rate_limit(identity)
    except Exception:
        raise HTTPException(503, detail={"error": "crew_rate_limit_unavailable"}) from None
    if not result.allowed:
        raise HTTPException(429, detail={"error": "crew_rate_limited"}, headers={"Retry-After": str(result.retry_after_seconds or 5)})
