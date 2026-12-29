"""Parallel private files and the opt-in inline fallback."""
import asyncio

import pytest

from codex_deepseek import image_transport
from codex_deepseek.image_provider import parse_image_config
from codex_deepseek.image_transport import ImageTransport, TransportPolicy, UploadOutcomeUnknown, encode_body
from test_image_transport import FakeFiles, part, payload, png

IMAGES = [part(png((shade, 20, 240))) for shade in range(8)]


class Files(FakeFiles):
    """Fails chosen uploads and records how many run together."""

    def __init__(self, broken=()):
        super().__init__()
        self.broken, self.running, self.peak = set(broken), 0, 0

    async def upload(self, key, data, mime, filename):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(.02)
            if data in self.broken:
                raise TimeoutError
            return await super().upload(key, data, mime, filename)
        finally:
            self.running -= 1


def transport(tmp_path, backend, **policy):
    return ImageTransport(tmp_path / "cache", lambda: "test-key-a", backend,
                          TransportPolicy(activate_above_bytes=1, verify_after_seconds=0, **policy))


def content(prepared):
    return prepared.payload["input"][0]["content"][1:]


async def test_files_run_in_parallel_within_the_limit_and_keep_order(tmp_path):
    backend = Files()
    async with transport(tmp_path, backend).prepare(payload(IMAGES)) as prepared:
        assert 1 < backend.peak <= image_transport.PARALLEL_FILE_OPERATIONS
        assert prepared.uploads == 8 and prepared.receipt()["inline_fallbacks"] == 0
        names = {fid: item.filename for fid, item in backend.files.items()}
        sent = {row[3]: row[1] for row in backend.uploaded}
        assert [sent[names[item["file_id"]]] for item in content(prepared)] == [png((shade, 20, 240)) for shade in range(8)]


async def test_one_failure_does_not_cancel_the_other_uploads(tmp_path):
    backend = Files([png((3, 20, 240))])
    selected = transport(tmp_path, backend)
    with pytest.raises(TimeoutError):
        async with selected.prepare(payload(IMAGES)):
            pass
    states = [row["state"] for row in (await selected.diagnostics())["assets"]]
    assert sorted(states) == ["ready"] * 7 + ["upload_unknown"]


async def test_opted_in_failure_sends_only_that_image_inline(tmp_path):
    backend = Files([png((3, 20, 240))])
    selected = transport(tmp_path, backend, inline_on_failure=True)
    for uploads in (7, 0):  # The unknown upload is never repeated, yet the thread keeps working.
        async with selected.prepare(payload(IMAGES)) as prepared:
            assert content(prepared)[3] == IMAGES[3]
            assert all("file_id" in item for index, item in enumerate(content(prepared)) if index != 3)
            assert prepared.body == encode_body(prepared.payload) and prepared.uploads == uploads
            receipt = prepared.receipt()
            assert receipt["inline_fallbacks"] == 1 and receipt["remaining_inline_images"] == 1
    assert len(backend.uploaded) == 7


async def test_nothing_usable_sends_the_original_body(tmp_path):
    selected = transport(tmp_path, Files([png((shade, 20, 240)) for shade in range(8)]), inline_on_failure=True)
    async with selected.prepare(payload(IMAGES)) as prepared:
        assert prepared.body == encode_body(payload(IMAGES)) and not prepared.manages_consumption


async def test_fallback_never_exceeds_an_explicit_wire_budget(tmp_path):
    budget = len(encode_body(payload(IMAGES))) - 200
    selected = transport(tmp_path, Files([png((shade, 20, 240)) for shade in range(8)]),
                         inline_on_failure=True, wire_budget_bytes=budget)
    with pytest.raises(TimeoutError):
        async with selected.prepare(payload(IMAGES)):
            pass
    with pytest.raises(UploadOutcomeUnknown):
        async with selected.prepare(payload(IMAGES)):
            pass


async def test_cancellation_is_not_a_fallback(tmp_path):
    selected = transport(tmp_path, Files(), inline_on_failure=True)

    async def use():
        async with selected.prepare(payload(IMAGES)):
            raise AssertionError("cancelled preparation must not send")
    task = asyncio.create_task(use())
    await asyncio.sleep(.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_configuration_is_explicit():
    base = {"schema_version": 1, "enabled": True, "native_outbound_policy": "default", "activate_above_bytes": 1}
    assert parse_image_config(base)["policy"].inline_on_failure is False
    assert parse_image_config({**base, "inline_on_failure": True})["policy"].inline_on_failure is True
    with pytest.raises(ValueError):
        parse_image_config({**base, "inline_on_failure": 1})


async def abandoned(tmp_path, now, **policy):
    """One call that started upstream and never produced an outcome."""
    backend = Files()
    selected = ImageTransport(tmp_path / "cache", lambda: "test-key-a", backend,
                              TransportPolicy(activate_above_bytes=1, **policy), clock=lambda: now[0])
    async with selected.prepare(payload(IMAGES[:2])) as prepared:
        await prepared.mark_upstream_started("abandoned-call")
    return selected, backend


async def test_unknown_call_protects_files_only_until_its_limit(tmp_path):
    now = [1_000_000.0]
    selected, backend = await abandoned(tmp_path, now, unknown_call_ttl_seconds=86400)
    now[0] += 86399
    assert (await selected.cleanup(all_unpinned=True))["pinned"] == 2 and not backend.deleted
    now[0] += 1
    result = await selected.cleanup()
    assert result["deleted"] == 2 and result["all_owned_files_deleted"] and not backend.files


async def test_unknown_call_stays_protected_by_default(tmp_path):
    now = [1_000_000.0]
    selected, backend = await abandoned(tmp_path, now)
    now[0] += 365 * 86400
    assert (await selected.cleanup(all_unpinned=True))["pinned"] == 2 and not backend.deleted


async def test_later_use_and_live_preparation_keep_protection(tmp_path):
    now = [1_000_000.0]
    selected, backend = await abandoned(tmp_path, now, unknown_call_ttl_seconds=86400)
    now[0] += 86000
    async with selected.prepare(payload(IMAGES[:1])):
        now[0] += 500  # One image was reused recently; the other has expired.
        result = await selected.cleanup()
        assert result["deleted"] == 1 and result["pinned"] == 1
        now[0] += 86400
        assert (await selected.cleanup())["pinned"] == 1 and len(backend.files) == 1


@pytest.mark.parametrize("value", [0, 3599, float("inf"), True, "86400"])
def test_unknown_call_limit_is_validated(value):
    with pytest.raises(ValueError):
        TransportPolicy(activate_above_bytes=1, unknown_call_ttl_seconds=value)
