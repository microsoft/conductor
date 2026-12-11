"""Anthropic SDK client construction compatibility."""

from __future__ import annotations

from typing import Any


def build_anthropic_client_kwargs(
    api_key: str | None,
    auth_token: str | None,
) -> dict[str, Any]:
    """Preserve Conductor's X-Api-Key and dual-credential header contract on SDK 1.x and 2.x."""
    if api_key is not None:
        from anthropic import omit

        return {
            "api_key": api_key,
            "default_headers": {
                "X-Api-Key": api_key,
                "Authorization": omit if not auth_token else f"Bearer {auth_token}",
            },
        }
    if auth_token is not None:
        return {"auth_token": auth_token}
    return {}
