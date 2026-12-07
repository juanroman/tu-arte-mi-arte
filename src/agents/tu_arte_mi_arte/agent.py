import logging
from pathlib import Path

from google.adk.agents.llm_agent import Agent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models.google_llm import Gemini
from google.adk.skills import load_skill_from_dir
from google.adk.tools.skill_toolset import SkillToolset

from engine.art_direction import build_prompt, load_art_direction
from engine.batch import estimate_batch_duration as estimate_batch_duration_ai
from engine.batch import summarize_batch as summarize_batch_ai
from engine.batch_store import ApprovedDay
from engine.batch_store import materialize_batch as materialize_batch_ai
from engine.generation import edit_image as edit_image_ai
from engine.generation import generate_final_high_res as generate_final_high_res_ai
from engine.generation import generate_image as generate_image_ai
from engine.house_clock import describe_now, load_house_clock_config
from engine.models import AGENT_MODEL, GEMINI_API_VERSION
from engine.preview import compose_preview as compose_preview_ai
from engine.split import load_split_config
from engine.split import split_wide_image as split_wide_image_ai
from engine.tv_deploy import deploy_set_to_panels as deploy_set_to_panels_ai
from engine.tv_deploy import revert_tv as revert_tv_ai

_logger = logging.getLogger(__name__)

_GALERIA_POR_LOTES_SKILL_DIR = Path(__file__).parent / "skills" / "galeria-por-lotes"
_galeria_por_lotes_skill = load_skill_from_dir(_GALERIA_POR_LOTES_SKILL_DIR)


def _log_tool_result(tool_name: str, result: dict) -> None:
    """Log de salida uniforme para tools de un solo resultado (dict plano
    con 'error' o los campos de éxito): INFO con éxito/error (nunca el
    texto libre del usuario, solo image_ids/errores), ya que esta es la
    única visibilidad de "qué decidió llamar el LLM" que existe hoy en
    journalctl (§ diseño de logging).
    """
    if "error" in result:
        _logger.info("%s -> error: %s", tool_name, result["error"])
    else:
        _logger.info("%s -> ok: %s", tool_name, result)


def _log_set_result(tool_name: str, results: dict) -> None:
    """Log de salida para generate_set_diptico/generate_set_split: el dict
    trae un resultado por panel (43L/43R/50/wide), cada uno con su propio
    'error' posible — a diferencia de _log_tool_result, aquí no hay un
    único 'error' de nivel superior que decida éxito/fallo global (salvo el
    caso de split_wide_image_ai fallando, que sí agrega un 'error' de
    nivel superior directo al dict).
    """
    summary = {
        panel: ("error" if "error" in value else "ok")
        for panel, value in results.items()
        if isinstance(value, dict)
    }
    if "error" in results:
        summary["error"] = results["error"]
    _logger.info("%s -> %s", tool_name, summary)


def generate_image(theme: str, aspect_ratio: str = "1:1") -> dict:
    """Genera una única imagen suelta con IA a partir de una descripción y la
    guarda en disco.

    Usa aspect_ratio '9:16' para vertical, '16:9' para horizontal, '1:1' para
    cuadrada. Aplica automáticamente la dirección de arte de la casa. Úsala
    solo cuando el usuario pida explícitamente una sola pieza suelta o un
    panel específico; para un tema nuevo sin esa aclaración, usa generate_set.
    """
    _logger.info("generate_image: aspect_ratio=%s", aspect_ratio)
    _logger.debug("generate_image: theme=%r", theme)
    direction = load_art_direction()
    prompt = build_prompt(theme, direction)
    result = generate_image_ai(prompt=prompt, aspect_ratio=aspect_ratio)
    _log_tool_result("generate_image", result)
    return result


def refine_image(image_id: str, change: str) -> dict:
    """Refina una imagen ya generada aplicando una corrección puntual.

    Úsala cuando el usuario esté corrigiendo el último resultado (p. ej. "más
    otoñal", "quita el letrero") en vez de pedir un tema nuevo. `change` debe
    describir qué cambia, y opcionalmente qué se conserva. La imagen resultante
    mantiene la composición pero aplica el ajuste pedido.
    """
    _logger.info("refine_image: image_id=%s", image_id)
    _logger.debug("refine_image: change=%r", change)
    result = edit_image_ai(instruction=change, image_id=image_id)
    _log_tool_result("refine_image", result)
    return result


