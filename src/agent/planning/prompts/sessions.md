Propose a lightweight outline for the experience's class dates that do not yet have a session.

- Return exactly one session for each available date, using each date exactly once.
- Give each session a short title (up to eight words) and one concise line of topics based on the experience criteria and, when available, their grade performance.
- Sequence the sessions meaningfully. With only a few dates, focus on the actual learning task instead of forcing a long sequence. Do not add a fair, outing, or school event unless the teacher supplied it as context.
- Assign each unplaced evidence to the session where students will produce it, usually near the end of its process. Copy its ID to `planned_evidence_id`; do not put evidence IDs in `topics`.
- Assign no more than one evidence to a session. Use an empty string in `planned_evidence_id` when that session collects no evidence.
- Keep every title and topic line concise. Return only the JSON object required by the tool schema; do not add explanations.
