"""Views: chat_api (the read contract of the director chat) and privacy (catalog audits)."""

from alembic_utils.pg_view import PGView

VIEWS = [
    PGView(
        schema="chat_api",
        signature="school",
        definition=r"""SELECT id,
    name,
    city,
    region,
    timezone
   FROM school t
  WHERE deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="sections",
        definition=r"""SELECT s.id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    g.label AS grade,
    g.long_label AS grade_long,
    g.stage,
    s.label AS section,
    s.name,
    s.shift,
    s.status
   FROM sections s
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = s.academic_year_id
  WHERE s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="terms",
        definition=r"""SELECT t.id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.stage,
    t.sequence,
    t.name,
    t.short_name,
    t.starts_on,
    t.ends_on,
    t.status,
    (now() AT TIME ZONE tn.timezone)::date >= t.starts_on AND (now() AT TIME ZONE tn.timezone)::date <= t.ends_on AS is_current,
    (EXISTS ( SELECT 1
           FROM competency_term_levels l
          WHERE l.term_id = t.id AND l.superseded_at IS NULL AND l.deleted_at IS NULL)) AS has_levels,
    t.grades_due_on,
    t.closed_at
   FROM terms t
     JOIN academic_years ay ON ay.id = t.academic_year_id
     CROSS JOIN school tn
  WHERE t.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="classes",
        definition=r"""SELECT c.id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    s.shift,
    su.code AS subject_code,
    su.name AS subject_name,
    su.is_tutoria,
    titular.display_name AS teacher,
    tutor.display_name AS tutor
   FROM classes c
     JOIN sections s ON s.id = c.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = s.academic_year_id
     JOIN courses co ON co.id = c.course_id
     JOIN subjects su ON su.id = co.subject_id
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT te.display_name
           FROM class_teachers ct
             JOIN teachers te ON te.id = ct.teacher_id
          WHERE ct.class_id = c.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND te.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date)
          ORDER BY ct.starts_on DESC
         LIMIT 1) titular ON true
     LEFT JOIN teachers tutor ON tutor.id = s.tutor_teacher_id AND tutor.deleted_at IS NULL
  WHERE c.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="students",
        definition=r"""SELECT st.id AS student_id,
    st.given_name,
    st.preferred_name,
    st.paternal_surname,
    st.maternal_surname,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    sm.joined_on,
    sm.left_on,
    sm.status AS membership_status,
    st.inclusion_support
   FROM section_memberships sm
     JOIN students st ON st.id = sm.student_id
     JOIN sections s ON s.id = sm.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = sm.academic_year_id
  WHERE sm.deleted_at IS NULL AND st.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="competencies",
        definition=r"""SELECT c.id,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    c.code,
    c.name,
    c.sort_order
   FROM competencies c
     JOIN subjects su ON su.id = c.subject_id
  WHERE (c.kind = ANY (ARRAY['area'::text, 'adicional_area'::text])) AND c.is_active AND NOT su.is_tutoria AND c.deleted_at IS NULL AND su.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="levels",
        definition=r"""SELECT l.id,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    st.paternal_surname,
    st.maternal_surname,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    c.code AS competency_code,
    c.name AS competency_name,
    c.sort_order AS competency_order,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    sl.code AS level,
    sl.ordinal AS level_ordinal
   FROM competency_term_levels l
     JOIN students st ON st.id = l.student_id
     JOIN competencies c ON c.id = l.competency_id
     JOIN subjects su ON su.id = c.subject_id
     JOIN terms t ON t.id = l.term_id
     JOIN academic_years ay ON ay.id = l.academic_year_id
     JOIN grade_scale_levels sl ON sl.id = l.scale_level_id
     JOIN classes cl ON cl.id = l.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
  WHERE l.superseded_at IS NULL AND l.deleted_at IS NULL AND (c.kind = ANY (ARRAY['area'::text, 'adicional_area'::text])) AND NOT su.is_tutoria AND st.deleted_at IS NULL AND c.deleted_at IS NULL AND su.deleted_at IS NULL AND t.deleted_at IS NULL AND ay.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="planning",
        definition=r"""SELECT le.id AS experience_id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    cl.id AS class_id,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    titular.display_name AS teacher,
    le.title,
    le.status,
    le.starts_on,
    le.ends_on,
    ( SELECT count(*)::integer AS count
           FROM experience_competencies ec
          WHERE ec.experience_id = le.id AND ec.deleted_at IS NULL) AS competencies_count,
    ( SELECT count(*)::integer AS count
           FROM planned_evidences pe
          WHERE pe.experience_id = le.id AND pe.deleted_at IS NULL) AS planned_evidences_count,
    ( SELECT count(*)::integer AS count
           FROM planned_evidences pe
          WHERE pe.experience_id = le.id AND pe.deleted_at IS NULL AND pe.accepted_at IS NULL) AS pending_evidences_count
   FROM learning_experiences le
     JOIN classes cl ON cl.id = le.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = le.academic_year_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     JOIN terms t ON t.id = le.term_id
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT te.display_name
           FROM class_teachers ct
             JOIN teachers te ON te.id = ct.teacher_id
          WHERE ct.class_id = cl.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND te.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date)
          ORDER BY ct.starts_on DESC
         LIMIT 1) titular ON true
  WHERE le.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL AND t.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="assessments",
        definition=r"""SELECT a.id AS assessment_id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    cl.id AS class_id,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    titular.display_name AS teacher,
    a.title,
    a.kind,
    a.value_scale,
    a.status,
    a.due_at,
    a.student_id IS NOT NULL AS is_individual,
    COALESCE(sc.scores_count, 0) AS scores_count,
    COALESCE(sc.graded_count, 0) AS graded_count,
    COALESCE(sc.not_submitted_count, 0) AS not_submitted_count,
    COALESCE(sc.absent_count, 0) AS absent_count
   FROM assessments a
     JOIN classes cl ON cl.id = a.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = s.academic_year_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     LEFT JOIN terms t ON t.id = a.term_id AND t.deleted_at IS NULL
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT te.display_name
           FROM class_teachers ct
             JOIN teachers te ON te.id = ct.teacher_id
          WHERE ct.class_id = cl.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND te.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date)
          ORDER BY ct.starts_on DESC
         LIMIT 1) titular ON true
     LEFT JOIN LATERAL ( SELECT count(*)::integer AS scores_count,
            count(*) FILTER (WHERE sc_1.status = 'graded'::text)::integer AS graded_count,
            count(*) FILTER (WHERE sc_1.status = 'not_submitted'::text)::integer AS not_submitted_count,
            count(*) FILTER (WHERE sc_1.status = 'absent'::text)::integer AS absent_count
           FROM scores sc_1
          WHERE sc_1.assessment_id = a.id AND sc_1.superseded_at IS NULL AND sc_1.deleted_at IS NULL) sc ON true
  WHERE a.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="conclusions",
        definition=r"""SELECT dc.id AS conclusion_id,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    st.paternal_surname,
    st.maternal_surname,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    c.code AS competency_code,
    c.name AS competency_name,
    c.sort_order AS competency_order,
    dc.requirement,
    dc.status,
    dc.body,
    dc.authored_at
   FROM descriptive_conclusions dc
     JOIN students st ON st.id = dc.student_id
     JOIN competencies c ON c.id = dc.competency_id
     JOIN subjects su ON su.id = c.subject_id
     JOIN academic_years ay ON ay.id = dc.academic_year_id
     LEFT JOIN terms t ON t.id = dc.term_id AND t.deleted_at IS NULL
     LEFT JOIN classes cl ON cl.id = dc.class_id AND cl.deleted_at IS NULL
     LEFT JOIN sections s ON s.id = cl.section_id AND s.deleted_at IS NULL
     LEFT JOIN grade_levels g ON g.id = s.grade_level_id AND g.deleted_at IS NULL
  WHERE dc.superseded_at IS NULL AND dc.deleted_at IS NULL AND st.deleted_at IS NULL AND c.deleted_at IS NULL AND su.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="attendance",
        definition=r"""SELECT ar.id AS attendance_id,
    cs.id AS session_id,
    ar.session_date,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    st.paternal_surname,
    st.maternal_surname,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    ar.status,
    ar.minutes_late
   FROM attendance_records ar
     JOIN class_sessions cs ON cs.id = ar.session_id
     JOIN students st ON st.id = ar.student_id
     JOIN classes cl ON cl.id = ar.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = cs.academic_year_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     LEFT JOIN terms t ON t.id = cs.term_id AND t.deleted_at IS NULL
  WHERE ar.deleted_at IS NULL AND cs.deleted_at IS NULL AND st.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="criteria",
        definition=r"""SELECT ec.id AS criterion_id,
    le.id AS experience_id,
    le.title AS experience_title,
    le.status AS experience_status,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    cl.id AS class_id,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    c.code AS competency_code,
    c.name AS competency_name,
    titular.teacher_id,
    titular.display_name AS teacher,
    ec.description,
    ec.proposed_by,
    ec.accepted_at
   FROM evaluation_criteria ec
     JOIN learning_experiences le ON le.id = ec.experience_id
     JOIN classes cl ON cl.id = le.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = le.academic_year_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     JOIN competencies c ON c.id = ec.competency_id
     JOIN terms t ON t.id = le.term_id
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT te.id AS teacher_id,
            te.display_name
           FROM class_teachers ct
             JOIN teachers te ON te.id = ct.teacher_id
          WHERE ct.class_id = cl.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND te.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date)
          ORDER BY ct.starts_on DESC
         LIMIT 1) titular ON true
  WHERE ec.deleted_at IS NULL AND ec.is_active AND le.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL AND c.deleted_at IS NULL AND t.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="voice_notes",
        definition=r"""SELECT vn.id AS voice_note_id,
    te.id AS teacher_id,
    te.display_name AS teacher,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    cl.id AS class_id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    vn.recorded_at,
    vn.duration_ms,
    vn.transcription_status,
    vn.attribution_status,
    vn.transcript
   FROM voice_notes vn
     JOIN teachers te ON te.id = vn.teacher_id
     JOIN students st ON st.id = vn.student_id
     JOIN classes cl ON cl.id = vn.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     JOIN class_sessions cs ON cs.id = vn.session_id
     JOIN academic_years ay ON ay.id = cs.academic_year_id
     LEFT JOIN terms t ON t.id = cs.term_id AND t.deleted_at IS NULL
  WHERE vn.deleted_at IS NULL AND te.deleted_at IS NULL AND st.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL AND cs.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="voice_note_passages",
        definition=r"""SELECT vn.id AS voice_note_id,
    te.id AS teacher_id,
    te.display_name AS teacher,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    cl.id AS class_id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    su.code AS subject_code,
    su.name AS subject_name,
    vn.recorded_at,
    vn.attribution_status,
    vn.transcript,
    e.model AS embedding_model,
    e.embedding
   FROM voice_notes vn
     JOIN teachers te ON te.id = vn.teacher_id
     JOIN students st ON st.id = vn.student_id
     JOIN classes cl ON cl.id = vn.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     JOIN class_sessions cs ON cs.id = vn.session_id
     JOIN academic_years ay ON ay.id = cs.academic_year_id
     LEFT JOIN terms t ON t.id = cs.term_id AND t.deleted_at IS NULL
     LEFT JOIN voice_note_embeddings e ON e.voice_note_id = vn.id AND e.text_hash = md5(vn.transcript_redacted)
  WHERE vn.deleted_at IS NULL AND vn.transcription_status = 'completed'::text AND vn.transcript IS NOT NULL AND (vn.attribution_status = ANY (ARRAY['ok'::text, 'confirmed'::text, 'reassigned'::text, 'pending'::text])) AND te.deleted_at IS NULL AND st.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL AND cs.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="voice_note_mentions",
        definition=r"""SELECT DISTINCT r.voice_note_id,
    r.matched_student_id AS mentioned_student_id
   FROM voice_note_redactions r
     JOIN voice_notes vn ON vn.id = r.voice_note_id
  WHERE r.superseded_at IS NULL AND r.refers_to = 'classmate'::text AND r.matched_student_id IS NOT NULL AND r.student_id = vn.student_id AND vn.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="teacher_activity",
        definition=r"""SELECT te.id AS teacher_id,
    te.display_name AS teacher,
    te.title,
    te.status,
    u.last_login_at,
    COALESCE(cls.classes_count, 0) AS classes_count,
    COALESCE(cls.subjects, ARRAY[]::text[]) AS subjects,
    COALESCE(exp.experiences_total, 0) AS experiences_total,
    COALESCE(exp.experiences_confirmed, 0) AS experiences_confirmed,
    COALESCE(exp.experiences_draft, 0) AS experiences_draft,
    COALESCE(crit.criteria_accepted, 0) AS criteria_accepted,
    COALESCE(crit.criteria_pending, 0) AS criteria_pending,
    COALESCE(crit.criteria_from_mawta, 0) AS criteria_from_mawta,
    COALESCE(asmt.assessments_count, 0) AS assessments_count,
    COALESCE(sc.scores_recorded, 0) AS scores_recorded,
    sc.last_score_at,
    COALESCE(vn.voice_notes_count, 0) AS voice_notes_count,
    COALESCE(vn.voice_notes_last_30d, 0) AS voice_notes_last_30d,
    vn.last_voice_note_at,
    COALESCE(ses.sessions_started, 0) AS sessions_started,
    COALESCE(ses.attendance_sessions, 0) AS attendance_sessions,
    COALESCE(dc.conclusions_final, 0) AS conclusions_final,
    COALESCE(dc.conclusions_draft, 0) AS conclusions_draft,
    COALESCE(ag.agent_generations_count, 0) AS agent_generations_count,
    ag.last_generation_at,
    GREATEST(u.last_login_at, exp.last_experience_at, sc.last_score_at, vn.last_voice_note_at, ses.last_session_at, dc.last_conclusion_at, ag.last_generation_at) AS last_activity_at
   FROM teachers te
     JOIN memberships m ON m.id = te.membership_id
     JOIN users u ON u.id = m.user_id
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT count(DISTINCT c.id)::integer AS classes_count,
            array_agg(DISTINCT su.name ORDER BY su.name) AS subjects
           FROM class_teachers ct
             JOIN classes c ON c.id = ct.class_id
             JOIN sections s ON s.id = c.section_id
             JOIN academic_years ay ON ay.id = s.academic_year_id
             JOIN courses co ON co.id = c.course_id
             JOIN subjects su ON su.id = co.subject_id
          WHERE ct.teacher_id = te.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date) AND c.deleted_at IS NULL AND s.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text AND co.deleted_at IS NULL AND su.deleted_at IS NULL AND NOT su.is_tutoria) cls ON true
     LEFT JOIN LATERAL ( SELECT count(DISTINCT le.id)::integer AS experiences_total,
            count(DISTINCT le.id) FILTER (WHERE le.status = 'planificada'::text)::integer AS experiences_confirmed,
            count(DISTINCT le.id) FILTER (WHERE le.status = 'borrador'::text)::integer AS experiences_draft,
            max(le.updated_at) AS last_experience_at
           FROM learning_experiences le
             JOIN academic_years ay ON ay.id = le.academic_year_id
             JOIN class_teachers ct ON ct.class_id = le.class_id
          WHERE ct.teacher_id = te.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND le.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) exp ON true
     LEFT JOIN LATERAL ( SELECT count(DISTINCT ec.id) FILTER (WHERE ec.accepted_at IS NOT NULL)::integer AS criteria_accepted,
            count(DISTINCT ec.id) FILTER (WHERE ec.accepted_at IS NULL)::integer AS criteria_pending,
            count(DISTINCT ec.id) FILTER (WHERE ec.proposed_by = 'mawta'::text)::integer AS criteria_from_mawta
           FROM evaluation_criteria ec
             JOIN learning_experiences le ON le.id = ec.experience_id
             JOIN academic_years ay ON ay.id = le.academic_year_id
             JOIN class_teachers ct ON ct.class_id = le.class_id
          WHERE ct.teacher_id = te.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND ec.deleted_at IS NULL AND ec.is_active AND le.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) crit ON true
     LEFT JOIN LATERAL ( SELECT count(DISTINCT a.id)::integer AS assessments_count
           FROM assessments a
             JOIN classes c ON c.id = a.class_id
             JOIN sections s ON s.id = c.section_id
             JOIN academic_years ay ON ay.id = s.academic_year_id
             JOIN class_teachers ct ON ct.class_id = a.class_id
          WHERE ct.teacher_id = te.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND a.deleted_at IS NULL AND (a.status = ANY (ARRAY['published'::text, 'closed'::text])) AND c.deleted_at IS NULL AND s.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) asmt ON true
     LEFT JOIN LATERAL ( SELECT count(*)::integer AS scores_recorded,
            max(sc_1.recorded_at) AS last_score_at
           FROM scores sc_1
             JOIN classes c ON c.id = sc_1.class_id
             JOIN sections s ON s.id = c.section_id
             JOIN academic_years ay ON ay.id = s.academic_year_id
          WHERE sc_1.recorded_by_id = te.id AND sc_1.superseded_at IS NULL AND sc_1.deleted_at IS NULL AND c.deleted_at IS NULL AND s.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) sc ON true
     LEFT JOIN LATERAL ( SELECT count(*)::integer AS voice_notes_count,
            count(*) FILTER (WHERE vn_1.recorded_at >= (now() - '30 days'::interval))::integer AS voice_notes_last_30d,
            max(vn_1.recorded_at) AS last_voice_note_at
           FROM voice_notes vn_1
             JOIN class_sessions cs ON cs.id = vn_1.session_id
             JOIN academic_years ay ON ay.id = cs.academic_year_id
          WHERE vn_1.teacher_id = te.id AND vn_1.deleted_at IS NULL AND cs.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) vn ON true
     LEFT JOIN LATERAL ( SELECT count(*) FILTER (WHERE cs.started_by_id = te.id)::integer AS sessions_started,
            count(*) FILTER (WHERE cs.attendance_taken_by_id = te.id)::integer AS attendance_sessions,
            max(GREATEST(cs.actual_start_at, cs.attendance_taken_at)) AS last_session_at
           FROM class_sessions cs
             JOIN academic_years ay ON ay.id = cs.academic_year_id
          WHERE (cs.started_by_id = te.id OR cs.attendance_taken_by_id = te.id) AND cs.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) ses ON true
     LEFT JOIN LATERAL ( SELECT count(*) FILTER (WHERE dc_1.status = 'final'::text)::integer AS conclusions_final,
            count(*) FILTER (WHERE dc_1.status = 'draft'::text)::integer AS conclusions_draft,
            max(dc_1.authored_at) AS last_conclusion_at
           FROM descriptive_conclusions dc_1
             JOIN academic_years ay ON ay.id = dc_1.academic_year_id
          WHERE dc_1.authored_by_id = te.id AND dc_1.superseded_at IS NULL AND dc_1.deleted_at IS NULL AND ay.deleted_at IS NULL AND ay.status = 'active'::text) dc ON true
     LEFT JOIN LATERAL ( SELECT count(*)::integer AS agent_generations_count,
            max(ag_1.created_at) AS last_generation_at
           FROM agent_generations ag_1
          WHERE ag_1.requested_by = te.id AND (ag_1.agent = ANY (ARRAY['planning'::text, 'conclusions'::text])) AND ag_1.status = 'completed'::text) ag ON true
  WHERE te.deleted_at IS NULL AND m.deleted_at IS NULL AND u.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="sessions",
        definition=r"""SELECT cs.id AS session_id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    cl.id AS class_id,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    titular.teacher_id,
    titular.display_name AS teacher,
    cs.session_date,
    cs.scheduled_start_at,
    cs.scheduled_end_at,
    cs.actual_start_at,
    cs.actual_end_at,
    cs.status,
    cs.topic,
    cs.attendance_taken_at,
    COALESCE(ar.records_count, 0) AS records_count,
    COALESCE(ar.bulk_records_count, 0) AS bulk_records_count,
    COALESCE(ar.absent_count, 0) AS absent_count,
    COALESCE(ar.late_count, 0) AS late_count
   FROM class_sessions cs
     JOIN classes cl ON cl.id = cs.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = cs.academic_year_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     LEFT JOIN terms t ON t.id = cs.term_id AND t.deleted_at IS NULL
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT te.id AS teacher_id,
            te.display_name
           FROM class_teachers ct
             JOIN teachers te ON te.id = ct.teacher_id
          WHERE ct.class_id = cl.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND te.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date)
          ORDER BY ct.starts_on DESC
         LIMIT 1) titular ON true
     LEFT JOIN LATERAL ( SELECT count(*)::integer AS records_count,
            count(*) FILTER (WHERE ar_1.source = 'bulk'::text)::integer AS bulk_records_count,
            count(*) FILTER (WHERE ar_1.status = 'absent'::text)::integer AS absent_count,
            count(*) FILTER (WHERE ar_1.status = 'late'::text)::integer AS late_count
           FROM attendance_records ar_1
          WHERE ar_1.session_id = cs.id AND ar_1.deleted_at IS NULL) ar ON true
  WHERE cs.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="scores",
        definition=r"""SELECT sc.id AS score_id,
    a.id AS assessment_id,
    a.title AS assessment_title,
    a.kind AS assessment_kind,
    a.value_scale,
    a.due_at,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    cl.id AS class_id,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    titular.display_name AS teacher,
    sc.status,
    sc.raw_value,
    sc.max_value,
    gsl.code AS scale_level,
    sc.feedback,
    sc.recorded_at
   FROM scores sc
     JOIN assessments a ON a.id = sc.assessment_id
     JOIN students st ON st.id = sc.student_id
     JOIN classes cl ON cl.id = sc.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN academic_years ay ON ay.id = s.academic_year_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     LEFT JOIN terms t ON t.id = sc.term_id AND t.deleted_at IS NULL
     LEFT JOIN grade_scale_levels gsl ON gsl.id = sc.scale_level_id AND gsl.deleted_at IS NULL
     CROSS JOIN school tn
     LEFT JOIN LATERAL ( SELECT te.display_name
           FROM class_teachers ct
             JOIN teachers te ON te.id = ct.teacher_id
          WHERE ct.class_id = cl.id AND ct.role = 'titular'::text AND ct.deleted_at IS NULL AND te.deleted_at IS NULL AND ct.starts_on <= (now() AT TIME ZONE tn.timezone)::date AND (ct.ends_on IS NULL OR ct.ends_on >= (now() AT TIME ZONE tn.timezone)::date)
          ORDER BY ct.starts_on DESC
         LIMIT 1) titular ON true
  WHERE sc.superseded_at IS NULL AND sc.deleted_at IS NULL AND a.deleted_at IS NULL AND (a.status = ANY (ARRAY['published'::text, 'closed'::text])) AND st.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND ay.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL""",
    ),
    PGView(
        schema="chat_api",
        signature="exemptions",
        definition=r"""SELECT ce.id AS exemption_id,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    su.code AS subject_code,
    su.name AS subject_name,
    su.sort_order AS subject_order,
    c.code AS competency_code,
    c.name AS competency_name,
    ce.reason,
    ce.document_ref,
    ce.authorized_at
   FROM competency_exemptions ce
     JOIN students st ON st.id = ce.student_id
     JOIN competencies c ON c.id = ce.competency_id
     JOIN subjects su ON su.id = c.subject_id
     JOIN academic_years ay ON ay.id = ce.academic_year_id
  WHERE ce.deleted_at IS NULL AND st.deleted_at IS NULL AND c.deleted_at IS NULL AND su.deleted_at IS NULL AND ay.deleted_at IS NULL""",
    ),
    PGView(
        schema="privacy",
        signature="pii_columns",
        definition=r"""SELECT n.nspname AS schema_name,
    c.relname AS table_name,
    a.attname AS column_name,
    format_type(a.atttypid, a.atttypmod) AS data_type,
        CASE
            WHEN d.description ~~ 'PII (menor y adulto)%'::text THEN 'minor_and_adult'::text
            WHEN d.description ~~ 'PII (menor)%'::text THEN 'minor'::text
            WHEN d.description ~~ 'PII (adulto)%'::text THEN 'adult'::text
            ELSE 'unclassified'::text
        END AS subject,
    NULLIF(TRIM(BOTH FROM "substring"(d.description, 'PII \([^)]*\):\s*([^.]*)'::text)), ''::text) AS category,
    d.description AS note
   FROM pg_class c
     JOIN pg_namespace n ON n.oid = c.relnamespace
     JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
     JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = a.attnum
  WHERE n.nspname = 'public'::name AND (c.relkind = ANY (ARRAY['r'::"char", 'p'::"char"])) AND d.description ~~ 'PII %'::text""",
    ),
    PGView(
        schema="privacy",
        signature="minor_data_tables",
        definition=r"""SELECT n.nspname AS schema_name,
    c.relname AS table_name,
    d.description AS note
   FROM pg_class c
     JOIN pg_namespace n ON n.oid = c.relnamespace
     JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = 0
  WHERE n.nspname = 'public'::name AND (c.relkind = ANY (ARRAY['r'::"char", 'p'::"char"])) AND d.description ~~ '%DATOS PERSONALES DE MENORES%'::text""",
    ),
    PGView(
        schema="privacy",
        signature="undeclared_student_references",
        definition=r"""SELECT c.relname AS table_name,
    a.attname AS column_name
   FROM pg_class c
     JOIN pg_namespace n ON n.oid = c.relnamespace
     JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
     LEFT JOIN pg_description d ON d.objoid = c.oid AND d.objsubid = 0
  WHERE n.nspname = 'public'::name AND (c.relkind = ANY (ARRAY['r'::"char", 'p'::"char"])) AND NOT c.relispartition AND a.attname = 'student_id'::name AND COALESCE(d.description, ''::text) !~~ '%DATOS PERSONALES DE MENORES%'::text AND c.relname <> 'events'::name""",
    ),
]