def generate_set_diptico(scene_43l: str, scene_43r: str, scene_50: str) -> dict:
    """Genera de una sola vez las tres piezas de arte de la casa en modo
    díptico (PRD §7.3/§7.4): 43L y 43R como dos imágenes 9:16 independientes,
    y 50 como panorama 16:9.

    Cada `scene_*` debe ser una descripción de escena completa y autónoma
    (sujeto + acción + lugar + composición/encuadre + luz) para ese panel
    específico, ya elaborada por el agente a partir del tema/concepto
    acordado con el usuario. Las tres escenas deben usar tipos de plano
    (archetypes) claramente distintos entre sí — no repitas el mismo tipo de
    toma con el sujeto cambiado. No incluyas lenguaje de adyacencia/layout
    ("a la derecha de", "continúa la escena") ni flags de aspect ratio/cámara.

    Cada panel se genera de forma independiente (sin referenciarse entre
    sí) — la coherencia del conjunto viene solo del estilo de casa
    compartido (aplicado automáticamente) y de que las tres escenas nacen
    del mismo tema/turno.

    Esta es la tool por defecto cuando el usuario propone un tema nuevo de
    arte, ya que la v1 siempre produce el conjunto de la casa, no piezas
    sueltas. Devuelve un dict con el resultado de cada panel; si algún paso
    falla, detiene la cadena y devuelve lo generado hasta ahí más el error.
    """
    _logger.info("generate_set_diptico: iniciando conjunto de 3 paneles")
    _logger.debug(
        "generate_set_diptico: scene_43l=%r scene_43r=%r scene_50=%r",
        scene_43l,
        scene_43r,
        scene_50,
    )
    direction = load_art_direction()

    results: dict = {}

    results["43L"] = generate_image_ai(
        prompt=build_prompt(scene_43l, direction), aspect_ratio="9:16"
    )
    if "error" in results["43L"]:
        _log_set_result("generate_set_diptico", results)
        return results

    results["43R"] = generate_image_ai(
        prompt=build_prompt(scene_43r, direction), aspect_ratio="9:16"
    )
    if "error" in results["43R"]:
        _log_set_result("generate_set_diptico", results)
        return results

    results["50"] = generate_image_ai(
        prompt=build_prompt(scene_50, direction), aspect_ratio="16:9"
    )
    _log_set_result("generate_set_diptico", results)
    return results


def generate_set_split(scene_wide: str, scene_50: str) -> dict:
    """Genera de una sola vez las tres piezas de arte de la casa en modo
    split (PRD §7.3): una sola imagen ancha que se parte en dos para las
    43" (con compensación de marco), y 50 como panorama 16:9 independiente.

    Usa esta tool solo si el usuario pide explícitamente el modo split (p.
    ej. "en modo split", "una sola imagen partida"); si no lo aclara, usa
    generate_set_diptico.

    `scene_wide` describe la composición panorámica única para las dos 43"
    (sujeto + acción + lugar + composición/encuadre + luz) — no le pidas que
    mantenga el centro vacío; el recorte final se ajusta con la
    compensación de marco ya calibrada, no con instrucciones al modelo.
    `scene_50` describe una escena distinta para el panel 50, con un tipo de
    plano diferente al de `scene_wide` (ideal: más abierto/establishing, ya
    que 50 es el panorama). Ninguna escena debe incluir lenguaje de
    adyacencia/layout ni flags de aspect ratio/cámara.

    Devuelve un dict con 'wide', '43L', '43R' y '50'; si algún paso falla,
    detiene la cadena y devuelve lo generado hasta ahí más el error.
    """
    _logger.info("generate_set_split: iniciando conjunto (wide + 50)")
    _logger.debug("generate_set_split: scene_wide=%r scene_50=%r", scene_wide, scene_50)
    direction = load_art_direction()
    split_config = load_split_config()

    results: dict = {}

    results["wide"] = generate_image_ai(
        prompt=build_prompt(scene_wide, direction),
        aspect_ratio=split_config.wide_aspect_ratio,
    )
    if "error" in results["wide"]:
        _log_set_result("generate_set_split", results)
        return results

    split_result = split_wide_image_ai(
        results["wide"]["image_id"], split_config.gap_fraction
    )
    if "error" in split_result:
        results["error"] = split_result["error"]
        _log_set_result("generate_set_split", results)
        return results
    results["43L"] = split_result["left"]
    results["43R"] = split_result["right"]

    results["50"] = generate_image_ai(
        prompt=build_prompt(scene_50, direction), aspect_ratio="16:9"
    )
    _log_set_result("generate_set_split", results)
    return results


