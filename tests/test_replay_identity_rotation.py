"""Credential rotation against the CDS gateway and a synthetic loopback provider."""

from contextlib import asynccontextmanager, closing
import json
import sqlite3

from aiohttp import ClientSession, web
import pytest

from codex_deepseek.gateway import Gateway
from codex_deepseek.opaque_replay import IDENTITY_RECORD
from codex_deepseek.platforms import private_runtime_home
from codex_deepseek.protocol import MODEL, PROVIDER, STRUCTURED_PROVIDER, ProtocolError
from codex_deepseek.state import Store
from test_gateway import fake_upstream
from test_native_payload_retry import TOKEN, binary, configure, events, invoke


IDENTITY_ENV = "CODEX_DEEPSEEK_REPLAY_IDENTITY_KEY"
OWNER_IDENTITY = "0123456789abcdef" * 4
OTHER_IDENTITY = "fedcba9876543210" * 4
OLD_KEY = "synthetic-provider-key-before-rotation"
NEW_KEY = "synthetic-provider-key-after-rotation"
OPAQUE = {
    "type": "reasoning",
    "id": "rs_rotated_fixture",
    "summary": [],
    "content": None,
    "encrypted_content": "OPAQUE_ROTATION_FIXTURE_CIPHERTEXT",
    "signature": "SYNTHETIC_PROVIDER_WIRE_ONLY_SIGNATURE",
}


@pytest.fixture
def captures(fake_upstream, monkeypatch):
    monkeypatch.setenv(IDENTITY_ENV, OWNER_IDENTITY)
    observed = []

    async def endpoint(request):
        body = await request.json()
        observed.append((request.headers["Authorization"], body))
        if any(item.get("encrypted_content") for item in body["input"]):
            reply = events(text="ROTATION_CONTINUATION_OK")
        else:
            message = {
                "type": "message",
                "id": "msg_rotated_fixture",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "ROTATION_FIRST_OK"}],
            }
            reply = events(output=[OPAQUE, message])
        return web.Response(text=reply, content_type="text/event-stream")

    fake_upstream.append(endpoint)
    return observed


def initial():
    return {"model": MODEL, "input": [{"role": "user", "content": "Seed opaque replay"}], "stream": True}


def continuation():
    body = initial()
    native = {field: value for field, value in OPAQUE.items() if field != "signature"}
    body["input"].extend([native, {"role": "assistant", "content": "ROTATION_FIRST_OK"},
                          {"role": "user", "content": "Continue opaque replay"}])
    return body


@asynccontextmanager
async def running(path, transport_key, ordinary_provider=PROVIDER):
    with closing(Store(path)) as store:
        async with Gateway(transport_key, TOKEN, store, {}, trace_source=lambda: None,
                           ordinary_default_provider=ordinary_provider) as gateway:
            async with ClientSession() as client:
                async def post(data):
                    async with client.post(
                        f"http://127.0.0.1:{gateway.port}/v1/responses", json=data,
                        headers={"Authorization": f"Bearer {TOKEN}"},
                    ) as response:
                        return response.status, await response.text()

                yield post, store


async def seed(path, provider=PROVIDER):
    async with running(path, OLD_KEY, provider) as (post, store):
        status, payload = await post(initial())
        assert status == 200 and "response.completed" in payload and "response.failed" not in payload
        assert OPAQUE["encrypted_content"] in payload
        proof, = store.db.execute(
            "SELECT value FROM adapter_metadata WHERE key LIKE 'opaque-reasoning-v3:%'"
        ).fetchall()
        for secret in (OWNER_IDENTITY, OLD_KEY, OPAQUE["encrypted_content"]):
            assert secret not in proof[0]


@pytest.mark.parametrize("provider", [PROVIDER, STRUCTURED_PROVIDER])
async def test_same_identity_can_rotate_the_transport_credential(captures, tmp_path, provider):
    path = tmp_path / "employee" / "adapter.sqlite"
    await seed(path, provider)
    # Cold start with the default official route. Attested Morph history must
    # retain its producing route even when the new gateway's default differs.
    async with running(path, NEW_KEY) as (post, store):
        status, payload = await post(continuation())
        assert status == 200 and "response.completed" in payload and "ROTATION_CONTINUATION_OK" in payload
        assert store.db.execute(
            "SELECT provider, status, upstream_status FROM receipts ORDER BY started"
        ).fetchall() == [(provider, "completed", 200), (provider, "completed", 200)]
    assert [authorization for authorization, _ in captures] == [f"Bearer {OLD_KEY}", f"Bearer {NEW_KEY}"]
    assert [body["provider"]["only"] for _, body in captures] == [[provider], [provider]]
    assert [item for item in captures[1][1]["input"] if item.get("encrypted_content")] == [OPAQUE]


@pytest.mark.parametrize("identity", [None, OTHER_IDENTITY])
async def test_original_identity_is_required_even_with_the_old_transport_key(
    captures, tmp_path, monkeypatch, identity,
):
    path = tmp_path / "employee" / "adapter.sqlite"
    await seed(path)
    if identity is None:
        monkeypatch.delenv(IDENTITY_ENV)
    else:
        monkeypatch.setenv(IDENTITY_ENV, identity)
    with closing(Store(path)) as store:
        with pytest.raises(ProtocolError, match="requires its original opaque replay identity"):
            Gateway(OLD_KEY, TOKEN, store, {})
    assert len(captures) == 1


