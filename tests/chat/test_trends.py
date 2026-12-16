"""Integration tests for evolucion_temporal (`lineas` block): multi-period achievement evolution
(B-I -> B-II -> B-III) and weekly ISO attendance evolution."""

import datetime as dt
from collections.abc import Iterator
from typing import Any
from uuid import UUID as U

import pytest
from sqlalchemy import Connection, insert, text

from chat.tools import ToolOutcome, run_tool
from db import Database, RequestCtx
from mawta_schema.tables import AttendanceRecord, ClassSession
from tests import fixtures, fixtures_levels
from tests.chat.conftest import ANA
from tests.conftest import FX, Databases, migrated_database


def _load_weekly_attendance(conn: Connection) -> None:
    """Add three weeks of class sessions and attendance records in 5to B Matemática."""
    b2_id = conn.execute(text("select id from terms where short_name = 'B-II'")).scalar_one()
    students = (
        conn.execute(
            text(
                "select student_id from section_memberships "
                "where section_id = :s and deleted_at is null order by student_id limit 4"
            ),
            {"s": FX.section_b},
        )
        .scalars()
        .all()
    )
    assert len(students) >= 4

    weeks = [
        (
            U("c0000000-0000-4000-8000-000000000001"),
            dt.date(2026, 6, 1),
            ["present", "present", "present", "absent"],
        ),  # 75.0 %
        (
            U("c0000000-0000-4000-8000-000000000002"),
            dt.date(2026, 6, 8),
            ["present", "present", "late", "present"],
        ),  # 100.0 %
        (
            U("c0000000-0000-4000-8000-000000000003"),
            dt.date(2026, 6, 15),
            ["present", "absent", "absent", "present"],
        ),  # 50.0 %
    ]
    for sess_id, day, statuses in weeks:
        conn.execute(
            insert(ClassSession),
            [
                {
                    "id": sess_id,
                    "class_id": FX.class_mat_5b,
                    "academic_year_id": FX.year_a,
                    "term_id": b2_id,
                    "session_date": day,
                    "scheduled_start_at": dt.datetime(
                        day.year, day.month, day.day, 8, 0, tzinfo=dt.UTC
                    ),
                    "scheduled_end_at": dt.datetime(
                        day.year, day.month, day.day, 9, 30, tzinfo=dt.UTC
                    ),
                    "actual_start_at": dt.datetime(
                        day.year, day.month, day.day, 8, 0, tzinfo=dt.UTC
                    ),
                    "actual_end_at": dt.datetime(
                        day.year, day.month, day.day, 9, 30, tzinfo=dt.UTC
                    ),
                    "status": "completed",
                    "attendance_taken_at": dt.datetime(
                        day.year, day.month, day.day, 8, 10, tzinfo=dt.UTC
                    ),
                    "attendance_taken_by_id": FX.teacher_quispe,
                }
            ],
        )
        conn.execute(
            insert(AttendanceRecord),
            [
                {
                    "session_id": sess_id,
                    "student_id": students[i],
                    "class_id": FX.class_mat_5b,
                    "session_date": day,
                    "status": st,
                    "recorded_by_id": FX.teacher_quispe,
                }
                for i, st in enumerate(statuses)
            ],
        )


@pytest.fixture(scope="module")
def trends_db() -> Iterator[Databases]:
    with migrated_database([fixtures.load, fixtures_levels.load, _load_weekly_attendance]) as dbs:
        yield dbs


async def _call(
    db_url: str, args: dict[str, Any] | None = None, *, show: bool = True
) -> ToolOutcome:
    db = Database(db_url, pool_size=1)
    payload = {**(args or {}), **({"mostrar_bloque": True} if show else {})}
    try:
        async with db.chat_tx(RequestCtx(actor_id=ANA, role="director")) as conn:
            return await run_tool("evolucion_temporal", payload, conn)
    finally:
        await db.close()