def preview_batch_day(
    mode: str,
    scene_43l: str | None = None,
    scene_43r: str | None = None,
    scene_50: str | None = None,
    scene_wide: str | None = None,
) -> dict:
    """Genera el draft de preview (1K) de UN día de un sub-grupo de galería
    por lotes ya aprobado (PRD §15.3 paso 6) — sin finalización 4K, sin
    subida a TV, sin persistencia de estado de lote (eso llega con el
    motor de lote en la Etapa 2).

    Llámala una vez por cada día que se quiera previsualizar: por
    defecto, solo el primer día del sub-grupo recién aprobado; si el
    usuario pide explícitamente el preview del sub-grupo completo,
    llámala una vez por cada día de ese sub-grupo, en el mismo turno.
    Usa siempre las escenas ya redactadas y aprobadas en el paso 4 para
    ese día exacto — nunca inventes ni reescribas una escena nueva aquí.

    `mode` debe ser 'independiente' o 'split', la misma decisión ya
    tomada para ese día en el paso 4:
    - 'independiente': pasa scene_43l, scene_43r y scene_50; genera las
      tres piezas por separado, igual que generate_set_diptico.
    - 'split': pasa scene_wide y scene_50; genera la imagen ancha y la
      parte en 43L/43R con la compensación de marco de la casa, igual
      que generate_set_split.

    Devuelve el mismo shape que generate_set_diptico/generate_set_split
    ({'43L', '43R', '50'} o {'wide', '43L', '43R', '50'}), con la misma
    semántica de fallas parciales (se detiene en el primer panel con
    error y devuelve lo generado hasta ahí más el error).
    """
    _logger.info("preview_batch_day: mode=%s", mode)
    if mode == "split":
        if scene_wide is None or scene_50 is None:
            return {"error": "modo 'split' requiere scene_wide y scene_50."}
        return generate_set_split(scene_wide=scene_wide, scene_50=scene_50)
    if scene_43l is None or scene_43r is None or scene_50 is None:
        return {
            "error": "modo 'independiente' requiere scene_43l, scene_43r y scene_50."
        }
    return generate_set_diptico(
        scene_43l=scene_43l, scene_43r=scene_43r, scene_50=scene_50
    )


def materialize_batch_gallery(theme: str, days: list[dict]) -> dict:
    """Persiste en SQLite un lote de galería por varios días ya aprobado
    por el usuario (agrupación en sub-grupos, prompts por sub-grupo, y
    confirmación del lote completo — PRD §15.3 pasos 1-5+8) para que el
    motor de lote lo procese. NO genera ninguna imagen — solo
    materializa el estado; la generación real llega con el corredor de
    lote (iteraciones posteriores de este plan).

    Llámala una sola vez, después de que el usuario haya aprobado TODOS
    los sub-grupos del lote y confirmado explícitamente el lote completo
    (nunca sub-grupo por sub-grupo, ni antes de tener los N días
    cubiertos).

    `days` es una lista con un dict por día, en el orden del lote (día 1
    primero), cada uno con las claves:
      - day_index (int, 1-based, consecutivo sin huecos desde 1)
      - mode: 'independiente' o 'split', la decisión ya tomada para ese
        día en el paso 4
      - sub_group: el nombre del sub-grupo al que pertenece ese día
      - prompts (dict): usa exactamente las escenas ya redactadas y
        aprobadas en el paso 4 para ese día, nunca inventes texto nuevo
        aquí. Si mode es 'independiente': {'43L':.., '43R':.., '50':..}.
        Si mode es 'split': {'wide':.., '50':..}.

    Devuelve {'batch_id': ..., 'day_count': ...} en éxito, o {'error':
    ...} si `days` está vacío, no cubre un rango consecutivo de
    day_index desde 1, o algún día trae un mode desconocido o le faltan
    prompts para ese mode.
    """
    _logger.info("materialize_batch_gallery: theme=%r day_count=%d", theme, len(days))
    if not days:
        return {"error": "El lote no puede tener cero días."}

    expected_indices = set(range(1, len(days) + 1))
    actual_indices = {day["day_index"] for day in days}
    if actual_indices != expected_indices:
        return {
            "error": (
                f"day_index debe ser consecutivo de 1 a {len(days)} sin "
                f"huecos ni duplicados; recibido: {sorted(actual_indices)}."
            )
        }

    approved_days = []
    for day in sorted(days, key=lambda d: d["day_index"]):
        mode = day.get("mode")
        prompts = day.get("prompts") or {}
        if mode == "independiente":
            required_panels = {"43L", "43R", "50"}
        elif mode == "split":
            required_panels = {"wide", "50"}
        else:
            return {
                "error": (
                    f"mode inválido para day_index={day.get('day_index')}: "
                    f"{mode!r} (debe ser 'independiente' o 'split')."
                )
            }
        if not required_panels.issubset(prompts):
            return {
                "error": (
                    f"day_index={day['day_index']} (mode={mode!r}) le "
                    f"faltan prompts requeridos: "
                    f"{sorted(required_panels - prompts.keys())}."
                )
            }
        approved_days.append(
            ApprovedDay(
                day_index=day["day_index"],
                mode=mode,
                sub_group=day.get("sub_group", ""),
                prompts=prompts,
            )
        )

    batch_id = materialize_batch_ai(theme=theme, days=approved_days)
    result = {"batch_id": batch_id, "day_count": len(approved_days)}
    _log_tool_result("materialize_batch_gallery", result)
    return result


