"""Model resolver for alias resolution and access control.

Implements US-9.6: Model Not Allowed - ensures users can only access permitted models.
"""

import fnmatch
import logging
import re
from typing import Any

from src.shared.config import Settings, get_settings
from src.shared.exceptions import ModelNotAllowedError
from src.shared.schemas.auth import TokenContext

logger = logging.getLogger(__name__)


# Default model alias mappings
DEFAULT_MODEL_ALIASES: dict[str, str] = {
    "global.moonshotai.kimi-k3": "global.moonshotai.kimi-k3",
    "us.moonshotai.kimi-k3": "us.moonshotai.kimi-k3",
    # Version-pinned /model aliases: <family><major><minor>, compact, no
    # separators (e.g. opus48, sonnet46, haiku45). Each → an invocable
    # inference-profile ID (global. prefix), verified ACTIVE + invokable
    # (issues #2279/#2300). Bare opus/sonnet/haiku removed: a /model choice
    # must name an explicit version so it can't silently drift.
    # The spellings Claude Code and the Claude ACP adapter use for the same models
    # (`claude-<family>-<major>-<minor>`, optionally dated). Each is already a
    # version-pinned name, so it keeps the "no bare family alias" rule. Without
    # these a Claude Code `/model opus` on a Dev Box, or Kiro Crew's model
    # dropdown, answered 403 model_not_allowed although the owner was entitled to
    # the very same inference profile (dev 2026-10-25).
    "claude-opus-5-5": "global.anthropic.claude-opus-5-5",
    "claude-opus-5": "global.anthropic.claude-opus-5",
    "claude-opus-4-8": "global.anthropic.claude-opus-4-8",
    "claude-opus-4-7": "global.anthropic.claude-opus-4-7",
    "claude-opus-4-6": "global.anthropic.claude-opus-4-6-v1",
    "claude-opus-4-5-20251101": "global.anthropic.claude-opus-4-5-20251101-v1:0",
    "claude-sonnet-5-5": "global.anthropic.claude-sonnet-5-5",
    "claude-sonnet-5": "global.anthropic.claude-sonnet-5",
    "claude-sonnet-4-6": "global.anthropic.claude-sonnet-4-6",
    "claude-sonnet-4-5-20250929": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "claude-haiku-5-5": "global.anthropic.claude-haiku-5-5",
    "claude-haiku-4-5-20251001": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
    "claude-haiku-4-5": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
    "opus55": "global.anthropic.claude-opus-5-5",
    "opus5": "global.anthropic.claude-opus-5",
    "opus48": "global.anthropic.claude-opus-4-8",
    "opus47": "global.anthropic.claude-opus-4-7",
    "opus46": "global.anthropic.claude-opus-4-6-v1",
    "opus45": "global.anthropic.claude-opus-4-5-20251101-v1:0",
    "sonnet55": "global.anthropic.claude-sonnet-5-5",
    "sonnet5": "global.anthropic.claude-sonnet-5",
    "sonnet46": "global.anthropic.claude-sonnet-4-6",
    "sonnet45": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "haiku55": "global.anthropic.claude-haiku-5-5",
    "haiku45": "global.anthropic.claude-haiku-4-5-20251001-v1:0",
    # Excluded (listed ACTIVE but do not invoke for us, #2300): sonnet-4-20250514
    # (Legacy/access-denied) and fable-5 (non-default data-retention required).
    # Claude 3.5 models
    "claude-3.5-sonnet": "anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-sonnet": "anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-sonnet-latest": "anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-sonnet-v2": "anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3.5-haiku": "anthropic.claude-3-5-haiku-20241022-v1:0",
    "claude-3-5-haiku": "anthropic.claude-3-5-haiku-20241022-v1:0",
    # Claude 3 models
    "claude-3-opus": "anthropic.claude-3-opus-20240229-v1:0",
    "claude-3-sonnet": "anthropic.claude-3-sonnet-20240229-v1:0",
    "claude-3-haiku": "anthropic.claude-3-haiku-20240307-v1:0",
    # Claude 4 / Claude Sonnet 4 / Claude Opus 4 (latest)
    "claude-sonnet-4": "anthropic.claude-sonnet-4-20250514-v1:0",
    "claude-4-sonnet": "anthropic.claude-sonnet-4-20250514-v1:0",
    "claude-opus-4": "anthropic.claude-opus-4-20250514-v1:0",
    "claude-4-opus": "anthropic.claude-opus-4-20250514-v1:0",
    # Cross-region inference profiles (global — routes to optimal region automatically)
    "claude-3.5-sonnet-global": "global.anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-sonnet-global": "global.anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-haiku-global": "global.anthropic.claude-3-5-haiku-20241022-v1:0",
    "claude-3-opus-global": "global.anthropic.claude-3-opus-20240229-v1:0",
    "claude-3-sonnet-global": "global.anthropic.claude-3-sonnet-20240229-v1:0",
    "claude-3-haiku-global": "global.anthropic.claude-3-haiku-20240307-v1:0",
    "claude-sonnet-4-global": "global.anthropic.claude-sonnet-4-20250514-v1:0",
    "claude-opus-4-global": "global.anthropic.claude-opus-4-20250514-v1:0",
    # US-region inference profiles (stays within US regions)
    "claude-3.5-sonnet-us": "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-sonnet-us": "us.anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-haiku-us": "us.anthropic.claude-3-5-haiku-20241022-v1:0",
    "claude-sonnet-4-us": "us.anthropic.claude-sonnet-4-20250514-v1:0",
    "claude-opus-4-us": "us.anthropic.claude-opus-4-20250514-v1:0",
    # EU-region inference profiles (stays within EU regions)
    "claude-3.5-sonnet-eu": "eu.anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-sonnet-eu": "eu.anthropic.claude-3-5-sonnet-20241022-v2:0",
    "claude-3-5-haiku-eu": "eu.anthropic.claude-3-5-haiku-20241022-v1:0",
    "claude-sonnet-4-eu": "eu.anthropic.claude-sonnet-4-20250514-v1:0",
    "claude-opus-4-eu": "eu.anthropic.claude-opus-4-20250514-v1:0",
    # Amazon Titan models
    "titan-text-express": "amazon.titan-text-express-v1",
    "titan-text-lite": "amazon.titan-text-lite-v1",
    "titan-text-premier": "amazon.titan-text-premier-v1:0",
    # Llama models
    "llama-3-70b": "meta.llama3-70b-instruct-v1:0",
    "llama-3-8b": "meta.llama3-8b-instruct-v1:0",
    # Mistral models
    "mistral-7b": "mistral.mistral-7b-instruct-v0:2",
    "mistral-large": "mistral.mistral-large-2402-v1:0",
    "mixtral-8x7b": "mistral.mixtral-8x7b-instruct-v0:1",
}