async def test_copied_ledger_cannot_be_used_from_another_home(captures, tmp_path):
    original = tmp_path / "employee" / "adapter.sqlite"
    copied = tmp_path / "different-employee" / "adapter.sqlite"
    await seed(original)
    copied.parent.mkdir()
    with closing(Store(original)) as store, closing(sqlite3.connect(copied)) as destination:
        original_id = store.database_id
        store.db.backup(destination)
    with closing(Store(copied)) as store:
        assert store.database_id == original_id
        with pytest.raises(ProtocolError, match="requires its original opaque replay identity"):
            Gateway(NEW_KEY, TOKEN, store, {})
    assert len(captures) == 1


async def test_existing_proofs_require_the_enrollment_marker(captures, tmp_path, monkeypatch):
    path = tmp_path / "employee" / "adapter.sqlite"
    await seed(path)
    with closing(Store(path)) as store:
        with store.db:
            store.db.execute("DELETE FROM adapter_metadata WHERE key=?", (IDENTITY_RECORD,))
        for value in (OWNER_IDENTITY, None):
            if value is None:
                monkeypatch.delenv(IDENTITY_ENV)
            else:
                monkeypatch.setenv(IDENTITY_ENV, value)
            with pytest.raises(ProtocolError, match="identity marker is missing"):
                Gateway(OLD_KEY, TOKEN, store, {})
    assert len(captures) == 1


@pytest.mark.parametrize("invalid", ["", "0" * 63, "AB" * 32])
def test_malformed_identity_cannot_enroll(captures, tmp_path, monkeypatch, invalid):
    path = tmp_path / "employee" / "adapter.sqlite"
    monkeypatch.setenv(IDENTITY_ENV, invalid)
    with closing(Store(path)) as store:
        with pytest.raises(ProtocolError, match="lowercase hexadecimal"):
            Gateway(OLD_KEY, TOKEN, store, {})
        assert store.db.execute(
            "SELECT 1 FROM adapter_metadata WHERE key LIKE 'opaque-replay-identity-%'"
        ).fetchone() is None
    assert not captures


@pytest.mark.parametrize("target", ["wire-only-field", "response-id", "receipt-link"])
async def test_sealed_wire_and_receipt_cannot_be_changed_after_rotation(captures, tmp_path, target):
    path = tmp_path / "employee" / "adapter.sqlite"
    await seed(path)
    async with running(path, NEW_KEY) as (post, store):
        key, raw = store.db.execute(
            "SELECT key, value FROM adapter_metadata WHERE key LIKE 'opaque-reasoning-v3:%'"
        ).fetchone()
        proof = json.loads(raw)
        with store.db:
            if target == "response-id":
                store.db.execute("UPDATE receipts SET response_id=? WHERE id=?",
                                 ("resp_replaced_generation", proof["receipt"]))
            else:
                if target == "receipt-link":
                    # An otherwise eligible original-route receipt cannot be
                    # substituted for the receipt covered by the proof.
                    proof["receipt"] = store.start(PROVIDER, commit=False)
                    store.db.execute(
                        "UPDATE receipts SET status='completed', upstream_status=200, response_id=? WHERE id=?",
                        ("resp_other_completed", proof["receipt"]),
                    )
                else:
                    proof["wire"]["signature"] = "UNAUTHENTICATED_WIRE_EXTENSION"
                store.db.execute("UPDATE adapter_metadata SET value=? WHERE key=?", (json.dumps(proof), key))
        status, payload = await post(continuation())
        assert status == 400 and "replay evidence failed verification" in payload
        assert OPAQUE["encrypted_content"] not in payload
        assert store.db.execute("SELECT status, upstream_status FROM receipts ORDER BY started DESC LIMIT 1").fetchone() == (
            "adapter_error", None,
        )
    assert len(captures) == 1


async def test_actual_native_uuid_cold_resumes_after_transport_rotation(captures, tmp_path):
    binary()
    home, work = tmp_path / "home", tmp_path / "work"
    work.mkdir()
    private_runtime_home(home)
    ledger = home / "provider-state" / "adapter.sqlite"
    threads = []
    process_ids = []
    for key, resume, marker in [(OLD_KEY, False, "ROTATION_FIRST_OK"),
                                (NEW_KEY, True, "ROTATION_CONTINUATION_OK")]:
        with closing(Store(ledger)) as store:
            async with Gateway(key, TOKEN, store, {}, trace_source=lambda: None) as gateway:
                configure(home, gateway.port)
                run = await invoke(home, gateway.port, work, ephemeral=False, resume=resume,
                                   prompt="Continue the fixture" if resume else "Start the fixture")
        assert run["exit_code"] == 0 and marker in run["stdout"], run
        startup, = [
            event for event in map(json.loads, run["stdout"].splitlines())
            if event.get("type") == "thread.started"
        ]
        threads.append(startup["thread_id"])
        process_ids.append(run["pid"])
    assert len(captures) == 2
    first, resumed = captures
    assert len(set(process_ids)) == 2
    assert first[0] == f"Bearer {OLD_KEY}" and resumed[0] == f"Bearer {NEW_KEY}"
    assert threads[0] == threads[1] == first[1]["prompt_cache_key"] == resumed[1]["prompt_cache_key"]
    assert [item for item in resumed[1]["input"] if item.get("encrypted_content")] == [OPAQUE]
