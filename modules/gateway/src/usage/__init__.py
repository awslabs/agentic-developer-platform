"""Usage module for tracking and reporting API usage."""

from .config import AggregationInterval, UsageConfig, get_usage_config, set_usage_config
from .service import UsageService

__all__ = [
    # Configuration
    "UsageConfig",
    "AggregationInterval",
    "get_usage_config",
    "set_usage_config",
    # Service
    "UsageService",
    # Routes
    "usage_router",
]


def __getattr__(name):
    # Accounting consumers need UsageService without importing HTTP auth.
    # Normal FastAPI discovery still resolves the same authenticated router.
    if name in {"router", "usage_router"}:
        from .routes import router

        return router
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
