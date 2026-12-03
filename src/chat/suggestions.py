"""Deterministic follow-up suggestion chips derived from executed tool calls and blocks.

No LLM calls are made and no figures are computed or invented: every chip is a static or
scope-grounded Spanish question derived directly from the tools that just ran (or the options
returned by a clarification tool).
"""

from typing import Any

from chat.tools import DATA_TOOLS
from chat.tools.scope import OUT_OF_SCOPE_TOOL

MAX_SUGGESTIONS = 3
_GENERIC_SCOPES = frozenset({"", "todo el colegio", "año activo"})


def _scope_suffix(result: dict[str, Any]) -> str:
    alcance = result.get("alcance")
    if not isinstance(alcance, str):
        return ""
    cleaned = alcance.strip()
    if not cleaned or cleaned.lower() in _GENERIC_SCOPES or len(cleaned) > 48:
        return ""
    return f" en {cleaned}"


def _student_name(result: dict[str, Any]) -> str | None:
    if isinstance(result.get("alumno"), str) and result["alumno"].strip():
        return str(result["alumno"]).strip()
    perfil = result.get("perfil")
    if isinstance(perfil, dict) and isinstance(perfil.get("alumno"), str):
        name = str(perfil["alumno"]).strip()
        return name or None
    return None


def _for_tool(name: str, result: dict[str, Any]) -> list[str]:
    scope = _scope_suffix(result)
    student = _student_name(result)

    if name == "comparar_periodos":
        return [
            f"Ver evolución de logro en todos los periodos{scope}",
            f"¿Qué alumnos tienen C{scope}?",
            "Redactar agenda breve de coordinación docente",
        ]
    if name == "resumen_de_niveles":
        return [
            f"Comparar con el periodo anterior{scope}",
            f"¿Qué alumnos tienen C{scope}?",
            f"Ver evolución de logro a lo largo del año{scope}",
        ]
    if name == "evolucion_temporal":
        if result.get("indicador") == "asistencia_semanal":
            return [
                f"Ver asistencia detallada por sección{scope}",
                "¿Qué docentes tienen sesiones sin asistencia marcada esta semana?",
                "Redactar recordatorio breve de registro de asistencia",
            ]
        return [
            f"Comparar los dos últimos periodos{scope}",
            f"¿Qué alumnos tienen rachas de C por competencia{scope}?",
            "Redactar agenda pedagógica con estos resultados",
        ]
    if name == "alumnos_con_c":
        return [
            f"¿Quiénes tienen C en periodos consecutivos{scope}?",
            f"Ver proyección de promoción{scope}",
            "Sugerir acciones de acompañamiento pedagógico",
        ]
    if name == "riesgo_por_competencia":
        return [
            f"Ver proyección de promoción{scope}",
            f"Revisar cobertura de conclusiones descriptivas{scope}",
            "Redactar agenda de seguimiento para estos casos",
        ]
    if name == "proyeccion_de_promocion":
        return [
            f"Ver alumnos con rachas de C por competencia{scope}",
            f"Revisar estado de conclusiones obligatorias{scope}",
            "Sugerir plan de acompañamiento antes del cierre",
        ]
    if name == "historial_del_alumno":
        if student:
            return [
                f"Preparar la ficha integral completa de {student}",
                f"Ver conclusiones descriptivas de {student}",
                f"Redactar pauta breve de reunión con la familia de {student}",
            ]
        return ["Ver alumnos en riesgo por competencia", "Revisar conclusiones descriptivas"]
    if name == "ficha_integral_alumno":
        if student:
            return [
                f"Ver historial completo por competencia de {student}",
                f"Redactar pauta de reunión con la familia de {student}",
                "Sugerir acuerdos de acompañamiento con sus docentes",
            ]
        return ["Ver alumnos en riesgo por competencia", "Revisar seguimiento de inclusión"]
    if name == "estado_cierre_periodo":
        return [
            "¿Qué docentes tienen sesiones sin asistencia marcada esta semana?",
            "Ver estado de conclusiones descriptivas obligatorias",
            "Redactar recordatorio institucional de cierre de periodo",
        ]
    if name == "asistencia":
        return [
            f"Ver evolución semanal de la asistencia{scope}",
            "¿Qué docentes tienen sesiones sin asistencia marcada esta semana?",
            "Sugerir acciones de seguimiento de asistencia",
        ]
    if name == "sesiones_de_clase":
        return [
            "Ver evolución semanal de la asistencia",
            "Revisar pendientes de cierre de periodo",
            "Redactar recordatorio breve sobre registro de asistencia",
        ]
    if name == "avance_de_planificacion":
        return [
            f"Ver experiencias y criterios pendientes{scope}",
            f"Revisar cobertura de evaluaciones{scope}",
            "Ver participación docente en Mawta",
        ]
    if name == "experiencias_y_criterios":
        return [
            f"Ver avance de planificación{scope}",
            f"Revisar cobertura de evaluaciones{scope}",
            "Ver participación docente en Mawta",
        ]
    if name == "cobertura_de_evaluaciones":
        return [
            f"Ver avance de planificación{scope}",
            "Revisar pendientes de cierre de periodo",
            "Ver participación docente en Mawta",
        ]
    if name == "estado_de_conclusiones":
        return [
            "Revisar pendientes de cierre de periodo",
            "Ver seguimiento de estudiantes con apoyo de inclusión",
            "Redactar recordatorio para finalizar conclusiones pendientes",
        ]
    if name == "notas_de_voz_docentes":
        return [
            "Ver participación general de los docentes en Mawta",
            "¿Qué docentes tienen sesiones sin asistencia marcada esta semana?",
            "Redactar agenda breve de acompañamiento docente",
        ]
    if name == "participacion_docentes":
        return [
            "¿Qué docentes no han dejado notas de voz últimamente?",
            "Revisar pendientes de cierre de periodo por docente",
            "Redactar agenda breve de acompañamiento docente",
        ]
    if name == "seguimiento_inclusion":
        return [
            "Ver estado de conclusiones descriptivas obligatorias",
            "Revisar pendientes de cierre de periodo",
            "Redactar recordatorio sobre apoyos y conclusiones de inclusión",
        ]
    if name == "datos_del_colegio":
        return [
            "¿Cómo van los niveles de logro en el último periodo?",
            "¿Qué nos falta para cerrar el periodo actual?",
            "Ver evolución semanal de la asistencia",
        ]
    return []


