import io
import os
import sys
from pathlib import Path

import httpx
import httpx2
import pytest
from google.genai import errors, types
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from engine import generation
from engine.generation import edit_image, generate_final_high_res, generate_image
from engine.models import GEMINI_API_VERSION, IMAGE_MODEL

JPEG_MAGIC_NUMBER = b"\xff\xd8"

requires_gemini_key = pytest.mark.skipif(
    not os.environ.get("GEMINI_API_KEY"),
    reason="GEMINI_API_KEY no está configurada",
)


@pytest.fixture(autouse=True)
def _reset_client_singleton(monkeypatch):
    """_call_model reuses a single module-level client across calls (issue
    #10) — without resetting it, whichever fake client the first test in
    the session installs would leak into every later test.
    """
    monkeypatch.setattr(generation, "_client", None)


class _FakeModels:
    def __init__(self, response=None, exception=None):
        self._response = response
        self._exception = exception

    def generate_content(self, **kwargs):
        if self._exception is not None:
            raise self._exception
        return self._response


class _FakeClient:
    def __init__(self, response=None, exception=None, **kwargs):
        self.models = _FakeModels(response=response, exception=exception)


def _fake_client_factory(response=None, exception=None):
    def factory(*args, **kwargs):
        return _FakeClient(response=response, exception=exception)

    return factory


def _response_with_finish_reason(finish_reason):
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                finish_reason=finish_reason, content=types.Content(parts=[])
            )
        ]
    )


@requires_gemini_key
def test_generate_image_saves_valid_jpeg():
    result = generate_image("a small red apple on a wooden table", "1:1")

    assert "image_id" in result
    path = Path(result["path"])
    assert path.exists()
    assert path.read_bytes()[:2] == JPEG_MAGIC_NUMBER


@requires_gemini_key
def test_edit_image_refines_an_existing_image():
    original = generate_image("a small red apple on a wooden table", "1:1")

    result = edit_image(
        "make the apple green, keep everything else the same", original["image_id"]
    )

    assert "image_id" in result
    assert result["image_id"] != original["image_id"]
    path = Path(result["path"])
    assert path.exists()
    assert path.read_bytes()[:2] == JPEG_MAGIC_NUMBER


def test_edit_image_reports_missing_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(generation, "IMAGES_DIR", tmp_path)

    result = edit_image("more autumnal", "img_does_not_exist")

    assert "error" in result


def test_edit_image_rejects_malformed_image_id(tmp_path, monkeypatch):
    """image_id flows straight from an LLM tool-call argument into a Path
    join with no format check -- a crafted value shaped like
    "../../../etc/passwd" could in principle escape IMAGES_DIR. Validate
    the format before ever touching the filesystem, distinct from the
    generic "no existe" 404 for a well-formed but absent image_id.
    """
    monkeypatch.setattr(generation, "IMAGES_DIR", tmp_path)

    result = edit_image("more autumnal", "../../../etc/passwd")

    assert "error" in result
    assert "inválido" in result["error"]


@requires_gemini_key
def test_generate_final_high_res_produces_a_new_image():
    draft = generate_image("a small red apple on a wooden table", "1:1")

    result = generate_final_high_res(draft["image_id"])

    assert "image_id" in result
    assert result["image_id"] != draft["image_id"]
    path = Path(result["path"])
    assert path.exists()
    assert path.read_bytes()[:2] == JPEG_MAGIC_NUMBER


def test_generate_final_high_res_reports_missing_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(generation, "IMAGES_DIR", tmp_path)

    result = generate_final_high_res("img_does_not_exist")

    assert "error" in result


def _response_with_inline_image(data: bytes, mime_type: str):
    part = types.Part(inline_data=types.Blob(data=data, mime_type=mime_type))
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                finish_reason=types.FinishReason.STOP,
                content=types.Content(parts=[part]),
            )
        ]
    )


