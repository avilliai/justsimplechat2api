import base64
import struct
import zlib

import httpx
import pytest

from app.accounts import AccountManager
from app.app import create_app
from app.media import (
    ExtractedMedia,
    MediaUploadError,
    MediaUploader,
    detect_media_type,
    extract_media_from_content,
    has_media,
)
from app.upstream import to_ui_message


def _sample_png() -> bytes:
    w, h = 4, 4
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_extract_media_and_magic_bytes():
    png = _sample_png()
    b64 = base64.b64encode(png).decode("ascii")

    assert detect_media_type(png, hint="application/octet-stream") == ("image/png", "png")
    assert detect_media_type(b"\xff\xd8\xff\xe0abc", hint="image/jpg") == ("image/jpeg", "jpg")
    assert detect_media_type(b"RIFFxxxxWEBP", hint="") == ("image/webp", "webp")
    assert detect_media_type(b"GIF89a...", hint="") == ("image/gif", "gif")
    assert detect_media_type(b"%PDF-1.7", hint="") == ("application/pdf", "pdf")

    content = [
        {"type": "text", "text": "compare these"},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        {"type": "input_image", "image_url": "https://example.com/pic.webp"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
        {"type": "file", "file": {"file_data": f"data:application/pdf;base64,{b64}", "filename": "doc.pdf"}},
    ]
    extracted = extract_media_from_content(content)
    assert len(extracted) == 4
    assert extracted[0].source_url.startswith("data:image/png;base64,")
    assert extracted[1].source_url == "https://example.com/pic.webp"
    assert extracted[2].media_type == "image/jpeg"
    assert extracted[3].filename == "doc.pdf"
    assert has_media([{"role": "user", "content": content}]) is True
    assert has_media([{"role": "user", "content": "plain text"}]) is False

    ui = to_ui_message(
        [{"role": "user", "content": content[:2]}],
        file_parts=[{"type": "file", "mediaType": "image/png", "url": "https://cdn.example/1.png", "name": "1.png"}],
    )
    assert ui["parts"][0]["type"] == "text"
    assert "compare these" in ui["parts"][0]["text"]
    assert "[image #1 attached]" in ui["parts"][0]["text"]
    assert ui["parts"][1] == {"type": "file", "mediaType": "image/png", "url": "https://cdn.example/1.png", "name": "1.png"}


@pytest.mark.asyncio
async def test_media_uploader_self_host_and_ssrf_and_fallback(monkeypatch):
    png = _sample_png()
    b64 = base64.b64encode(png).decode("ascii")
    up = MediaUploader()

    # SSRF guard blocks loopback / RFC1918 / metadata IPs
    for bad in ("https://127.0.0.1/a.png", "http://169.254.169.254/latest", "https://10.0.0.1/x.png"):
        with pytest.raises(MediaUploadError) as ei:
            await up.resolve_one(ExtractedMedia(source_url=bad))
        assert ei.value.status_code == 400

    # Self-hosted PUBLIC_BASE_URL serves via MediaStore and caches by SHA-256
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://proxy.example.com")
    part1 = await up.resolve_one(ExtractedMedia(source_url=f"data:image/png;base64,{b64}"))
    part2 = await up.resolve_one(ExtractedMedia(source_url=f"data:image/png;base64,{b64}"))
    assert part1["url"].startswith("https://proxy.example.com/media/")
    assert part1["url"] == part2["url"]  # SHA-256 deduplicated
    key = part1["url"].rsplit("/", 1)[-1]
    stored = up.store.get(key)
    assert stored == (png, "image/png")

    # Without PUBLIC_BASE_URL: upstream returns None (broken) -> falls back to envs -> quax
    monkeypatch.setenv("PUBLIC_BASE_URL", "")
    up2 = MediaUploader()
    calls = []

    async def fake_upstream(*args, **kwargs):
        calls.append("upstream")
        return None

    async def fake_envs(*args, **kwargs):
        calls.append("envs")
        return None

    async def fake_quax(*args, **kwargs):
        calls.append("quax")
        return "https://qu.ax/test123.png"

    monkeypatch.setattr(up2, "_upload_upstream", fake_upstream)
    monkeypatch.setattr(up2, "_upload_envs", fake_envs)
    monkeypatch.setattr(up2, "_upload_quax", fake_quax)

    part_fb = await up2.resolve_one(ExtractedMedia(source_url=f"data:image/png;base64,{b64}"), cookie_header="__client=1")
    assert calls == ["upstream", "envs", "quax"]
    assert part_fb["url"] == "https://qu.ax/test123.png"
    assert part_fb["mediaType"] == "image/png"


@pytest.mark.asyncio
async def test_chat_completions_multimodal_prefers_registered_and_serves_media(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ADMIN_KEY", "")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://self.example.com")

    app = create_app()
    manager = AccountManager(tmp_path / "accounts.json")
    manager.items = [
        {"id": "guest-1", "kind": "guest", "cookie": "guestId=g1", "enabled": True, "alive": True, "remaining": 5},
        {"id": "reg-1", "kind": "registered", "email": "u@example.com", "cookie": "__client=abc", "enabled": True, "alive": True, "remaining": 20},
    ]
    app.state.accounts = manager

    seen = {}

    async def fake_stream(account, messages, model):
        seen["account_id"] = account["id"]
        seen["messages"] = messages
        seen["model"] = model
        yield "Red square"

    monkeypatch.setattr("app.chat.stream", fake_stream)
    monkeypatch.setattr("app.admin.stream", fake_stream)

    png_b64 = base64.b64encode(_sample_png()).decode("ascii")
    data_url = f"data:image/png;base64,{png_b64}"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post(
            "/v1/chat/completions",
            json={
                "model": "google/gemini-3.5-flash-lite",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "What color?"},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
            },
        )
        assert r.status_code == 200
        assert r.json()["choices"][0]["message"]["content"] == "Red square"
        assert seen["account_id"] == "reg-1"  # preferred registered over guest

        # Test /admin/chat/test with image_data_url
        rt = await client.post(
            "/admin/chat/test",
            json={"model": "google/gemini-3.5-flash-lite", "prompt": "Look", "image_data_url": data_url},
        )
        assert rt.status_code == 200
        assert rt.json()["reply"] == "Red square"
        assert isinstance(seen["messages"][0]["content"], list)

        # Test /media/{key} route
        from app.media import uploader
        key = uploader.store.put(_sample_png(), "image/png", "png")
        rm = await client.get(f"/media/{key}")
        assert rm.status_code == 200
        assert rm.headers["content-type"] == "image/png"
        assert rm.content == _sample_png()
        assert (await client.get("/media/nonexistent.png")).status_code == 404