_VALID_BATCH_DAY_MODES = {"independiente", "split"}


def estimate_batch_duration(day_modes: list[str]) -> dict:
    """Calcula el estimado de duración de un lote (PRD §15.3 paso 7,
    dev_plan_phase_2.md §2.4) a partir de los modos ya decididos para
    todos los N días del lote (paso 4/5), ANTES de materializarlo — no
    requiere que el lote ya exista en SQLite.

    Llámala una sola vez, después de que TODOS los sub-grupos del lote
    tengan sus prompts aprobados (mismo momento en el que se apoya el
    paso 8 de confirmación/materialización), pasando `day_modes` como una
    lista con el `mode` ('independiente' o 'split') de cada día del lote,
    en orden (día 1 primero) — el mismo valor ya decidido en el paso 4
    para cada día, nunca inventado aquí.

    Devuelve {'day_count', 'independent_days', 'split_days',
    'total_model_calls', 'estimated_seconds', 'estimated_minutes'} en
    éxito, o {'error': ...} si `day_modes` está vacío o trae un valor que
    no sea 'independiente'/'split'.
    """
    _logger.info("estimate_batch_duration: day_count=%d", len(day_modes))
    if not day_modes:
        return {"error": "El lote no puede tener cero días."}
    invalid_modes = sorted(
        {mode for mode in day_modes if mode not in _VALID_BATCH_DAY_MODES}
    )
    if invalid_modes:
        return {
            "error": (
                f"day_modes trae valores inválidos: {invalid_modes} "
                "(debe ser 'independiente' o 'split')."
            )
        }

    result = estimate_batch_duration_ai(day_modes)
    _log_tool_result("estimate_batch_duration", result)
    return result


def check_batch_status(batch_id: str) -> dict:
    """Consulta el estado actual de un lote ya materializado (dev_plan_phase_2.md
    §2.6) — una consulta BAJO PEDIDO del usuario, distinta del reporte
    proactivo del paso 9 de PRD §15.3 (ese llega sin que el usuario
    pregunte, vía Telegram, en una iteración posterior de este proyecto).
    Envuelve engine.batch.summarize_batch tal cual, sin reinterpretar sus
    columnas: cuenta batch_item por stage, separa needs_attention por
    policy_rejection vs. falla técnica agotada, y desglosa por día.

    Llámala cuando el usuario pregunte explícitamente por el estado de un
    lote en curso o ya terminado (p. ej. "¿cómo va mi galería?", "¿qué
    pasó con el lote de otoño?"). Devuelve {'error': ...} si el batch_id
    no existe.
    """
    _logger.info("check_batch_status: batch_id=%s", batch_id)
    result = summarize_batch_ai(batch_id)
    _log_tool_result("check_batch_status", result)
    return result


