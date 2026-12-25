"""Follow OpenRouter's DeepSeek Flash alias to exact, qualified snapshots.

The local catalog slug never changes. This module only decides which exact
snapshot is requested upstream and which observed names satisfy that request.
"""
import asyncio
from datetime import date
import json
from pathlib import Path
import re

from .protocol_errors import ProtocolError

DEFAULT = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_CREATED = 1797250980
OFFICIAL = "deepseek"
ALIAS = "~deepseek/deepseek-flash-latest"
API = "https://openrouter.ai/api/v1/"
STATE = "upstream-model.json"
REFRESH_SECONDS = 6 * 60 * 60
RETRY_SECONDS = 10 * 60
REQUEST_SECONDS = 20
MIN_CONTEXT = 1048576
REQUIRED_PARAMETERS = frozenset({"tools", "tool_choice", "reasoning", "response_format"})
_NAME = re.compile(r"(?:deepseek/)?deepseek-v(\d{1,2})(?:\.(\d{1,2}))?-flash(?:-(\d{8}|\d{4}))?")

_current = {"model": DEFAULT, "created": DEFAULT_CREATED}


def current():
    return _current["model"]


def _parse(name):
    match = _NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        return None
    return (int(match[1]), int(match[2] or 0)), match[3]


def is_flash(name):
    return isinstance(name, str) and name.startswith("deepseek/") and _parse(name) is not None


def _newer_stamp(requested, observed):
    """Compare MMDD or YYYYMMDD stamps; a short stamp takes its nearest year."""
    def days(stamp, year):
        try:
            return date(int(stamp[:4]) if len(stamp) == 8 else year, int(stamp[-4:-2]), int(stamp[-2:])).toordinal()
        except ValueError:
            return None
    # Year 2000 is a leap year, so every real MMDD is representable.
    year = next((int(stamp[:4]) for stamp in (requested, observed) if len(stamp) == 8), 2000)
    first, second = days(requested, year), days(observed, year)
    if first is None or second is None:
        return False
    if len(requested) == len(observed) == 8:
        return second > first
    return 0 < (second - first) % 366 <= 183


def satisfies(requested, observed, provider):
    """Exact spellings always match; only DeepSeek's own route may roll forward."""
    wanted, seen = _parse(requested), _parse(observed)
    if wanted is None or seen is None:
        return False
    if wanted[0] == seen[0]:
        if wanted[1] == seen[1] or (wanted[1] and seen[1] and wanted[1][-4:] == seen[1][-4:]
                                    and len(wanted[1]) != len(seen[1])):
            return True
        if wanted[1] is None:
            return True  # An undated release resolves to its dated canonical name.
        return provider == OFFICIAL and seen[1] is not None and _newer_stamp(wanted[1], seen[1])
    return provider == OFFICIAL and seen[0] > wanted[0]


def _valid(value):
    return (isinstance(value, dict) and is_flash(value.get("model")) and type(value.get("created")) is int
            and value["created"] >= DEFAULT_CREATED)


def read(home_state):
    """The saved selection, or the built-in snapshot when absent, damaged or older."""
    try:
        value = json.loads((Path(home_state) / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = None
    return {name: value[name] for name in ("model", "created")} if _valid(value) else {
        "model": DEFAULT, "created": DEFAULT_CREATED}


def load(home_state):
    _current.update(read(home_state))
    return current()


async def _get(client, path, key):
    async with client.request("GET", API + path, api_key=key, policy="default") as response:
        if response.status != 200:
            raise ProtocolError("Model discovery returned HTTP " + str(response.status))
        value = await response.json()
    data = value.get("data") if isinstance(value, dict) else None
    if not isinstance(data, dict):
        raise ProtocolError("Model discovery returned an invalid envelope")
    return data


async def discover(client, key):
    """Return a qualified newer snapshot, or None. Never sends a model request."""
    async with asyncio.timeout(3 * REQUEST_SECONDS):
        target = (await _get(client, "model/" + ALIAS, key)).get("alias_target")
        name = target.get("slug") if isinstance(target, dict) else None
        if not is_flash(name) or name == current():
            return None
        metadata = await _get(client, "model/" + name, key)
        architecture = metadata.get("architecture")
        inputs = architecture.get("input_modalities") if isinstance(architecture, dict) else None
        parameters = metadata.get("supported_parameters")
        created, context = metadata.get("created"), metadata.get("context_length")
        if (metadata.get("id") != name or type(created) is not int or created <= _current["created"]
                or type(context) is not int or context < MIN_CONTEXT
                or not isinstance(inputs, list) or not {"text", "image"} <= set(inputs)
                or not isinstance(parameters, list) or not REQUIRED_PARAMETERS <= set(parameters)):
            return None
        endpoints = (await _get(client, "models/" + name + "/endpoints", key)).get("endpoints")
        if not any(isinstance(item, dict) and item.get("tag") == OFFICIAL
                   for item in (endpoints if isinstance(endpoints, list) else [])):
            return None
    return {"model": name, "created": created}


async def follow(client, credential, home_state):
    """Refresh in the background; every failure keeps the current snapshot."""
    from .service import atomic_json
    while True:
        delay = REFRESH_SECONDS
        try:
            found = await discover(client, credential())
            if found is not None:
                atomic_json(Path(home_state) / STATE, found)
                _current.update(found)
        except Exception:
            delay = RETRY_SECONDS
        await asyncio.sleep(delay)
