"""Resolve a model route from the shared project configuration."""

from collections.abc import Mapping


def resolve_model_route(config, role):
    routing = config.get("llm_routing") or {}
    if not isinstance(routing, Mapping):
        raise ValueError("llm_routing must be a mapping")
    defaults = routing.get("defaults") or {}
    roles = routing.get("roles") or {}
    if not isinstance(defaults, Mapping) or not isinstance(roles, Mapping):
        raise ValueError("llm_routing defaults and roles must be mappings")
    override = roles.get(role) or {}
    if not isinstance(override, Mapping):
        raise ValueError(f"llm_routing role {role} must be a mapping")
    route = {**defaults, **override}
    if role == "verifier_content" and (config.get("verification") or {}).get("llm_check") is False:
        return {"provider": "none"}
    if route.get("provider", "none") == "none":
        return {"provider": "none"}
    return route