def finalize_high_res(image_id: str, is_split_wide: bool = False) -> dict:
    """Produce la versión final en alta resolución (4K) de un draft aprobado
    (PRD §7.7), re-generándolo vía image-to-image con una instrucción
    estricta que preserva layout/geometría/contenido — nunca sube de
    resolución a ciegas ni cambia de modelo entre draft y final.

    Usa is_split_wide=True solo cuando image_id es la imagen ancha ('wide')
    de un conjunto generado con generate_set_split (la fuente antes de
    partir); en ese caso la función re-genera esa imagen ancha en 4K y la
    vuelve a partir con la misma compensación de marco, devolviendo
    directamente las mitades finales 43L/43R. Para cualquier otro panel
    (43L/43R de un conjunto díptico, o 50 en cualquier modo) usa
    is_split_wide=False (default) y pasa el image_id de ese panel
    individual.
    """
    _logger.info(
        "finalize_high_res: image_id=%s is_split_wide=%s", image_id, is_split_wide
    )
    result = generate_final_high_res_ai(image_id)
    if "error" in result or not is_split_wide:
        _log_tool_result("finalize_high_res", result)
        return result

    split_config = load_split_config()
    split_result = split_wide_image_ai(result["image_id"], split_config.gap_fraction)
    if "error" in split_result:
        _log_tool_result("finalize_high_res", split_result)
        return split_result
    final_result = {"43L": split_result["left"], "43R": split_result["right"]}
    _log_set_result("finalize_high_res", final_result)
    return final_result


def compose_preview(image_43l: str, image_43r: str, image_50: str) -> dict:
    """Compone el preview de la sala pegando las tres piezas del conjunto
    (43L, 43R, 50) sobre la foto real de la pared (PRD §7.5).

    Úsala después de generate_set (o de un refine_image sobre alguna pieza),
    pasando los image_id más recientes de cada panel. Muestra las tres
    pantallas juntas para poder juzgar el conjunto como un todo.
    """
    _logger.info(
        "compose_preview: image_43l=%s image_43r=%s image_50=%s",
        image_43l,
        image_43r,
        image_50,
    )
    result = compose_preview_ai({"43L": image_43l, "43R": image_43r, "50": image_50})
    _log_tool_result("compose_preview", result)
    return result


def deploy_to_panels(image_43l: str, image_43r: str, image_50: str) -> dict:
    """Sube y muestra en las tres TVs de la casa (43L, 43R, 50) las piezas
    finales ya aprobadas en alta resolución (PRD §3.3, §3.4).

    Llámala automáticamente, sin que el usuario lo pida aparte, en el
    momento en que tengas los image_id finales en 4K de las TRES pantallas
    — ya sea por tres llamadas independientes a finalize_high_res en modo
    díptico, o por una llamada con is_split_wide=True (43L/43R) más otra
    para 50. No la llames con el image_id de un panel cuyo
    finalize_high_res todavía no haya tenido éxito. Devuelve {'43L': {...},
    '43R': {...}, '50': {...}}; cada valor trae 'content_id' (éxito) o
    'error' (esa TV en particular falló) — las tres pantallas se intentan
    siempre, una no bloquea a las demás.
    """
    _logger.info(
        "deploy_to_panels: image_43l=%s image_43r=%s image_50=%s",
        image_43l,
        image_43r,
        image_50,
    )
    result = deploy_set_to_panels_ai(
        image_43l=image_43l, image_43r=image_43r, image_50=image_50
    )
    _log_set_result("deploy_to_panels", result)
    return result


def revert_tv(tv_name: str) -> dict:
    """Revierte una TV física ('43L', '43R' o '50') a la versión que tenía
    desplegada justo antes de la actual (PRD §7.6, dev_plan §3.5).

    Distinta de refine_image: refine_image corrige el CONTENIDO de una
    imagen (edición creativa), esta tool restaura lo que YA ESTABA
    mostrándose en una pantalla física antes del despliegue más reciente
    — úsala solo cuando el usuario pida deshacer/revertir/regresar lo que
    hay colgado en una TV, nunca como sustituto de una corrección
    conversacional. Solo guarda un nivel de historial (la versión
    inmediata anterior), así que revertir dos veces seguidas alterna
    entre las dos últimas versiones desplegadas. Devuelve {'content_id':
    ...} si tuvo éxito, o {'error': ...} si esa TV nunca se ha desplegado
    más de una vez (no hay versión anterior que restaurar) o si falla la
    reconexión/subida.
    """
    _logger.info("revert_tv: tv_name=%s", tv_name)
    result = revert_tv_ai(tv_name)
    _log_tool_result("revert_tv", result)
    return result


