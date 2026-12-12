"""DeepSeek Platform routes. One native profile owns exactly one model and endpoint."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib

from .platforms import private_directory
from .protocol_errors import ProtocolError

MODEL_ENV = "CODEX_DEEPSEEK_PLATFORM_MODEL"
FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
MODELS = {FLASH: "DeepSeek V4.1 Flash", PRO: "DeepSeek V4 Pro"}
PROVIDER = "deepseek-platform"
URL = "https://api.deepseek.com/responses"
ITEM_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")


def native_item(item):
    # fe136 removes unprefixed IDs on the next request. Preserve raw IDs in
    # the authenticated ledger and only wrap them on the native wire.
    value = item.get("id")
    if isinstance(value, str) and ITEM_ID.fullmatch(value):
        return {**item, "id": "ds_" + value}
    return item


def native_response(response):
    if isinstance(response.get("output"), list):
        return {**response, "output": [native_item(i) for i in response["output"]]}
    return response


def native_event(event):
    event = dict(event)
    if isinstance(event.get("item"), dict):
        event["item"] = native_item(event["item"])
    if isinstance(event.get("response"), dict):
        event["response"] = native_response(event["response"])
    value = event.get("item_id")
    if isinstance(value, str) and ITEM_ID.fullmatch(value):
        event["item_id"] = "ds_" + value
    return event


def restore_item_ids(items):
    for item in items:
        value = item.get("id")
        if isinstance(value, str) and value.startswith("ds_") and ITEM_ID.fullmatch(value[3:]):
            item["id"] = value[3:]


def selected_model():
    model = os.environ.get(MODEL_ENV)
    if model is not None and model not in MODELS:
        raise ProtocolError("Select deepseek-flash or deepseek-v4-pro for DeepSeek Platform")
    return model


def select_profile(arguments, root):
    if arguments[:1] == ["--platform"]:
        if len(arguments) < 2 or arguments[1] not in MODELS:
            raise ProtocolError("Usage: cds --platform deepseek-flash|deepseek-v4-pro [Codex arguments]")
        if selected_model() not in (None, arguments[1]):
            raise ProtocolError("Conflicting DeepSeek Platform models")
        os.environ[MODEL_ENV] = arguments[1]
        arguments = arguments[2:]
    model = selected_model()
    if model:
        os.environ.setdefault("CODEX_DEEPSEEK_HOME", str(root / "platform" / model))
        # Keep unrelated provider credentials outside the Platform worker/doctor.
        os.environ.pop("OPENROUTER_API_KEY", None)
        if arguments[:1] == ["setup-key"] or arguments[:2] == ["runtime", "setup-key"]:
            raise ProtocolError("Use DEEPSEEK_API_KEY or the Windows ai.codex.deepseek.platform credential")
    return arguments


def check_home(home, model):
    """Check the binding even for commands that never launch the gateway."""
    path = home / "provider-state" / "model-route"
    if path.is_symlink():
        raise ProtocolError("Invalid CDS model route binding")
    if path.exists():
        if path.read_text(encoding="utf-8") != (model or "openrouter"):
            raise ProtocolError("This CDS home belongs to a different model route. Use a separate home")
    else:
        # Pre-Platform releases had no model-route marker. Distinguish a legacy
        # home from a damaged direct profile before accepting the default route.
        policy_path = home / "runtime-policy" / "config.toml"
        if policy_path.is_file():
            with policy_path.open("rb") as stream:
                if tomllib.load(stream).get("model") in MODELS:
                    raise ProtocolError("Platform model route marker missing. Restore the original binding")
        from .service import read_descriptor
        if read_descriptor(home).get("platform_model"):
            raise ProtocolError("Platform model route marker missing. Restore the original binding")
    if model and not path.exists() and any((home / entry).exists() for entry in (
        "sessions", "runtime-policy/config.toml", "provider-state/adapter.sqlite",
        "provider-state/gateway.json", "app-server-daemon/daemon.pid",
    )):
        raise ProtocolError("DeepSeek Platform requires a fresh CDS home. Existing history cannot change routes")


def bind_home(home, model, catalog):
    from .image_provider import atomic_write
    from .provider_config import locked

    with locked(home, create=True) as state:
        check_home(home, model)
        path = state / "model-route"
        if model and any((state / name).exists() for name in ("provider-routing.json", "image-transport.json")):
            raise ProtocolError("OpenRouter routing and Files settings are incompatible with a Platform home")
        if not path.exists():
            atomic_write(path, (model or "openrouter").encode())
        if not model:
            return catalog
        # Derive a single-model catalog from the installed, verified native defaults.
        data = json.loads(catalog.read_text(encoding="utf-8"))
        entry, = data["models"]
        entry.update(slug=model, display_name=MODELS[model], description=MODELS[model] + " via DeepSeek Platform",
                     auto_review_model_override=model, input_modalities=["text", "image"] if model == FLASH else ["text"],
                     supports_image_detail_original=model == FLASH)
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        target = home / "runtime-policy"
        private_directory(target)
        path = target / ("catalog-" + hashlib.sha256(encoded).hexdigest()[:20] + ".json")
        if not path.exists():
            atomic_write(path, encoded)
        if path.is_symlink() or path.read_bytes() != encoded:
            raise ProtocolError("Invalid Platform catalog")
        return path


def route(model):
    """Receipt identity binds the endpoint and model, including replay proofs."""
    if model not in MODELS:
        raise ProtocolError("Unsupported DeepSeek Platform model")
    return PROVIDER + "/" + model


def policy(model):
    if model not in MODELS:
        raise ProtocolError("Unsupported DeepSeek Platform model")
    return {"schema": 1, "ordinary_default_provider": PROVIDER, "platform_model": model}