async def test_logro_trend_covers_all_three_periods_with_levels_and_emits_lineas(
    trends_db: Databases,
):
    out = await _call(trends_db.app_url, {"indicador": "logro"}, show=True)
    assert not out.is_error
    res = out.result
    assert res["indicador"] == "logro"
    assert res["periodo_inicial"] == "Bimestre I"
    assert res["periodo_final"] == "Bimestre III"
    assert [p["etiqueta"] for p in res["por_periodo"]] == ["B-I", "B-II", "B-III"]
    assert "porcentaje_logro" not in res["por_periodo"][0]
    assert set(res["variacion_total"].keys()) >= {"var_AD_pp", "var_A_pp", "var_B_pp", "var_C_pp"}
    assert "que_muestra_el_grafico" in res
    assert len(res["variaciones_por_tramo"]) == 2
    assert res["bloque_mostrado"] is True

    assert len(out.blocks) == 1
    block = out.blocks[0]
    assert block["tipo"] == "lineas"
    assert block["titulo"] == "Evolución de niveles de logro: B-I a B-III"
    assert "—" not in block["titulo"]
    assert "A+AD" not in block["titulo"]
    assert block["eje_x"] == ["B-I", "B-II", "B-III"]
    assert block["unidad"] == "%"
    assert [s["tono"] for s in block["series"]] == ["ad", "a", "b", "c"]
    assert all(len(s["valores"]) == 3 for s in block["series"])
    assert block["categorias"] == ["AD", "A", "B", "C"]
    assert len(block["por_periodo_niveles"]) == 3
    assert all(
        len(p["valores"]) == 4 and len(p["porcentajes"]) == 4 for p in block["por_periodo_niveles"]
    )
    assert res["periodos_sin_niveles"] == ["Bimestre IV"]
    assert "Bimestre IV aún no registra niveles de logro." in block["nota"]


async def test_logro_trend_grouped_by_area_preserves_null_gaps_and_respects_mostrar_bloque(
    trends_db: Databases,
):
    silent = await _call(
        trends_db.app_url,
        {"indicador": "logro", "agrupar_por": "area", "metrica": "c"},
        show=False,
    )
    assert silent.blocks == []
    assert silent.result["bloque_mostrado"] is False
    assert silent.result["metrica"] == "c"
    by_area = {row["grupo"]: row["niveles_por_periodo"] for row in silent.result["filas"]}
    assert "Matemática" in by_area
    # Areas introduced only in B-III have None in B-I and B-II, never 0.
    assert by_area["Comunicación"]["B-I"] is None
    assert by_area["Comunicación"]["B-III"] is not None
    assert "porcentaje_logro" not in by_area["Comunicación"]["B-III"]

    shown_out = await _call(
        trends_db.app_url,
        {"indicador": "logro", "agrupar_por": "area", "metrica": "logro"},
        show=True,
    )
    shown_block = shown_out.blocks[0]
    assert shown_block["tipo"] == "lineas"
    assert shown_block["titulo"] == "Evolución de niveles de logro: B-I a B-III"
    assert "—" not in shown_block["titulo"]
    assert "A+AD" not in shown_block["titulo"]
    # Idea A: evolution chart always plots the accumulated scope AD-C levels (no per-group sub-charts).
    assert [s["tono"] for s in shown_block["series"]] == ["ad", "a", "b", "c"]
    assert "grupos_niveles" not in shown_block
    assert "series_por_metrica" not in shown_block
    assert len(shown_block["por_periodo_niveles"]) == 3
    assert shown_block["categorias"] == ["AD", "A", "B", "C"]
    assert len(silent.candidate_blocks) == 1 and silent.blocks == []

    # Requesting agrupar_por="competencia" redirects cleanly to accumulated AD/A/B/C totals.
    by_comp = await _call(
        trends_db.app_url,
        {"indicador": "logro", "agrupar_por": "competencia"},
        show=True,
    )
    assert by_comp.result["agrupado_por"] == "total"
    assert "nota_agrupacion" in by_comp.result
    assert "por_periodo" in by_comp.result
    assert "porcentaje_logro" not in by_comp.result["por_periodo"][0]
    assert by_comp.blocks[0]["titulo"] == "Evolución de niveles de logro: B-I a B-III"


async def test_weekly_attendance_trend_groups_by_iso_week_and_computes_exact_rates(
    trends_db: Databases,
):
    out = await _call(
        trends_db.app_url,
        {
            "indicador": "asistencia_semanal",
            "desde": "2026-06-01",
            "hasta": "2026-06-21",
        },
        show=True,
    )
    assert not out.is_error
    res = out.result
    assert res["indicador"] == "asistencia_semanal"
    assert [w["porcentaje_asistencia"] for w in res["filas"]] == [75.0, 100.0, 50.0]
    assert res["variacion_total_pp"] == -25.0
    block = out.blocks[0]
    assert block["tipo"] == "lineas"
    assert block["eje_x"] == ["01 jun", "08 jun", "15 jun"]
    assert block["series"][0]["valores"] == [75.0, 100.0, 50.0]


async def test_weekly_attendance_rejects_competencia_grouping_with_clarify(trends_db: Databases):
    out = await _call(
        trends_db.app_url,
        {"indicador": "asistencia_semanal", "agrupar_por": "competencia"},
        show=True,
    )
    assert "necesita_aclaracion" in out.result
    assert out.blocks == []
