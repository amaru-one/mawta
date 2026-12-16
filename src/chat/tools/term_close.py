"""estado_cierre_periodo: term-close and SIAGIE readiness checklist before grades_due_on,
aggregating blockers per teacher, section or área."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from chat.tools import blocks, resolve
from chat.tools.base import (
    MOSTRAR_BLOQUE,
    Args,
    Clarify,
    Param,
    Tool,
    ToolOutcome,
    fetch_rows,
    outcome_with_blocks,
    rows_for_model,
)
from mawta_schema import api_views as v

RULE = (
    "El periodo está listo para cierre cuando no quedan clases activas sin niveles de logro ni "
    "conclusiones descriptivas obligatorias pendientes o en borrador (C en todos los niveles, "
    "B en primaria/inicial y todo estudiante con apoyo de inclusión). Además se reportan "
    "evidencias publicadas sin calificar a todos los alumnos activos, sesiones pasadas/de hoy sin "
    "asistencia marcada y notas de voz pendientes de atribución. Los grupos se listan en orden "
    "alfabético, nunca por ranking."
)
GROUPINGS = ("docente", "seccion", "area")


def _is_mandatory_conclusion(stage: str | None, level: str, *, inclusion: bool) -> bool:
    if inclusion or level == "C":
        return True
    return level == "B" and (stage or "").lower() in ("primaria", "inicial")


def _group_key(agrupar_por: str, cls: dict[str, Any]) -> str:
    if agrupar_por == "docente":
        return str(cls["teacher"] or "Sin titular")
    if agrupar_por == "seccion":
        return str(cls["section_name"])
    return str(cls["subject_name"])


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        term = resolve.resolve_active_term(all_terms, args.get("periodo"))
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
        teacher = (
            await resolve.resolve_teacher(conn, args["docente"]) if args.get("docente") else None
        )
    except Clarify as c:
        return c.outcome()

    today = await resolve.school_today(conn)
    agrupar_por = args.get("agrupar_por") or ("seccion" if teacher else "docente")
    solo_pendientes = bool(args.get("solo_con_pendientes"))

    C = v.classes.c
    class_conds: list[Any] = [
        C.academic_year_status == "active",
        C.is_tutoria.is_(False),
        *scope.where(v.classes),
    ]
    if teacher is not None:
        class_conds.append(C.teacher == teacher["teacher"])
    class_rows = await fetch_rows(
        conn,
        select(
            C.id,
            C.section_id,
            C.section_name,
            C.subject_code,
            C.subject_name,
            C.teacher,
            C.stage,
        ).where(*class_conds),
    )

    alcance_parts: list[str] = []
    if teacher is not None:
        alcance_parts.append(str(teacher["teacher"]))
    if scope.describe() != "todo el colegio" or not alcance_parts:
        alcance_parts.append(scope.describe())
    alcance = " · ".join(alcance_parts)

    if not class_rows:
        return ToolOutcome(
            result={
                "periodo": term["name"],
                "alcance": alcance,
                "sin_datos": f"No hay clases activas para revisar en {alcance}.",
            }
        )

    class_ids = [c["id"] for c in class_rows]
    section_ids = {c["section_id"] for c in class_rows}
    class_by_id = {c["id"]: c for c in class_rows}
    class_by_sec_subj = {(c["section_id"], c["subject_code"]): c for c in class_rows}

    ST = v.students.c
    student_rows = await fetch_rows(
        conn,
        select(ST.student_id, ST.section_id, ST.inclusion_support).where(
            ST.academic_year_status == "active",
            ST.left_on.is_(None),
            ST.section_id.in_(section_ids),
        ),
    )
    active_students_by_section: dict[Any, int] = {}
    inclusion_students: set[Any] = set()
    for st in student_rows:
        active_students_by_section[st["section_id"]] = (
            active_students_by_section.get(st["section_id"], 0) + 1
        )
        if st["inclusion_support"]:
            inclusion_students.add(st["student_id"])

    L = v.levels.c
    level_rows = await fetch_rows(
        conn,
        select(
            L.student_id,
            L.section_id,
            L.subject_code,
            L.competency_code,
            L.stage,
            L.level,
        ).where(L.term_id == term["id"], L.section_id.in_(section_ids), *scope.where(v.levels)),
    )

    DC = v.conclusions.c
    conc_rows = await fetch_rows(
        conn,
        select(DC.student_id, DC.competency_code, DC.status).where(
            DC.term_id == term["id"], *scope.where(v.conclusions)
        ),
    )
    conc_by_pair: dict[tuple[Any, str], str] = {
        (r["student_id"], str(r["competency_code"])): str(r["status"]) for r in conc_rows
    }

    A = v.assessments.c
    asmt_rows = await fetch_rows(
        conn,
        select(A.class_id, A.section_id, A.is_individual, A.scores_count).where(
            A.term_id == term["id"],
            A.class_id.in_(class_ids),
            A.status.in_(("published", "closed")),
        ),
    )

    SE = v.sessions.c
    sess_rows = await fetch_rows(
        conn,
        select(SE.class_id).where(
            SE.term_id == term["id"],
            SE.class_id.in_(class_ids),
            SE.session_date <= today,
            SE.status != "cancelled",
            SE.attendance_taken_at.is_(None),
        ),
    )

    VN = v.voice_notes.c
    vn_rows = await fetch_rows(
        conn,
        select(VN.class_id).where(
            VN.term_id == term["id"],
            VN.class_id.in_(class_ids),
            VN.attribution_status == "pending",
        ),
    )

    buckets: dict[str, dict[str, Any]] = {}

    def bucket(cls: dict[str, Any]) -> dict[str, Any]:
        key = _group_key(agrupar_por, cls)
        return buckets.setdefault(
            key,
            {
                "grupo": key,
                "clases": 0,
                "clases_sin_niveles": 0,
                "conclusiones_obligatorias": 0,
                "conclusiones_pendientes": 0,
                "evidencias_sin_calificar": 0,
                "sesiones_sin_asistencia": 0,
                "notas_voz_pendientes": 0,
            },
        )

    classes_with_levels: set[tuple[Any, str]] = set()
    for row in level_rows:
        pair_key = (row["section_id"], row["subject_code"])
        cls = class_by_sec_subj.get(pair_key)
        if cls is None:
            continue
        classes_with_levels.add(pair_key)
        if _is_mandatory_conclusion(
            row["stage"],
            str(row["level"]),
            inclusion=row["student_id"] in inclusion_students,
        ):
            b = bucket(cls)
            b["conclusiones_obligatorias"] += 1
            if conc_by_pair.get((row["student_id"], str(row["competency_code"]))) != "final":
                b["conclusiones_pendientes"] += 1

    for cls in class_rows:
        b = bucket(cls)
        b["clases"] += 1
        if (cls["section_id"], cls["subject_code"]) not in classes_with_levels:
            b["clases_sin_niveles"] += 1

    for a in asmt_rows:
        cls = class_by_id.get(a["class_id"])
        if cls is None:
            continue
        expected = 1 if a["is_individual"] else active_students_by_section.get(a["section_id"], 0)
        if int(a["scores_count"] or 0) < expected:
            bucket(cls)["evidencias_sin_calificar"] += 1

    for s in sess_rows:
        cls = class_by_id.get(s["class_id"])
        if cls is not None:
            bucket(cls)["sesiones_sin_asistencia"] += 1

    for vn in vn_rows:
        cls = class_by_id.get(vn["class_id"])
        if cls is not None:
            bucket(cls)["notas_voz_pendientes"] += 1

    all_groups = sorted(buckets.values(), key=lambda g: g["grupo"])
    shown_groups = (
        [
            g
            for g in all_groups
            if (
                g["clases_sin_niveles"]
                + g["conclusiones_pendientes"]
                + g["evidencias_sin_calificar"]
                + g["sesiones_sin_asistencia"]
                + g["notas_voz_pendientes"]
            )
            > 0
        ]
        if solo_pendientes
        else all_groups
    )

    total_sin_niveles = sum(g["clases_sin_niveles"] for g in all_groups)
    total_concl_req = sum(g["conclusiones_obligatorias"] for g in all_groups)
    total_concl_pend = sum(g["conclusiones_pendientes"] for g in all_groups)
    total_evid_pend = sum(g["evidencias_sin_calificar"] for g in all_groups)
    total_sess_pend = sum(g["sesiones_sin_asistencia"] for g in all_groups)
    total_vn_pend = sum(g["notas_voz_pendientes"] for g in all_groups)

    due = term.get("grades_due_on")
    dias_restantes = (due - today).days if due is not None else None
    listo = total_sin_niveles == 0 and total_concl_pend == 0

    result: dict[str, Any] = {
        "periodo": term["name"],
        "estado_periodo": term["status"],
        "fecha_limite_notas": due.isoformat() if due is not None else None,
        "dias_restantes": dias_restantes,
        "listo_para_cierre": listo,
        "alcance": alcance,
        "agrupado_por": agrupar_por,
        "solo_con_pendientes": solo_pendientes,
        "regla": RULE,
        "totales": {
            "clases": len(class_rows),
            "clases_sin_niveles": total_sin_niveles,
            "conclusiones_obligatorias": total_concl_req,
            "conclusiones_pendientes": total_concl_pend,
            "evidencias_sin_calificar": total_evid_pend,
            "sesiones_sin_asistencia": total_sess_pend,
            "notas_voz_pendientes": total_vn_pend,
        },
        **rows_for_model(shown_groups),
    }

    due_note = (
        f" Fecha límite: {due.isoformat()} ({dias_restantes} días)."
        if due is not None and dias_restantes is not None
        else ""
    )
    table = blocks.table(
        f"Estado de cierre: {resolve.label(term)}",
        [
            "Grupo",
            "Sin niveles",
            "Concl. pend.",
            "Evid. pend.",
            "Asist. s/marcar",
            "Notas voz pend.",
        ],
        [
            [
                g["grupo"],
                g["clases_sin_niveles"],
                g["conclusiones_pendientes"],
                g["evidencias_sin_calificar"],
                g["sesiones_sin_asistencia"],
                g["notas_voz_pendientes"],
            ]
            for g in shown_groups
        ],
        f"{term['name']} · {alcance}.{due_note} "
        f"{'Listo para cerrar.' if listo else 'Con pendientes obligatorios para cerrar.'}",
    )
    return outcome_with_blocks(result, args, table if shown_groups else None)


TOOL = Tool(
    name="estado_cierre_periodo",
    description=(
        "Reports term-close and SIAGIE readiness before grades_due_on (defaults to current period): "
        "deadline countdown and blockers per teacher, section or área (classes without achievement "
        "levels, pending/draft mandatory conclusions including inclusion students, ungraded "
        "published evidences, past/today sessions without attendance, and pending voice notes)."
    ),
    status="Revisando pendientes de cierre de periodo…",
    params={
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name). '
            "Empty = current period."
        ),
        "docente": Param(resolve.DOCENTE_HINT),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "agrupar_por": Param(
            'Group by "docente", "seccion" or "area". Default: per teacher (or per section when a '
            "teacher is given).",
            enum=GROUPINGS,
        ),
        "solo_con_pendientes": Param(
            "true to show only groups that have at least one pending blocker.",
            kind="boolean",
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "estado de cierre de periodo y fecha límite de notas (clases sin niveles, conclusiones "
        "pendientes, evidencias sin calificar, sesiones sin asistencia y notas de voz pendientes)"
    ),
)