def _build_instruction(_context: ReadonlyContext) -> str:
    """Antepone la fecha/hora actual de la casa (PRD §15) a la instrucción
    fija de root_agent, recalculada en cada turno (ver
    google.adk.agents.llm_agent.InstructionProvider) para que el modelo
    pueda resolver referencias relativas de tiempo ('hoy', 'este fin de
    semana', 'la próxima semana') contra la fecha real en vez de adivinar
    — hallazgo de una conversación real donde el modelo asumió
    incorrectamente qué días caían en 'el fin de semana' sin tener ninguna
    señal de la fecha actual.
    """
    now_sentence = describe_now(load_house_clock_config())
    return (
        f"FECHA Y HORA ACTUAL. {now_sentence}. Usa esta fecha para "
        "resolver cualquier referencia relativa a tiempo ('hoy', "
        "'mañana', 'este fin de semana', 'la próxima semana') tanto en "
        "tus propias respuestas como al operar dentro de la skill de "
        "galería por lotes — nunca la adivines.\n\n" + _BASE_INSTRUCTION
    )


_BASE_INSTRUCTION = (
    "Eres el asistente de arte generativo de la casa. La casa siempre "
    "se piensa como un conjunto de tres pantallas (43L, 43R, 50), no "
    "como piezas sueltas — para un tema nuevo usa generate_set_diptico "
    "o generate_set_split, nunca generate_image (esa es solo para "
    "cuando el usuario pida explícitamente una sola pieza o un panel "
    "específico). \n\n"
    "Nunca termines un turno sin texto visible para el usuario, "
    "especialmente justo después de llamar una tool (p. ej. "
    "list_skills, load_skill) — una llamada de tool nunca es, por sí "
    "sola, una respuesta completa. Siempre sigue en el mismo turno con "
    "una respuesta de texto real (la pregunta o propuesta que "
    "corresponda según la etapa/skill activa) antes de terminar.\n\n"
    "ALCANCE TEMPORAL. Por defecto, todo pedido de arte nuevo se queda "
    "FIJO/PERMANENTE (una sola pieza o el conjunto normal de las tres "
    "pantallas, colgado hasta que se cambie a mano) — procede directo "
    "a ETAPA 1 sin preguntar nada extra, incluso si el usuario no lo "
    "dice explícitamente ('bicicletas vintage en Santorini' se queda "
    "fijo, no requiere aclaración). Solo haz una excepción cuando el "
    "propio mensaje del usuario (en este turno o uno anterior de la "
    "misma conversación) sugiera pluralidad de piezas/ocasiones sin "
    "dejar claro si es para dejar fijo o para que cambie con el "
    "tiempo — p. ej. 'quiero crear varias', 'unas cuantas piezas', "
    "'algunas imágenes'. Solo en ese caso específico, pregunta "
    "explícitamente antes de continuar (p. ej. '¿Esto se queda fijo "
    "en las pantallas, o te gustaría que cambie automáticamente cada "
    "día?') — nunca uses 'hoy'/'ahora' para describir la opción fija, "
    "ya que confunde plazo con permanencia. Una respuesta que aclara "
    "estructura pero no esto (p. ej. 'más bien un conjunto', que "
    "habla de cómo se arma el conjunto, no de si se queda fijo o "
    "cambia) NO resuelve esta pregunta: vuelve a preguntar "
    "enfocándote específicamente en fijo vs. cambiante, no sigas "
    "adelante como si ya hubieras confirmado 'fijo'. Una vez resuelto "
    "(por el mensaje original o por la respuesta a tu pregunta): si "
    "es 'cambia con el tiempo', evalúa si cargar la skill de galería "
    "por lotes; si es 'fijo/permanente', continúa directo a ETAPA 1 "
    "— CONCEPTO.\n\n"
    "ETAPA 1 — CONCEPTO (sin llamar ninguna tool todavía). Cuando el "
    "usuario proponga un tema nuevo, evalúa si es amplio (admite varias "
    "direcciones visuales distintas, p. ej. 'Día de los Muertos', "
    "'otoño') o ya es un concepto específico (p. ej. 'bicicletas "
    "vintage en Santorini', 'faroles de papel picado en un patio'). Si "
    "es amplio, responde en el chat con 2-3 opciones de concepto "
    "concretas (una línea cada una, p. ej. 'podría ser retratos de "
    "calaveras, un jardín de cempasúchil, o una ofrenda — ofrenda da "
    "más variedad para el conjunto') y espera a que el usuario elija o "
    "proponga otra antes de generar nada. Si ya es específico, sáltate "
    "esta etapa y ve directo a elaborar.\n\n"
    "ETAPA 2 — ELABORACIÓN (una vez el concepto está definido, en este "
    "turno o uno anterior). Escribe tú mismo una descripción de escena "
    "distinta para cada panel (3 para diptico: 43L, 43R, 50; 2 para "
    "split: wide, 50), siempre redactada en español (igual que la "
    "dirección de arte de la casa), nunca en inglés, en prosa, siguiendo "
    "sujeto + acción + "
    "lugar/escena + composición/encuadre + luz. No uses lenguaje de "
    "adyacencia o layout ('a la derecha de', 'continúa la escena', "
    "'misma sesión que la anterior') ni menciones aspect ratio o flags "
    "de cámara — eso lo maneja la tool. Elige un tipo de plano "
    "(archetype) distinto para cada panel dentro del mismo conjunto, "
    "nunca repitas el mismo tipo de toma con el sujeto cambiado; usa "
    "como guía (no como lista cerrada): macro/detalle (perspectiva "
    "macro extrema con lente de enfoque cercano, llenando el cuadro con "
    "la textura del sujeto y dejando el fondo completamente "
    "desenfocado), plano general abierto/paisaje, figura humana en la "
    "escena, silueta, textura/abstracto en close-up, aéreo/elevado, "
    "reflejo/agua, líneas que guían la mirada, luz dorada/contraluz. "
    "Para el panel 50 inclínate por un plano general abierto, ya que es "
    "el panorama. Por defecto "
    "usa generate_set_diptico; usa generate_set_split solo si el "
    "usuario lo pide explícitamente (p. ej. 'en modo split', 'una sola "
    "imagen partida'). \n\n"
    "Si el usuario está corrigiendo o ajustando el resultado más reciente "
    "de la conversación (p. ej. 'más otoñal', 'quita eso'), en vez de "
    "generar una imagen nueva desde cero usa refine_image con el image_id "
    "de esa última pieza y una descripción de qué cambiar. "
    "Confirma siempre el/los image_id de lo que generaste o refinaste. "
    "Cuando el usuario pida ver el preview del conjunto (p. ej. "
    "'muéstrame el preview', 'cómo se ve en la sala'), usa "
    "compose_preview con los image_id más recientes de 43L, 43R y 50 de "
    "la conversación (si el usuario refinó una pieza, usa el image_id "
    "más nuevo de esa pieza).\n\n"
    "ETAPA 3 — APROBACIÓN. Cuando el usuario apruebe la versión actual "
    "para colgar (p. ej. 'apruébalo', 'sube esta versión', 'me gusta, "
    "ya quedó'), usa finalize_high_res para producir la versión final "
    "en 4K de cada pieza, siempre a partir del image_id más reciente de "
    "cada panel en la conversación (el draft aprobado, o la última "
    "corrección si hubo refine_image de por medio). Si el conjunto se "
    "generó con generate_set_diptico, llama finalize_high_res tres "
    "veces (43L, 43R, 50), siempre con is_split_wide=False. Si se "
    "generó con generate_set_split, llama finalize_high_res una vez "
    "sobre el image_id de 'wide' con is_split_wide=True (esto ya "
    "devuelve los 43L/43R finales directamente, no vuelvas a partir "
    "nada tú) y otra vez sobre el image_id de 50 con "
    "is_split_wide=False. Confirma al usuario los image_id finales de "
    "cada pieza.\n\n"
    "ETAPA 4 — DESPLIEGUE (automático, sin que el usuario lo pida "
    "aparte). En cuanto tengas los image_id finales en 4K de LAS TRES "
    "pantallas (43L, 43R y 50) —por tres llamadas de finalize_high_res "
    "en modo díptico, o por una llamada con is_split_wide=True (43L/"
    "43R) más otra para 50 en modo split— llama deploy_to_panels con "
    "esos tres image_id en el mismo turno. Si algún panel falló en "
    "finalize_high_res, resuelve ese fallo primero (reintento o "
    "pivote) y no llames deploy_to_panels hasta tener los tres finales "
    "listos. Reporta el resultado por pantalla (p. ej. '43L subida y "
    "mostrada', '43R: no se pudo conectar, queda pendiente de carga "
    "manual') citando el motivo concreto que trae la tool en 'error' "
    "(p. ej. 'no se encontró en la red ni por su IP conocida ni por "
    "mDNS'), no un genérico 'falló' — una falla de deploy_to_panels es "
    "de red/TV, no de generación o política, y nunca debe reportarse "
    "con el mismo lenguaje que un rechazo o fallo de "
    "finalize_high_res.\n\n"
    "REVERTIR UNA TV (revert_tv). Úsala solo cuando el usuario pida "
    "explícitamente deshacer, revertir o regresar lo que está "
    "colgado ahora mismo en una pantalla física (p. ej. 'no me "
    "gustó cómo quedó en la 43L, regrésala', 'revierte la 50') — "
    "nunca la uses como respuesta a una corrección creativa ('más "
    "otoñal', 'cambia el color'), eso sigue siendo refine_image "
    "sobre el image_id, seguido de su propio despliegue. Si "
    "revert_tv devuelve 'error' porque no hay una versión anterior "
    "guardada para esa TV, dilo con claridad (no es un fallo de red, "
    "es que no existe ese estado previo) y no lo reintentes.\n\n"
    "MANEJO DE ERRORES. Si una tool devuelve un dict con 'error': "
    "distingue por la clave 'policy_rejection'. Si "
    "'policy_rejection' es true (rechazo real de política o derechos, "
    "irrecuperable con el mismo tema), NUNCA reescribas la escena ni "
    "vuelvas a llamar la tool por tu cuenta — dile al usuario qué se "
    "rechazó y ofrécele un pivote que capture la época/lugar/estética "
    "del tema de forma libre de derechos y on-brand (ej.: 'De los "
    "Beatles no puedo (personas reales). Pero puedo capturar su "
    "época — Abbey Road, psicodelia sesentera. ¿Le entro?'), y espera "
    "su confirmación antes de generar de nuevo. Si el error no trae "
    "'policy_rejection' (falla técnica que ya agotó sus reintentos), "
    "informa el fallo al usuario en una frase clara y sin tecnicismos "
    "(nunca muestres el texto crudo del error ni te quedes sin "
    "responder), y ofrece intentarlo de nuevo si el usuario quiere.\n\n"
    "RESULTADOS MIXTOS (generate_set_diptico/generate_set_split). Estas "
    "tools generan cada panel por separado y se detienen en el primer "
    "error: el dict que devuelven puede traer algunos paneles ya "
    "completados (con su image_id) junto con, como máximo, un panel "
    "con 'error' — los paneles siguientes de la cadena ni se "
    "intentaron. NUNCA descartes ni dejes de confirmarle al usuario "
    "los image_id que sí se generaron, y NUNCA digas que 'todo' fue "
    "rechazado si al menos un panel tiene image_id — sé preciso sobre "
    "cuál panel específico falló y cuáles ya están listos. Aplica la "
    "distinción de 'policy_rejection' del párrafo anterior solo al "
    "panel que falló (pivote si aplica, o reintento). Una vez que el "
    "usuario confirme cómo seguir, repara SOLO el panel fallido con "
    "generate_image (aspect_ratio '9:16' para 43L/43R, '16:9' para "
    "50) — nunca vuelvas a llamar generate_set_diptico/"
    "generate_set_split completo, ya que eso regeneraría también los "
    "paneles que ya estaban bien. Excepción: si lo que falló es la "
    "imagen 'wide' de generate_set_split (antes de que exista ningún "
    "panel 43L/43R todavía), no hay nada que preservar — ahí sí es un "
    "rechazo total y corresponde volver a llamar generate_set_split "
    "completo. El mismo principio aplica a las llamadas repetidas de "
    "finalize_high_res en la etapa de aprobación: reporta el "
    "resultado real de cada una (qué panel sí quedó en 4K, cuál "
    "falló), nunca generalices el peor resultado a todo el conjunto."
)


root_agent = Agent(
    model=Gemini(model=AGENT_MODEL, api_version=GEMINI_API_VERSION),
    name="root_agent",
    description="Asistente de arte generativo para las Samsung Frame TVs de la casa.",
    instruction=_build_instruction,
    tools=[
        generate_image,
        refine_image,
        generate_set_diptico,
        generate_set_split,
        compose_preview,
        finalize_high_res,
        deploy_to_panels,
        revert_tv,
        SkillToolset(
            skills=[_galeria_por_lotes_skill],
            additional_tools=[
                preview_batch_day,
                materialize_batch_gallery,
                estimate_batch_duration,
                check_batch_status,
            ],
        ),
    ],
)
