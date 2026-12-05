"""HTTP API routes for the config Mini App.

Provides endpoints for reading and writing the OpenShrimp config,
authenticated via Telegram initData or HMAC token.

Uses ruamel.yaml round-trip loading so that comments and formatting in
the user's config file are preserved across edits.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from open_shrimp.backend.opencode import _http
from open_shrimp.client_manager import close_sessions_for_context
from open_shrimp.config import (
    Config,
    _validate_raw,
    check_directory,
    config_to_dict,
    effective_backend,
    load_config,
    load_raw_yaml,
    patch_raw_yaml,
    to_plain,
    write_raw_yaml,
)
from open_shrimp.review.auth import AuthError, authenticate
from open_shrimp.sandbox import SandboxManager

logger = logging.getLogger(__name__)


async def _authenticate(request: Request) -> int:
    """Validate the Authorization header and return the user ID.

    initData only.  PUT /api/config rewrites ``allowed_users``, and a
    group-chat token is held by every member who tapped its button.
    """
    config: Config = request.app.state.config
    authorization = request.headers.get("authorization", "")
    return await authenticate(
        authorization, config.telegram.token, config.allowed_users,
        app=None,
    )


async def config_get_endpoint(request: Request) -> JSONResponse:
    """GET /api/config -- return current config (without telegram token)."""
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    config: Config = request.app.state.config
    data = config_to_dict(config)

    # Strip the telegram token for security.
    data.pop("telegram", None)
    # Strip review config (not editable via this UI).
    data.pop("review", None)
    data.pop("instance_name", None)
    data["read_source_options"] = _read_source_options(config)

    return JSONResponse(data)


def _read_source_options(config: Config) -> list[str]:
    """Event source names a context's ``read_sources`` can usefully hold.

    The running sources whose adapter serves reads, plus any name a context
    already lists, so the editor can show and clear one that has stopped
    qualifying.  Not part of the config: the editor reads it and never
    sends it back.
    """
    from open_shrimp.events.base import SupportsRead
    from open_shrimp.events.manager import get_active_adapter

    names = [
        source.name
        for source in (config.events.sources if config.events else [])
        if isinstance(get_active_adapter(source.name), SupportsRead)
    ]
    for ctx in config.contexts.values():
        names.extend(n for n in ctx.read_sources if n not in names)
    return names


async def config_put_endpoint(request: Request) -> JSONResponse:
    """PUT /api/config -- save updated config (comment-preserving).

    Body: ``{"config": {...}, "purge_history": [names]}``.  A removed
    context's transcripts and memory are kept unless its name is in
    ``purge_history``.
    """
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    config_path = getattr(request.app.state, "config_path", None)
    if not config_path:
        return JSONResponse(
            {"error": "Config path not available"}, status_code=500
        )

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
    if not isinstance(payload, dict):
        payload = {}
    body = payload.get("config")
    purge_history = payload.get("purge_history", [])
    if not (
        isinstance(body, dict)
        and isinstance(purge_history, list)
        and all(isinstance(n, str) for n in purge_history)
    ):
        return JSONResponse(
            {"error": "Body must be {config: object, purge_history: string[]}"},
            status_code=400,
        )

    old_config: Config = request.app.state.config
    old_context_names = set(old_config.contexts.keys())

    path = Path(config_path)

    # Load the existing file with ruamel.yaml to preserve comments.
    try:
        raw = load_raw_yaml(path)
    except Exception:
        logger.exception("Failed to load raw YAML from %s", config_path)
        return JSONResponse(
            {"error": "Failed to read existing config file"},
            status_code=500,
        )

    # Patch only the editable fields into the round-trip structure.
    patch_raw_yaml(raw, body)

    # Validate the patched config (needs plain dicts for isinstance checks).
    try:
        _validate_raw(to_plain(raw))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=422)

    # Write back, preserving comments on untouched sections.
    try:
        write_raw_yaml(path, raw)
    except OSError as e:
        logger.exception("Failed to write config to %s", config_path)
        return JSONResponse(
            {"error": f"Failed to write config: {e}"}, status_code=500
        )

    # Update app.state.config immediately so the next GET returns
    # fresh data (the watcher handles bot_data separately).
    try:
        new_config = load_config(config_path)
        request.app.state.config = new_config
    except Exception:
        logger.exception("Failed to reload config after write")
        return JSONResponse({"ok": True})

    new_context_names = set(new_config.contexts.keys())
    removed = old_context_names - new_context_names
    if removed:
        from open_shrimp.sandbox.manager import destroy_contexts_background

        sandbox_managers = getattr(request.app.state, "sandbox_managers", None)
        destroy_contexts_background(
            removed, sandbox_managers or {},
            purge_history=set(purge_history),
        )

    return JSONResponse({"ok": True})


def _normalise_model_options(
    models: list[dict[str, Any]],
    extra_values: set[str] | None = None,
) -> list[dict[str, str]]:
    """Build deduped ``{value, label}`` model options for the combobox.

    Already-configured ``provider/model`` values are emitted first (so a model
    the user has set survives even if the live catalog omits it; only values
    containing ``/`` qualify), then each catalog item, sorted by ``value``.
    """
    options: list[dict[str, str]] = []
    seen: set[str] = set()

    for value in sorted(extra_values or set()):
        if "/" not in value or value in seen:
            continue
        seen.add(value)
        options.append({"value": value, "label": value})

    for item in models:
        provider_id = item.get("providerID")
        model_id = item.get("id") or item.get("apiID")
        if not isinstance(provider_id, str) or not isinstance(model_id, str):
            continue
        value = f"{provider_id}/{model_id}"
        if value in seen:
            continue
        seen.add(value)
        name = item.get("name")
        label = value
        if isinstance(name, str) and name and name != model_id:
            label = f"{value} - {name}"
        options.append({"value": value, "label": label})
    return sorted(options, key=lambda option: option["value"])


def _connected_provider_models(payload: Any) -> list[dict[str, Any]]:
    """Flatten a ``GET /provider`` payload into catalog items for connected providers.

    ``all`` is the whole models.dev catalog plus custom providers, so only
    providers named in ``connected`` are kept. Each item takes its provider id
    and its key in the ``models`` map, which is what a context's ``model``
    field names.
    """
    if not isinstance(payload, dict):
        return []
    providers = payload.get("all")
    connected = payload.get("connected")
    if not isinstance(providers, list) or not isinstance(connected, list):
        return []
    connected_ids = {c for c in connected if isinstance(c, str)}
    items: list[dict[str, Any]] = []
    for provider in providers:
        if not isinstance(provider, dict):
            continue
        provider_id = provider.get("id")
        models = provider.get("models")
        if provider_id not in connected_ids or not isinstance(models, dict):
            continue
        for model_id, model in models.items():
            if not isinstance(model, dict):
                continue
            items.append({
                "providerID": provider_id,
                "id": model_id,
                "name": model.get("name"),
            })
    return items


async def models_endpoint(request: Request) -> JSONResponse:
    """GET /api/config/models -- return OpenCode model options.

    Models reflect the *host's* ``opencode auth login`` state and host
    directory tree.  A sandboxed opencode context whose guest carries
    different provider auth could diverge from what's listed here; the model
    field stays free-text, so an unlisted model remains enterable.
    """
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    config: Config = request.app.state.config
    directory = request.query_params.get("directory") or None
    if directory is None and config.default_context in config.contexts:
        directory = config.contexts[config.default_context].directory
    if directory is None and config.contexts:
        directory = next(iter(config.contexts.values())).directory
    if directory is None:
        directory = "."

    # Safety net: never spin up ``opencode serve`` for a claude_sdk context.
    # The frontend already gates calls on the effective backend; this guards
    # the case where a known context's directory resolves to claude_sdk.
    matched = next(
        (c for c in config.contexts.values() if c.directory == directory),
        None,
    )
    if matched is not None and effective_backend(matched, config) != "opencode":
        return JSONResponse({"models": []})

    try:
        raw = await _http.get_json("/provider", params={"directory": directory})
    except Exception as e:
        logger.exception("Failed to fetch OpenCode model catalog")
        return JSONResponse(
            {"error": f"Failed to fetch OpenCode models: {e}"},
            status_code=502,
        )

    models = _connected_provider_models(raw)

    configured_models = {
        ctx.model
        for ctx in config.contexts.values()
        if isinstance(ctx.model, str) and ctx.model
    }

    return JSONResponse({
        "models": _normalise_model_options(models, configured_models),
    })


async def sandboxes_endpoint(request: Request) -> JSONResponse:
    """GET /api/config/sandboxes -- return host sandbox choices and remedies."""
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    from open_shrimp.doctor import blessed_backend, sandboxes_payload
    from open_shrimp.sandbox_diagnosis import sandbox_offers

    config: Config = request.app.state.config
    offers = await sandbox_offers(config)
    backend = blessed_backend()
    blessed = next((offer for offer in offers if offer.backend == backend), None)
    return JSONResponse(sandboxes_payload(offers, blessed))


def _resolve_sandbox_manager(
    request: Request, context_name: str,
) -> tuple[SandboxManager | None, JSONResponse | None]:
    """Look up the SandboxManager for *context_name*.

    Returns ``(manager, None)`` on success, or ``(None, error_response)``
    if the context is missing, has no sandbox configured, or the manager
    for its backend isn't registered.
    """
    config: Config = request.app.state.config
    ctx = config.contexts.get(context_name)
    if ctx is None:
        return None, JSONResponse(
            {"error": f"Unknown context '{context_name}'"}, status_code=404,
        )
    if ctx.sandbox is None:
        return None, JSONResponse(
            {"error": f"Context '{context_name}' has no sandbox configured"},
            status_code=400,
        )

    sandbox_managers: dict[str, SandboxManager] | None = getattr(
        request.app.state, "sandbox_managers", None,
    )
    if not sandbox_managers:
        return None, JSONResponse(
            {"error": "Sandbox managers not available"}, status_code=500,
        )

    manager = sandbox_managers.get(ctx.sandbox.backend)
    if manager is None:
        return None, JSONResponse(
            {
                "error": (
                    f"No manager registered for backend "
                    f"'{ctx.sandbox.backend}'"
                ),
            },
            status_code=500,
        )

    return manager, None


async def sandbox_reboot_endpoint(request: Request) -> JSONResponse:
    """POST /api/sandbox/{context_name}/reboot -- stop + start, keep state."""
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    context_name = request.path_params["context_name"]
    manager, err = _resolve_sandbox_manager(request, context_name)
    if err is not None:
        return err
    assert manager is not None

    closed = await close_sessions_for_context(context_name)
    logger.info(
        "Rebooting sandbox for context '%s' (closed %d session(s))",
        context_name, closed,
    )
    try:
        await asyncio.to_thread(manager.invalidate_sandbox, context_name)
    except Exception as e:
        logger.exception(
            "Failed to reboot sandbox for context '%s'", context_name,
        )
        return JSONResponse(
            {"error": f"Failed to reboot sandbox: {e}"}, status_code=500,
        )

    return JSONResponse({"ok": True, "closed_sessions": closed})


async def sandbox_reset_endpoint(request: Request) -> JSONResponse:
    """POST /api/sandbox/{context_name}/reset -- destroy + recreate.

    Wipes overlays, state directories, libvirt domains, Lima instances and
    HCS compute systems.  Persistent volumes (libvirt) survive by design.
    """
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    context_name = request.path_params["context_name"]
    manager, err = _resolve_sandbox_manager(request, context_name)
    if err is not None:
        return err
    assert manager is not None

    closed = await close_sessions_for_context(context_name)
    logger.info(
        "Resetting sandbox for context '%s' (closed %d session(s))",
        context_name, closed,
    )
    try:
        await asyncio.to_thread(manager.destroy_context, context_name)
    except Exception as e:
        logger.exception(
            "Failed to reset sandbox for context '%s'", context_name,
        )
        return JSONResponse(
            {"error": f"Failed to reset sandbox: {e}"}, status_code=500,
        )

    return JSONResponse({"ok": True, "closed_sessions": closed})


async def validate_path_endpoint(request: Request) -> JSONResponse:
    """POST /api/config/validate-path -- check if a directory exists."""
    try:
        await _authenticate(request)
    except AuthError as e:
        return JSONResponse({"error": e.message}, status_code=e.status_code)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    path_str = body.get("path", "")
    if not path_str:
        return JSONResponse(
            {"error": "path is required"}, status_code=400
        )

    return JSONResponse(check_directory(path_str))


def create_config_routes() -> list[Route | Mount]:
    """Create routes for the config Mini App API and frontend."""
    _pkg_static = Path(__file__).resolve().parent / "static"
    _dev_dist = (
        Path(__file__).resolve().parent.parent.parent.parent
        / "web"
        / "config-app"
        / "dist"
    )
    _dist_dir = _pkg_static if _pkg_static.is_dir() else _dev_dist

    routes: list[Route | Mount] = [
        Route("/api/config", config_get_endpoint, methods=["GET"]),
        Route("/api/config", config_put_endpoint, methods=["PUT"]),
        Route("/api/config/models", models_endpoint, methods=["GET"]),
        Route("/api/config/sandboxes", sandboxes_endpoint, methods=["GET"]),
        Route(
            "/api/config/validate-path",
            validate_path_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/sandbox/{context_name}/reboot",
            sandbox_reboot_endpoint,
            methods=["POST"],
        ),
        Route(
            "/api/sandbox/{context_name}/reset",
            sandbox_reset_endpoint,
            methods=["POST"],
        ),
    ]

    if _dist_dir.is_dir():
        routes.append(
            Mount(
                "/config",
                app=StaticFiles(directory=str(_dist_dir), html=True),
                name="config-app",
            )
        )
        logger.info("Serving config Mini App from %s", _dist_dir)
    else:
        logger.warning(
            "Config Mini App dist directory not found at %s -- "
            "run 'npm run build' in web/config-app/ to build the frontend",
            _dist_dir,
        )

    return routes