def suggest_follow_ups(
    tool_calls: list[dict[str, Any]],
    blocks: list[dict[str, Any]] | None = None,
    *,
    stop_reason: str = "ok",
) -> list[str]:
    """Return 0–3 deterministic Spanish follow-up prompts for the latest Mawta answer."""
    if stop_reason != "ok":
        return []
    if blocks and any(b.get("tipo") == "error" for b in blocks):
        return []
    if any(call.get("name") == OUT_OF_SCOPE_TOOL.name for call in tool_calls):
        return []

    if tool_calls:
        last = tool_calls[-1]
        last_result = last.get("result")
        if (
            not last.get("is_error")
            and isinstance(last_result, dict)
            and "necesita_aclaracion" in last_result
        ):
            options = last_result.get("opciones")
            if isinstance(options, list) and 2 <= len(options) <= 4:
                cleaned = [str(opt).strip() for opt in options if str(opt).strip()]
                return cleaned[:MAX_SUGGESTIONS]
            return []

    for call in reversed(tool_calls):
        name = str(call.get("name") or "")
        result = call.get("result")
        if (
            name in DATA_TOOLS
            and not call.get("is_error")
            and isinstance(result, dict)
            and "sin_datos" not in result
            and "necesita_aclaracion" not in result
        ):
            return _for_tool(name, result)[:MAX_SUGGESTIONS]

    if not tool_calls and blocks and any(b.get("tipo") == "texto" for b in blocks):
        return [
            "Resumir en 3 puntos clave para dirección",
            "Redactar un borrador breve para compartir con docentes",
        ]
    return []
