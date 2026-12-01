"""Read local native provenance alongside an unchanged provider request trace."""
import json
from pathlib import Path


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def trace_client_metadata(request_path, payload=None, *, load=_load):
    """Use the same-receipt private sidecar, or an older trace's embedded map."""
    request = Path(request_path)
    if not request.name.endswith("-request.json"):
        raise ValueError("Expected a prepared request trace path")
    receipt = request.name.removesuffix("-request.json")
    sidecar = request.with_name(receipt + "-native-client-metadata.json")
    if sidecar.is_symlink():
        raise ValueError("Linked native metadata trace")
    try:
        metadata = load(sidecar)
    except FileNotFoundError:
        if payload is None:
            payload = load(request)
        metadata = payload.get("client_metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("Native metadata trace must contain a JSON object")
    return metadata
