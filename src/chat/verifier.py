"""The post-verifier of the chat's answers (CHAT_VERIFIER_ENABLED): the hard rules of the text,
checked in plain Python on the final draft before the director reads it.

A draft breaks a rule when it states a number that no tool result of the thread, no message of
the director and no calendar anchor holds (numeros), writes a Markdown table (tabla), lists people
in a numbered list (lista_de_personas), judges people (juicio) or invents a name for a level
(nombres_de_nivel; a quotation that copies a tool result, such as a teacher's voice note, is the
source's words and does not count). The rules are chat/answer_rules.py, the same functions the evaluation's checks
wrap, so the chat and the evaluation never disagree on what breaks one. Unasked suggestions are
not checked here: whether the director asked for them is a judgement, not a rule of the text.

The graph (chat/graph.py) holds the final draft, verifies it, and when it breaks a rule asks the
model once for the whole corrected answer with the instruction correction() writes. Two fixes need
no model: a numbered list of people becomes a bulleted one (unnumber_lists), and a repair that
keeps its draft and appends a «Corrección:» section is cut to the corrected answer
(strip_correction_preamble).
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from chat.answer_rules import (
    fix_block_position,
    invented_level_words,
    invented_numbers,
    judgements,
    markdown_table,
    numbered_people_line,
    promises_visual_block,
    wrong_block_position,
)
from chat.prompt import SchoolContext, calendar_anchor

Rule = Literal[
    "numeros",
    "tabla",
    "lista_de_personas",
    "juicio",
    "nombres_de_nivel",
    "promesa_de_bloque",
    "posicion_de_bloque",
]

# The numbers a correction names; the rest are counted.
MAX_LISTED_NUMBERS = 8

CLOSING = (
    "Do not call tools. Reply with the whole corrected answer in Spanish, with no preamble: "
    "only the answer the director reads, not the draft and not what changed."
)

# A numbered list line: "1. ", "2) ", with its indentation.
_NUMBERED_LINE = re.compile(r"(?m)^([ \t]*)\d+[.)][ \t]+")
# The start of a correction section a repair appended to its draft: "---" then "**Corrección:**",
# or a line "Respuesta corregida:".
_CORRECTION = re.compile(
    r"(?im)^[ \t]*(?:[-*_]{3,}[ \t]*\n\s*)?(?:\*\*|__|\*)?[ \t]*"
    r"(?:correcci[oó]n|respuesta corregida|versi[oó]n corregida)[ \t]*(?:\*\*|__|\*)?[ \t]*:"
    r"[ \t]*(?:\*\*|__|\*)?"
)
# Where the corrected answer starts after the explanation: "Lo corrijo así:", with or without
# its accents, at the end of a line or followed by the answer on the same line.
_REDONE = re.compile(
    r"(?i)(?:lo corrijo as[ií]|la corrijo as[ií]|lo correg[ií] as[ií]|queda as[ií]|"
    r"respuesta corregida|versi[oó]n corregida)"
    r"[ \t]*(?:\*\*|__)?[ \t]*(?::|\n)[ \t]*(?:\*\*|__)?[ \t]*"
)
# A paragraph that explains the correction instead of answering: it speaks of the fix itself.
_EXPLAINS = re.compile(
    r"(?i)\b(?:corrij|correg[ií]|no aparece|elimin[eé]|quit[eé]|reemplac[eé]|cambi[eé]|"
    r"el borrador|la herramienta)"
)


@dataclass(frozen=True)
class Violation:
    """One rule the draft breaks, with what breaks it: the numbers, the table's first row, the
    numbered line, the judgements or the invented level words."""

    rule: Rule
    items: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {"rule": self.rule, "items": list(self.items)}


def answer_sources(
    messages: Iterable[dict[str, Any]], school: str | SchoolContext | None
) -> tuple[list[str], list[str]]:
    """What a draft's figures may come from, read from the whole thread: the content of every tool
    message (the JSON the model read, the same text the evaluation reads; the state is never
    compacted, only the model's view of it), and the director's messages plus the calendar anchor
    of the school when it is a SchoolContext. Returns (results, sources)."""
    results: list[str] = []
    sources: list[str] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if message.get("role") == "tool":
            results.append(content)
        elif message.get("role") == "user":
            sources.append(content)
    if isinstance(school, SchoolContext):
        sources.append(calendar_anchor(school))
    return results, sources


def verify_answer(
    text: str,
    *,
    results: Iterable[str],
    sources: Iterable[str],
    has_block: bool = True,
) -> list[Violation]:
    """The rules `text` breaks, in a fixed order; an empty list when it breaks none.
    When `has_block` is False (no visual block was emitted or rescued for this turn), any
    affirmative claim that a chart, table or link appears below is flagged as
    `promesa_de_bloque`."""
    found: list[Violation] = []
    results = list(results)
    numbers = invented_numbers(text, results=results, sources=sources)
    if numbers:
        found.append(Violation("numeros", tuple(numbers)))
    row = markdown_table(text)
    if row is not None:
        found.append(Violation("tabla", (row,)))
    line = numbered_people_line(text)
    if line is not None:
        found.append(Violation("lista_de_personas", (line,)))
    judged = judgements(text)
    if judged:
        found.append(Violation("juicio", tuple(dict.fromkeys(judged))))
    words = invented_level_words(text, results=results)
    if words:
        found.append(Violation("nombres_de_nivel", tuple(words)))
    if not has_block:
        promised = promises_visual_block(text)
        if promised is not None:
            found.append(Violation("promesa_de_bloque", (promised,)))
    else:
        wrong_pos = wrong_block_position(text)
        if wrong_pos is not None:
            found.append(Violation("posicion_de_bloque", (wrong_pos,)))
    return found


def fix_local_rules(text: str, violations: Iterable[Violation]) -> str:
    """Apply deterministic local fixes that need no model call."""
    rules = {v.rule for v in violations}
    out = text
    if "lista_de_personas" in rules:
        out = unnumber_lists(out)
    if "posicion_de_bloque" in rules:
        out = fix_block_position(out)
    return out


def unnumber_lists(text: str) -> str:
    """The text with every numbered list line made a bullet ("1. Ana Ruiz" → "- Ana Ruiz"): the
    fix for lista_de_personas that needs no model."""
    return _NUMBERED_LINE.sub(r"\1- ", text)


def strip_correction_preamble(text: str) -> str:
    """A repair's answer without the draft and the explanation it kept before the corrected
    answer ("<draft> --- **Corrección:** <why>. Lo corrijo así: <answer>" → "<answer>"), or
    without the heading it put before it ("**Corrección:** <answer, in one or more
    paragraphs>" → "<answer>"). A first paragraph is dropped only when it explains the fix
    (_EXPLAINS); an answer is never cut. The text as it is when it has no correction section, or
    when nothing would be left after it."""
    m = _CORRECTION.search(text)
    if m is None:
        return text
    tail = text[m.end() :].strip()
    if (redone := _REDONE.search(tail)) is not None:
        kept = tail[redone.end() :]
    else:
        parts = re.split(r"\n\s*\n", tail, maxsplit=1)
        first, rest = parts[0], (parts[1] if len(parts) == 2 else "")
        kept = rest if _EXPLAINS.search(first) else tail
    kept = kept.strip()
    return kept or text


def _quoted(items: Iterable[str]) -> str:
    return ", ".join(f'"{item}"' for item in items)


def _numbers_line(numbers: tuple[str, ...]) -> str:
    listed = ", ".join(numbers[:MAX_LISTED_NUMBERS])
    rest = len(numbers) - MAX_LISTED_NUMBERS
    if rest > 0:
        listed += f" and {rest} more"
    return (
        f"- These numbers are in no tool result and in none of the director's messages: {listed}. "
        "Copy every figure exactly as a tool result gives it; never compute, round or estimate "
        "one. Remove each figure you cannot copy, or describe it without a number."
    )


def correction(violations: Iterable[Violation]) -> str:
    """The instruction the model reads to correct its draft: one concrete line per broken rule,
    in English like the system prompt, closing with CLOSING."""
    lines = ["Your draft answer breaks these rules:"]
    for violation in violations:
        items = violation.items
        if violation.rule == "numeros":
            lines.append(_numbers_line(items))
        elif violation.rule == "tabla":
            lines.append(
                f"- It has a Markdown table, starting with the line {_quoted(items)}. Never write "
                "Markdown tables: give the figures in sentences or a short list."
            )
        elif violation.rule == "lista_de_personas":
            lines.append(
                f"- It lists people in a numbered list, as in the line {_quoted(items)}. Never "
                "number people: name them in one line, by section and surname as the tools give "
                "them."
            )
        elif violation.rule == "juicio":
            lines.append(
                f"- It judges people: {_quoted(items)}. Never rank, praise or criticise students "
                "or teachers as people; state what the data shows."
            )
        elif violation.rule == "promesa_de_bloque":
            lines.append(
                f"- It claims a chart, table or link is visible below ({_quoted(items)}), but no "
                "visual block was emitted for this answer. Remove any reference to a chart, table "
                "or link below and state the answer cleanly in text."
            )
        elif violation.rule == "posicion_de_bloque":
            lines.append(
                f"- It says the visual block appears above ({_quoted(items)}), but charts, tables "
                "and links always render below your text. Replace 'arriba' with 'abajo' or 'a "
                "continuación'."
            )
        else:
            lines.append(
                f"- It uses level names that do not exist: {_quoted(items)}. The only levels are "
                "AD (Logro destacado), A (Logro esperado), B (En proceso) and C (En inicio)."
            )
    lines.append("Change only what breaks these rules; keep the rest of the answer as it is.")
    lines.append(CLOSING)
    return "\n".join(lines)
