"""Transparent images sent to the chat model (llm.py _prepare_image_b64 /
_apply_image_cap / _transform_messages_for_vllm).

The model can't see alpha and the backend drops it without compositing, so
transparent pixels must be flattened onto white (never convert("RGB"), which
exposes the hidden RGB) and a text note must accompany the image."""

import base64
import io

import pytest
from PIL import Image

from src.nixclaw_agent import llm as llm_module
from src.nixclaw_agent.config import VllmConfig
from src.nixclaw_agent.llm import LLMClient, VLLMClient, _apply_image_cap


def _b64(im: Image.Image) -> str:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _hidden_green_rgba(size: int) -> str:
    """Red square whose left half is transparent with green hidden underneath."""
    im = Image.new("RGBA", (size, size), (255, 0, 0, 255))
    im.paste(Image.new("RGBA", (size // 2, size), (0, 255, 0, 0)), (0, 0))
    return _b64(im)


def _decode(b64: str) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(b64)))


def _vllm_client() -> VLLMClient:
    return VLLMClient(VllmConfig())


@pytest.mark.parametrize("cap,size", [(None, 64), (512, 64), (32, 64)],
                         ids=["no-cap", "under-cap", "over-cap"])
def test_transparent_pixels_flattened_white_with_note(cap, size):
    msgs = [{"role": "user", "content": "what's this?", "images": [_hidden_green_rgba(size)]}]
    out = _apply_image_cap(msgs, cap)

    img = _decode(out[0]["images"][0])
    assert img.mode == "RGB"
    assert img.getpixel((1, 1)) == (255, 255, 255)  # formerly transparent: white, not green
    assert img.getpixel((img.width - 2, 1)) == (255, 0, 0)
    if cap is not None and size > cap:
        assert max(img.size) == cap
    assert out[0]["image_alpha"] == [pytest.approx(0.5)]
    assert "image_alpha" not in msgs[0]  # original untouched

    parts = _vllm_client()._transform_messages_for_vllm(out)[0]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "text"]
    assert "alpha channel" in parts[2]["text"]
    assert "50% of pixels" in parts[2]["text"]


def test_opaque_rgba_gets_no_note_and_is_unchanged_under_cap():
    b64 = _b64(Image.new("RGBA", (16, 16), (1, 2, 3, 255)))
    out = _apply_image_cap([{"role": "user", "content": "x", "images": [b64]}], None)
    assert out[0]["images"] == [b64]
    assert "image_alpha" not in out[0]
    parts = _vllm_client()._transform_messages_for_vllm(out)[0]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url"]


def test_palette_with_transparency_flattened():
    im = Image.new("P", (10, 10), 0)
    im.putpalette([0, 255, 0] + [255, 0, 0] * 255)
    im.paste(1, (5, 0, 10, 10))
    im.info["transparency"] = 0
    out = _apply_image_cap([{"role": "user", "content": "x", "images": [_b64(im)]}], None)
    img = _decode(out[0]["images"][0])
    assert img.convert("RGB").getpixel((0, 0)) == (255, 255, 255)
    assert out[0]["image_alpha"] == [pytest.approx(0.5)]


def test_undecodable_image_passed_through():
    out = _apply_image_cap([{"role": "user", "content": "x", "images": ["Zm9v"]}], 512)
    assert out[0]["images"] == ["Zm9v"]
    assert "image_alpha" not in out[0]


@pytest.mark.asyncio
async def test_ollama_path_flattens_and_appends_note(monkeypatch):
    sent = {}

    class _FakeOllama:
        def chat(self, **kwargs):
            sent.update(kwargs)
            return {"message": {"content": "ok"}}

    client = LLMClient.__new__(LLMClient)
    client.model = "m"
    client.options = {}
    client._client = _FakeOllama()
    msgs = [{"role": "user", "content": "what's this?", "images": [_hidden_green_rgba(32)]}]
    text, _ = await client.chat(msgs, [])

    assert text == "ok"
    msg = sent["messages"][0]
    assert "image_alpha" not in msg
    assert msg["content"].startswith("what's this?")
    assert "alpha channel" in msg["content"]
    assert _decode(msg["images"][0]).getpixel((1, 1)) == (255, 255, 255)