# Default allowed model patterns (can be overridden per org/team)
DEFAULT_ALLOWED_PATTERNS: list[str] = [
    "anthropic.claude-*",
    "amazon.titan-*",
    "meta.llama*",
    "mistral.*",
    # Cross-region inference profiles
    "global.anthropic.claude-*",
    "us.anthropic.claude-*",
    "eu.anthropic.claude-*",
    # OpenAI models via the bedrock-mantle passthrough (#2709). Codex routes
    # openai.gpt-5.5 through /openai/v1/responses; without an openai.* pattern
    # here check_model_access would 403 every Codex run (#2713 C1). Governance
    # for this path is the route-level gate (mantle_allowed_models) plus the
    # Step-2 IAM Deny — this default only unblocks the metered gateway path.
    "openai.*",
    "global.moonshotai.kimi-k3",
    "us.moonshotai.kimi-k3",
]


class ModelResolver:
    """Resolves model aliases and checks model access permissions.

    Implements:
    - Model alias resolution (e.g., "claude-3.5-sonnet" -> Bedrock model ID)
    - Model access control per tenant (org/team)
    - US-9.6: Model Not Allowed error handling
    """

    def __init__(
        self,
        custom_aliases: dict[str, str] | None = None,
        allowed_models_config: dict[str, list[str]] | None = None,
    ) -> None:
        """Initialize the model resolver.

        Args:
            custom_aliases: Additional alias mappings to merge with defaults
            allowed_models_config: Per-tenant allowed model patterns
                                   Key: org_id or "org_id:team_id"
                                   Value: List of allowed model patterns (glob style)
        """
        self._aliases = {**DEFAULT_MODEL_ALIASES}
        if custom_aliases:
            self._aliases.update(custom_aliases)

        self._allowed_models_config = allowed_models_config or {}

    def resolve_model(self, model_name: str, org_id: str | None = None) -> str:
        """Resolve a model alias to its Bedrock model ID.

        Args:
            model_name: The model name or alias provided in the request
            org_id: Optional organization ID for org-specific aliases

        Returns:
            The resolved Bedrock model ID
        """
        # Check org-specific aliases first (future enhancement)
        # For now, use global aliases

        # Try to resolve alias
        resolved = self._aliases.get(model_name)
        if resolved:
            logger.debug(f"Resolved model alias '{model_name}' to '{resolved}'")
            return resolved

        # If not an alias, return as-is (assume it's a full Bedrock model ID)
        return model_name

    def map_to_bedrock_model(self, model: str) -> str:
        """Map a model name to its Bedrock model ID.

        This is an alias for resolve_model for API consistency.

        Args:
            model: The model name or alias

        Returns:
            The Bedrock model ID
        """
        return self.resolve_model(model)

    def is_model_allowed(self, model_id: str, context: TokenContext) -> bool:
        """Check if a model is allowed for the given context.

        Args:
            model_id: The resolved Bedrock model ID
            context: The token context with tenant information

        Returns:
            True if the model is allowed, False otherwise
        """
        allowed_patterns = self._get_allowed_patterns(context)

        for pattern in allowed_patterns:
            if fnmatch.fnmatch(model_id, pattern):
                logger.debug(f"Model '{model_id}' allowed by pattern '{pattern}'")
                return True

        logger.warning(f"Model '{model_id}' not allowed for org={context.org_id}, team={context.team_id}")
        return False

    def check_model_access(self, model_id: str, context: TokenContext) -> None:
        """Check model access and raise exception if not allowed.

        Args:
            model_id: The resolved Bedrock model ID
            context: The token context with tenant information

        Raises:
            ModelNotAllowedError: If the model is not allowed
        """
        if not self.is_model_allowed(model_id, context):
            allowed_models = self.get_allowed_models(context)
            raise ModelNotAllowedError(model=model_id, allowed_models=allowed_models)

    def get_allowed_models(self, context: TokenContext) -> list[str]:
        """Get list of allowed model patterns for the given context.

        Args:
            context: The token context with tenant information

        Returns:
            List of allowed model patterns (glob-style)
        """
        return self._get_allowed_patterns(context)

    def get_configured_allowed_models(
        self,
        context: TokenContext,
    ) -> tuple[list[str] | None, str]:
        """Return the explicit org/team policy or ``None`` for inheritance.

        Persona admission must distinguish an absent policy from an explicit
        empty list: absent inherits its versioned compatibility baseline while
        empty denies all.  The general proxy API keeps using
        :meth:`get_allowed_models`, whose absent-policy baseline is broader.
        """
        team_key = f"{context.org_id}:{context.team_id}"
        if team_key in self._allowed_models_config:
            return list(self._allowed_models_config[team_key]), f"team:{team_key}"
        if context.org_id in self._allowed_models_config:
            return list(self._allowed_models_config[context.org_id]), f"org:{context.org_id}"
        return None, "platform-baseline"

    def get_available_models(self, context: TokenContext) -> list[dict[str, Any]]:
        """Get list of available models for the given context.

        Returns models that the user has access to, including resolved aliases.

        Args:
            context: The token context with tenant information

        Returns:
            List of model information dictionaries
        """
        import time

        allowed_patterns = self._get_allowed_patterns(context)
        models = []

        # Add aliases that resolve to allowed models
        for alias, bedrock_id in self._aliases.items():
            for pattern in allowed_patterns:
                if fnmatch.fnmatch(bedrock_id, pattern):
                    models.append(
                        {
                            "id": alias,
                            "object": "model",
                            "created": int(time.time()),
                            "owned_by": self._get_model_owner(bedrock_id),
                        }
                    )
                    break

        return models

    def get_claude_desktop_models(self, context: TokenContext) -> list[dict[str, Any]]:
        """List distinct, allowed Claude inference profiles for this caller."""
        import time

        candidates = {*self._aliases.values(), *self._get_allowed_patterns(context)}
        profile_ids: set[str] = set()
        for candidate in candidates:
            model_id = self.resolve_model(candidate, context.org_id)
            if not re.fullmatch(r"[a-z][a-z0-9-]*\.anthropic\.claude-[a-z0-9][a-z0-9.:-]*", model_id):
                continue
            if self.resolve_model(model_id, context.org_id) != model_id:
                continue
            if self.is_model_allowed(model_id, context):
                profile_ids.add(model_id)

        def version_key(model_id: str) -> tuple[int, int, tuple[int, ...], str]:
            numbers = [int(part) for part in re.findall(r"\d+", model_id.split(".claude-", 1)[1])]
            major = numbers[0] if numbers else 0
            minor = numbers[1] if len(numbers) > 1 and numbers[1] < 100 else 0
            return major, minor, tuple(numbers[1:]), model_id

        ordered_ids = sorted(
            profile_ids,
            key=version_key,
            reverse=True,
        )
        created = int(time.time())
        return [{"id": model_id, "object": "model", "created": created, "owned_by": "anthropic"} for model_id in ordered_ids]

    def _get_allowed_patterns(self, context: TokenContext) -> list[str]:
        """Get allowed model patterns for the given context.

        Checks in order:
        1. Team-specific patterns (org_id:team_id)
        2. Org-specific patterns (org_id)
        3. Default patterns

        Args:
            context: The token context

        Returns:
            List of allowed model patterns
        """
        configured, _source = self.get_configured_allowed_models(context)
        return configured if configured is not None else DEFAULT_ALLOWED_PATTERNS

    def _get_model_owner(self, bedrock_model_id: str) -> str:
        """Extract the model owner from the Bedrock model ID.

        Args:
            bedrock_model_id: The Bedrock model ID

        Returns:
            The model owner/provider
        """
        if bedrock_model_id.startswith("anthropic."):
            return "anthropic"
        elif bedrock_model_id.startswith("amazon."):
            return "amazon"
        elif bedrock_model_id.startswith("meta."):
            return "meta"
        elif bedrock_model_id.startswith("mistral."):
            return "mistral"
        elif bedrock_model_id.startswith("cohere."):
            return "cohere"
        elif bedrock_model_id.startswith("ai21."):
            return "ai21"
        else:
            return "unknown"

    def add_alias(self, alias: str, bedrock_model_id: str) -> None:
        """Add a custom model alias.

        Args:
            alias: The alias name
            bedrock_model_id: The Bedrock model ID it maps to
        """
        self._aliases[alias] = bedrock_model_id

    def remove_alias(self, alias: str) -> bool:
        """Remove a custom model alias.

        Args:
            alias: The alias name to remove

        Returns:
            True if the alias was removed, False if it didn't exist
        """
        if alias in self._aliases:
            del self._aliases[alias]
            return True
        return False

    def set_allowed_models(self, key: str, patterns: list[str]) -> None:
        """Set allowed model patterns for an org or team.

        Args:
            key: Either org_id or "org_id:team_id"
            patterns: List of allowed model patterns (glob-style)
        """
        self._allowed_models_config[key] = patterns

    def get_all_aliases(self) -> dict[str, str]:
        """Get all model aliases.

        Returns:
            Dictionary mapping aliases to Bedrock model IDs
        """
        return dict(self._aliases)


def production_model_resolver(settings: Settings | None = None) -> ModelResolver:
    """Build the resolver from the deployed org/team policy source.

    Production supplies ``BG_MODEL_ALLOWED_MODELS_CONFIG`` through the gateway
    ConfigMap rendered from SSM.  Keeping construction here gives proxy routes
    and trusted bootstrap one source instead of an unconfigured route-local
    instance.  Settings validation errors intentionally propagate so callers
    fail closed rather than silently falling back to unrestricted defaults.
    """
    active_settings = settings or get_settings()
    return ModelResolver(allowed_models_config={scope: list(patterns) for scope, patterns in active_settings.model_allowed_models_config.items()})
