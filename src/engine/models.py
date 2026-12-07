"""Single source of truth for Gemini model IDs and the API version.

Todos los modelos de este proyecto viven en el endpoint `v1` del Gemini
Developer API (verificado con `client.models.list()`). La versión se fija
explícitamente porque google-genai 3.x cambió el default de v1beta a v1: un
bump del SDK no debe cambiar de endpoint en silencio. IDs fijos (nunca
`*-latest`): los alias solo existen en v1beta y se re-apuntan sin aviso.
"""

from google import genai
from google.genai import types

GEMINI_API_VERSION = "v1"

AGENT_MODEL = "gemini-4-hydrogen"
JUDGE_MODEL = "gemini-4-hydrogen"
IMAGE_MODEL = "gemini-nano-banana-2.1"


def make_http_options(
    retry_options: types.HttpRetryOptions | None = None,
) -> types.HttpOptions:
    return types.HttpOptions(
        api_version=GEMINI_API_VERSION, retry_options=retry_options
    )


def make_client(retry_options: types.HttpRetryOptions | None = None) -> genai.Client:
    return genai.Client(http_options=make_http_options(retry_options))
