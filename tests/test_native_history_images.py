"""Real CLI and gateway: photos shrink when recorded, and recorded history never changes."""
import base64
import json
import random
import struct
import zlib

from aiohttp import web
import pytest

from test_native_payload_retry import Provider, binary, configure, events, invoke, native_chain

WIDTH, HEIGHT = 900, 1200


def photo_png(*, transparent=False):
    """Smooth color with sensor-style noise: large as PNG, small as JPEG."""
    noise = random.Random(20261227)
    rows = bytearray()
    for y in range(HEIGHT):
        rows.append(0)
        for x in range(WIDTH):
            grain = noise.getrandbits(4)
            rows += bytes((x * 200 // WIDTH + grain, y * 200 // HEIGHT + grain, 90 + grain))
            if transparent:
                rows.append(255 if x or y else 254)

    def chunk(kind, data):
        return struct.pack("!I", len(data)) + kind + data + struct.pack("!I", zlib.crc32(kind + data))

    header = struct.pack("!2I5B", WIDTH, HEIGHT, 8, 6 if transparent else 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(rows), 1)) + chunk(b"IEND", b""))


def jpeg_size(raw):
    offset = 2
    while offset < len(raw):
        marker, length = raw[offset + 1], int.from_bytes(raw[offset + 2:offset + 4], "big")
        if marker in {0xC0, 0xC1, 0xC2}:
            height, width = struct.unpack("!2H", raw[offset + 5:offset + 9])
            return width, height
        offset += 2 + length
    raise AssertionError("JPEG has no frame header")


def image_urls(body):
    return [part["image_url"] for item in body["input"] for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") == "input_image"]


class Recorder(Provider):
    async def handle(self, request):
        self.calls.append(await request.json())
        return web.Response(text=events(), content_type="text/event-stream")


async def start(tmp_path, monkeypatch):
    binary()
    provider = Recorder()
    chain = await native_chain(tmp_path, provider, monkeypatch, image_config={"schema_version": 1, "enabled": False})
    work = tmp_path / "work"
    work.mkdir()
    return provider, chain, configure(tmp_path / "home", chain.port), work


@pytest.mark.asyncio
async def test_new_photo_is_recorded_as_jpeg_and_resume_never_rewrites_history(tmp_path, monkeypatch):
    provider, chain, home, work = await start(tmp_path, monkeypatch)
    try:
        png = photo_png()
        image = work / "photo.png"
        image.write_bytes(png)
        record = await invoke(home, chain.port, work, ephemeral=False, prompt="Reply FIXTURE_OK.", images=[image])
        assert record["exit_code"] == 0, record["stderr"][-2000:]
        [sent] = image_urls(provider.calls[-1])
        assert sent.startswith("data:image/jpeg;base64,")
        jpeg = base64.b64decode(sent.split(",", 1)[1], validate=True)
        assert len(jpeg) <= len(png) / 2 and jpeg_size(jpeg) == (WIDTH, HEIGHT)
        assert image.read_bytes() == png

        record = await invoke(home, chain.port, work, resume=True, ephemeral=False)
        assert record["exit_code"] == 0, record["stderr"][-2000:]
        assert image_urls(provider.calls[-1]) == [sent]

        # A session written by an earlier release still holds the lossless original.
        legacy = "data:image/png;base64," + base64.b64encode(png).decode()
        [rollout] = (home / "sessions").rglob("rollout-*.jsonl")
        text = rollout.read_text("utf-8")
        assert json.dumps(sent)[1:-1] in text
        rollout.write_bytes(text.replace(sent, legacy).encode())
        record = await invoke(home, chain.port, work, resume=True, ephemeral=False)
        assert record["exit_code"] == 0, record["stderr"][-2000:]
        assert image_urls(provider.calls[-1]) == [legacy]
    finally:
        await chain.close()


@pytest.mark.asyncio
async def test_transparent_photo_keeps_its_exact_bytes(tmp_path, monkeypatch):
    provider, chain, home, work = await start(tmp_path, monkeypatch)
    try:
        png = photo_png(transparent=True)
        image = work / "transparent.png"
        image.write_bytes(png)
        record = await invoke(home, chain.port, work, prompt="Reply FIXTURE_OK.", images=[image])
        assert record["exit_code"] == 0, record["stderr"][-2000:]
        assert image_urls(provider.calls[-1]) == ["data:image/png;base64," + base64.b64encode(png).decode()]
    finally:
        await chain.close()
