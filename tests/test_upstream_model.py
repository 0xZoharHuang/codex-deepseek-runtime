"""Following the Flash alias: exact qualification, one-way movement, safe failure."""
import asyncio
from contextlib import asynccontextmanager
import json

import pytest

from codex_deepseek import upstream_model as upstream
from codex_deepseek.gateway import UpstreamIdentityError, validate_observed_identity
from codex_deepseek.protocol import MODEL, prepare

NEXT = "deepseek/deepseek-v4.1-flash-0301"


@pytest.fixture(autouse=True)
def restore_selection():
    before = dict(upstream._current)
    yield
    upstream._current.clear()
    upstream._current.update(before)


class Client:
    def __init__(self, name=NEXT, *, tags=("deepseek",), status=200, **changes):
        self.calls = []
        self.status = status
        self.values = {
            "model/" + upstream.ALIAS: {"id": upstream.ALIAS, "alias_target": {"slug": name}},
            "model/" + str(name): {
                "id": name, "created": upstream.DEFAULT_CREATED + 100, "context_length": 1048576,
                "architecture": {"input_modalities": ["text", "image"]},
                "supported_parameters": sorted(upstream.REQUIRED_PARAMETERS), **changes},
            "models/" + str(name) + "/endpoints": {"endpoints": [{"tag": tag} for tag in tags]},
        }

    @asynccontextmanager
    async def request(self, method, url, *, api_key, policy):
        assert method == "GET" and api_key == "KEY"
        path = url.removeprefix(upstream.API)
        self.calls.append(path)

        class Response:
            status = self.status

            async def json(_self):
                return {"data": self.values[path]}
        yield Response()


@pytest.mark.parametrize("requested,observed,provider,expected", [
    (upstream.DEFAULT, "deepseek-v4.1-flash-1214", "morph/fp8", True),
    (upstream.DEFAULT, "deepseek/deepseek-v4.1-flash-20261214", "morph/fp8", True),
    (upstream.DEFAULT, "deepseek/deepseek-v4.1-flash-20270301", "deepseek", True),
    (upstream.DEFAULT, NEXT, "deepseek", True),
    (upstream.DEFAULT, "deepseek/deepseek-v5-flash", "deepseek", True),
    (upstream.DEFAULT, NEXT, "morph/fp8", False),
    (upstream.DEFAULT, "deepseek/deepseek-v5-flash", "primeintellect", False),
    (upstream.DEFAULT, "deepseek/deepseek-v4.1-flash-1017", "deepseek", False),
    (upstream.DEFAULT, "deepseek/deepseek-v4.1-flash-20261017", "deepseek", False),
    (upstream.DEFAULT, "deepseek/deepseek-v4.1-flash", "deepseek", False),
    (upstream.DEFAULT, "deepseek/deepseek-v4-flash-0731", "deepseek", False),
    (upstream.DEFAULT, "deepseek/deepseek-v5-pro", "deepseek", False),
    (upstream.DEFAULT, "other/deepseek-v5-flash", "deepseek", False),
    (upstream.DEFAULT, "deepseek/deepseek-v4.1-flash-9999", "deepseek", False),
    ("deepseek/deepseek-v5-flash", "deepseek/deepseek-v5-flash-20270601", "morph/fp8", True),
])
def test_only_the_official_route_may_roll_forward(requested, observed, provider, expected):
    assert upstream.satisfies(requested, observed, provider) is expected


def test_inflight_response_is_checked_against_its_own_request():
    upstream._current.update(model=NEXT, created=upstream.DEFAULT_CREATED + 100)
    validate_observed_identity({"model": upstream.DEFAULT, "provider": "Morph"}, "morph/fp8", requested_model=upstream.DEFAULT)
    with pytest.raises(UpstreamIdentityError):
        validate_observed_identity({"model": upstream.DEFAULT, "provider": "Morph"}, "morph/fp8")


async def test_qualified_target_is_adopted_and_used_by_new_requests():
    found = await upstream.discover(Client(), "KEY")
    assert found == {"model": NEXT, "created": upstream.DEFAULT_CREATED + 100}
    upstream._current.update(found)
    payload, _ = prepare({"model": MODEL, "input": []})
    assert payload["model"] == NEXT


@pytest.mark.parametrize("client", [
    Client(upstream.DEFAULT), Client("deepseek/deepseek-v5-pro"), Client("other/model"), Client(None),
    Client(tags=("morph/fp8",)), Client(tags=()), Client(context_length=131072),
    Client(architecture={"input_modalities": ["text"]}), Client(supported_parameters=["tools"]),
    Client(created=upstream.DEFAULT_CREATED), Client(id="deepseek/other"),
])
async def test_unqualified_target_keeps_the_current_snapshot(client):
    assert await upstream.discover(client, "KEY") is None
    assert upstream.current() == upstream.DEFAULT


@pytest.mark.parametrize("client,expected", [(Client(), NEXT), (Client(status=503), upstream.DEFAULT)])
async def test_follower_persists_success_and_survives_failure(tmp_path, client, expected):
    task = asyncio.create_task(upstream.follow(client, lambda: "KEY", tmp_path))
    try:
        for _ in range(100):
            await asyncio.sleep(.01)
            if client.calls and (expected == upstream.DEFAULT or (tmp_path / upstream.STATE).exists()):
                break
        assert not task.done() and upstream.read(tmp_path)["model"] == expected
        assert upstream.current() == expected
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("content", ["{", "[]", json.dumps({"model": "other/model", "created": 1999999999}),
                                     json.dumps({"model": NEXT, "created": 1})])
def test_damaged_or_older_state_uses_the_built_in_snapshot(tmp_path, content):
    (tmp_path / upstream.STATE).write_text(content, encoding="utf-8")
    assert upstream.load(tmp_path) == upstream.DEFAULT
