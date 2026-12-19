from types import SimpleNamespace

import pytest

from app.services.providers import gemini_image
from app.services.providers.base import ProviderError


def _response(*, parts=None, finish_reason=None, block_reason=None):
    candidate = SimpleNamespace(
        content=SimpleNamespace(parts=parts or []),
        finish_reason=SimpleNamespace(name=finish_reason) if finish_reason else None,
    )
    feedback = SimpleNamespace(
        block_reason=SimpleNamespace(name=block_reason) if block_reason else None
    )
    return SimpleNamespace(candidates=[candidate], prompt_feedback=feedback, response_id="r1")


@pytest.fixture
def fake_gemini(monkeypatch):
    holder = {}

    class FakeModels:
        def generate_content(self, **_kwargs):
            return holder["response"]

    class FakeClient:
        def __init__(self, **_kwargs):
            self.models = FakeModels()

    monkeypatch.setattr(gemini_image.genai, "Client", FakeClient)

    def run(response):
        holder["response"] = response
        return gemini_image.gemini_generate(
            api_key="k", prompt="p", aspect_ratio="1:1", model="m"
        )

    return run


def test_returns_image_bytes(fake_gemini):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=b"PNG"))
    result = fake_gemini(_response(parts=[part]))
    assert result.image_bytes == b"PNG"
    assert result.request_id == "r1"


@pytest.mark.parametrize("finish", ["SAFETY", "IMAGE_SAFETY", "PROHIBITED_CONTENT"])
def test_safety_finish_reason_is_content_policy(fake_gemini, finish):
    with pytest.raises(ProviderError) as exc_info:
        fake_gemini(_response(finish_reason=finish))
    assert exc_info.value.code == "CONTENT_POLICY"


def test_blocked_prompt_is_content_policy(fake_gemini):
    with pytest.raises(ProviderError) as exc_info:
        fake_gemini(_response(block_reason="SAFETY"))
    assert exc_info.value.code == "CONTENT_POLICY"


def test_no_image_without_block_is_empty_response(fake_gemini):
    with pytest.raises(ProviderError) as exc_info:
        fake_gemini(_response(finish_reason="STOP"))
    assert exc_info.value.code == "EMPTY_RESPONSE"
