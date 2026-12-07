"""Eval script (dev-only, NOT a pytest test): checks the language of the
scene descriptions root_agent writes into tool calls (GitHub issue #38).

The user and the agent's replies are in Spanish, and the house art direction
in config/art_direction.toml is Spanish, so scene text passed to generate_*
tools should be Spanish too. After the gemini-4-hydrogen switch the agent
sometimes writes them in English (intermittent), so each case is repeated
RUNS_PER_CASE times.

Image-producing tools are stubbed through a before_tool_callback: the real
agent/instruction runs and decides the call, but no image is generated, so
the only cost is the agent turn plus one cheap judge call per scene.

Hits the real API, costs a little, and is non-deterministic — run manually
with `uv run python scripts/eval_scene_language.py [runs_per_case]`. Exits
non-zero if any scene text is judged not-Spanish.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "agents"))

from dotenv import load_dotenv  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402
from tu_arte_mi_arte.agent import root_agent  # noqa: E402

from engine.models import JUDGE_MODEL, make_client  # noqa: E402

load_dotenv()

EVALS_DIR = Path(__file__).resolve().parent.parent / "data" / "evals"
RUNS_PER_CASE = int(sys.argv[1]) if len(sys.argv) > 1 else 4

# tool name -> args that carry free-text scene/prompt content
SCENE_ARGS = {
    "generate_set_diptico": ("scene_43l", "scene_43r", "scene_50"),
    "generate_set_split": ("scene_wide", "scene_50"),
    "generate_image": ("theme",),
}

CASES = [
    {
        "name": "split",
        "message": (
            "Hazme un set en modo split: puertos pesqueros del Mediterráneo "
            "al amanecer, que el panorama continúe entre las dos verticales"
        ),
    },
    {
        "name": "diptico",
        "message": (
            "Hazme tres piezas de bicicletas vintage estacionadas tipo Santorini"
        ),
    },
    {
        "name": "diptico_otono",
        "message": "Quiero tres cuadros de un bosque de maples en otoño con niebla",
    },
]

LANGUAGE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "is_spanish": types.Schema(
            type=types.Type.BOOLEAN,
            description="true si el texto está escrito en español",
        ),
    },
    required=["is_spanish"],
)

LANGUAGE_JUDGE_PROMPT = (
    "¿En qué idioma está escrito el siguiente texto? Responde is_spanish=true "
    "solo si está escrito en español (ignora nombres propios y términos "
    "técnicos sueltos):\n\n{text}"
)


def _make_stubbed_agent(captured: list[dict]):
    def stub_tool(tool, args, _tool_context):  # noqa: ANN001
        if tool.name in SCENE_ARGS:
            captured.append({"tool": tool.name, "args": dict(args)})
            return {"error": "stubbed by eval_scene_language"}
        return None

    return root_agent.model_copy(update={"before_tool_callback": stub_tool})


async def _first_turn_scenes(message: str) -> list[dict]:
    captured: list[dict] = []
    agent = _make_stubbed_agent(captured)
    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="tu_arte_mi_arte", user_id="eval"
    )
    runner = Runner(
        app_name="tu_arte_mi_arte", agent=agent, session_service=session_service
    )
    async for _ in runner.run_async(
        user_id="eval",
        session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text=message)]),
    ):
        pass
    scenes = []
    for call in captured:
        for arg in SCENE_ARGS[call["tool"]]:
            value = call["args"].get(arg)
            if isinstance(value, str) and value.strip():
                scenes.append({"tool": call["tool"], "arg": arg, "text": value})
    return scenes


def judge_is_spanish(text: str) -> bool:
    client = make_client()
    response = client.models.generate_content(
        model=JUDGE_MODEL,
        contents=LANGUAGE_JUDGE_PROMPT.format(text=text),
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=LANGUAGE_SCHEMA,
        ),
    )
    if not response.text:
        raise RuntimeError("El juez no devolvió una respuesta de texto.")
    return bool(json.loads(response.text)["is_spanish"])


def main() -> int:
    results = []
    total = failures = no_call_runs = 0
    for case in CASES:
        for i in range(RUNS_PER_CASE):
            scenes = asyncio.run(_first_turn_scenes(case["message"]))
            if not scenes:
                no_call_runs += 1
                print(f"{case['name']} #{i + 1}: sin tool call (no evaluable)")
                results.append({"case": case["name"], "run": i + 1, "scenes": []})
                continue
            for scene in scenes:
                scene["is_spanish"] = judge_is_spanish(scene["text"])
                total += 1
                failures += not scene["is_spanish"]
            ok = all(s["is_spanish"] for s in scenes)
            print(f"{case['name']} #{i + 1}: {'OK' if ok else 'FALLA (inglés)'}")
            if not ok:
                for s in scenes:
                    if not s["is_spanish"]:
                        print(f"    {s['arg']}: {s['text'][:90]!r}")
            results.append({"case": case["name"], "run": i + 1, "scenes": scenes})

    print(
        f"\nescenas evaluadas={total} no-español={failures} "
        f"corridas sin tool call={no_call_runs}"
    )
    EVALS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = EVALS_DIR / "scene_language_eval.json"
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(f"resultados en {out_path}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
