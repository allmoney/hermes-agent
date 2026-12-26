from __future__ import annotations


def _coerce_timeout(raw: object) -> float | None:
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        return None
    if timeout <= 0:
        return None
    return timeout


def _custom_provider_entry(
    config: object, provider_id: str
) -> dict[str, object] | None:
    """Resolve a ``custom:<name>`` provider id against ``custom_providers``.

    The keyed ``providers`` dict is only one of two places a provider can be
    declared.  Entries added through the picker / ``custom_providers`` list
    keep their legacy list shape and are addressed at runtime as
    ``custom:<name>`` (e.g. ``custom:llm-pool``).  Looking them up in
    ``providers`` alone silently returns None, so every per-provider timeout
    knob on such an entry was ignored — a local pool endpoint then fell
    through to the implicit 90s default, which the local-endpoint
    short-circuit turns into ``inf`` (stale watchdog disarmed, read=None),
    i.e. a request that hangs forever and holds the session turn lease.
    """
    if not provider_id or not isinstance(config, dict):
        return None

    name = provider_id.split(":", 1)[1] if ":" in provider_id else provider_id
    name_norm = name.strip().lower()
    entries = config.get("custom_providers")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        candidates = {
            str(entry.get("name", "") or "").strip().lower(),
            str(entry.get("provider_key", "") or "").strip().lower(),
        }
        if name_norm and name_norm in candidates:
            return entry
    return None


def _provider_config_for(
    config: object, provider_id: str
) -> dict[str, object] | None:
    """Return the provider config block for *provider_id* from either schema."""
    providers = config.get("providers", {}) if isinstance(config, dict) else {}
    provider_config = (
        providers.get(provider_id, {}) if isinstance(providers, dict) else {}
    )
    if isinstance(provider_config, dict) and provider_config:
        return provider_config
    if provider_id.startswith("custom:"):
        return _custom_provider_entry(config, provider_id)
    return provider_config if isinstance(provider_config, dict) else None


def get_provider_request_timeout(
    provider_id: str, model: str | None = None
) -> float | None:
    """Return a configured provider request timeout in seconds, if any."""
    if not provider_id:
        return None

    try:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly()
    except Exception:
        return None

    provider_config = _provider_config_for(config, provider_id)
    if not isinstance(provider_config, dict):
        return None

    model_config = _get_model_config(provider_config, model)
    if model_config is not None:
        timeout = _coerce_timeout(model_config.get("timeout_seconds"))
        if timeout is not None:
            return timeout

    return _coerce_timeout(provider_config.get("request_timeout_seconds"))


def get_provider_stale_timeout(
    provider_id: str, model: str | None = None
) -> float | None:
    """Return a configured non-stream stale timeout in seconds, if any."""
    if not provider_id:
        return None

    try:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly()
    except Exception:
        return None

    providers = config.get("providers", {}) if isinstance(config, dict) else {}
    provider_config = _provider_config_for(config, provider_id)
    if not isinstance(provider_config, dict):
        return None

    model_config = _get_model_config(provider_config, model)
    if model_config is not None:
        timeout = _coerce_timeout(model_config.get("stale_timeout_seconds"))
        if timeout is not None:
            return timeout

    return _coerce_timeout(provider_config.get("stale_timeout_seconds"))


def _get_model_config(
    provider_config: dict[str, object], model: str | None
) -> dict[str, object] | None:
    if not model:
        return None

    models = provider_config.get("models", {})
    model_config = models.get(model, {}) if isinstance(models, dict) else {}
    if isinstance(model_config, dict):
        return model_config
    return None