def test_generate_image_normalizes_png_response_bytes_to_real_jpeg(
    tmp_path, monkeypatch
):
    """The model's reported mime_type is trusted but the file is always
    saved with a .jpg extension -- if the model ever returns PNG bytes,
    every downstream consumer that hardcodes .jpg/image/jpeg (split.py,
    preview.py, tv_deploy.py, telegram_bot.py) would silently mishandle
    it. Saving must normalize to a real JPEG regardless of what the model
    claims.
    """
    monkeypatch.setattr(generation, "IMAGES_DIR", tmp_path)
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), color="red").save(buffer, format="PNG")
    png_bytes = buffer.getvalue()
    response = _response_with_inline_image(png_bytes, "image/png")
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(response=response)
    )

    result = generate_image("a small red square", "1:1")

    assert result["mime_type"] == "image/jpeg"
    path = Path(result["path"])
    assert path.read_bytes()[:2] == JPEG_MAGIC_NUMBER
    with Image.open(path) as saved:
        assert saved.format == "JPEG"


def test_call_model_reuses_a_single_shared_client_across_calls(monkeypatch):
    """A fresh genai.Client was constructed on every single generation/edit
    call, relying on __del__/GC to close the underlying httpx connection
    pool. Not a proven leak at this app's call volume, but a shared,
    reusable client is the documented fix direction.
    """
    response = _response_with_finish_reason(types.FinishReason.OTHER)
    construction_count = {"n": 0}

    def _counting_factory(*args, **kwargs):
        construction_count["n"] += 1
        return _FakeClient(response=response)

    monkeypatch.setattr(generation.genai, "Client", _counting_factory)

    generate_image("un tema cualquiera", "1:1")
    generate_image("otro tema", "1:1")

    assert construction_count["n"] == 1


def test_generate_image_flags_policy_rejection(monkeypatch):
    response = _response_with_finish_reason(types.FinishReason.PROHIBITED_CONTENT)
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(response=response)
    )

    result = generate_image("un tema con derechos", "1:1")

    assert result == {
        "error": "El modelo rechazó la solicitud (política o derechos).",
        "policy_rejection": True,
    }


def test_generate_image_reports_generic_error_without_policy_flag(monkeypatch):
    response = _response_with_finish_reason(types.FinishReason.OTHER)
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(response=response)
    )

    result = generate_image("un tema cualquiera", "1:1")

    assert "error" in result
    assert "policy_rejection" not in result


def test_generate_image_catches_transient_api_error(monkeypatch):
    exception = errors.ServerError(
        503, {"message": "Service Unavailable", "status": "UNAVAILABLE"}
    )
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(exception=exception)
    )

    result = generate_image("un tema cualquiera", "1:1")

    assert "error" in result
    assert "policy_rejection" not in result


def test_generate_image_catches_network_connect_error(monkeypatch):
    """The SDK's own retry predicate (tenacity, configured via
    HttpRetryOptions) retries httpx.ConnectError/TimeoutException too, and
    re-raises the raw httpx exception once retries are exhausted — these
    are not genai.errors.ClientError/ServerError subclasses, so _call_model
    must catch them explicitly instead of letting them propagate crudo
    (§7.9 invariant)."""
    exception = httpx.ConnectError("connection refused")
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(exception=exception)
    )

    result = generate_image("un tema cualquiera", "1:1")

    assert "error" in result
    assert "policy_rejection" not in result


def test_generate_image_catches_network_timeout_error(monkeypatch):
    exception = httpx.TimeoutException("request timed out")
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(exception=exception)
    )

    result = generate_image("un tema cualquiera", "1:1")

    assert "error" in result
    assert "policy_rejection" not in result


@pytest.mark.parametrize(
    "exception",
    [
        httpx2.ConnectError("connection refused"),
        httpx2.TimeoutException("request timed out"),
    ],
)
def test_generate_image_catches_httpx2_network_errors(monkeypatch, exception):
    """google-genai 3.x uses httpx2 by default, whose exceptions are NOT
    subclasses of httpx's — they must be caught too (§7.9 invariant)."""
    monkeypatch.setattr(
        generation.genai, "Client", _fake_client_factory(exception=exception)
    )

    result = generate_image("un tema cualquiera", "1:1")

    assert "error" in result
    assert "policy_rejection" not in result


def test_client_pins_gemini_api_version():
    """genai 3.x defaults to v1; we pin it explicitly (engine.models) so a bump
    of the SDK never silently changes the endpoint used for the image model."""
    assert generation._RETRY_HTTP_OPTIONS.api_version == GEMINI_API_VERSION
    assert generation._MODEL_NAME == IMAGE_MODEL
