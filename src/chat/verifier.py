"""The post-verifier of the chat's answers (CHAT_VERIFIER_ENABLED): the hard rules of the text,
checked in plain Python on the final draft before the director reads it.

A draft breaks a rule when it states a number that no tool result of the thread, no message of
the director and no calendar anchor holds (numeros), writes a Markdown table (tabla), lists people
in a numbered list (lista_de_personas), judges people (juicio) or invents a name for a level
(nombres_de_nivel). The rules are chat/answer_rules.py, the same functions the evaluation's checks
wrap, so the chat and the evaluation never disagree on what breaks one. Unasked suggestions are
not checked here: whether the director asked for them is a judgement, not a rule of the text.

The graph (chat/graph.py) holds the final draft, verifies it, and when it breaks a rule asks the
model once for the whole corrected answer with the instruction correction() writes.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from chat.answer_rules import (
    invented_level_words,
    invented_numbers,
    judgements,
    markdown_table,
    numbered_people_line,
)
from chat.prompt import SchoolContext, calendar_anchor

Rule = Literal["numeros", "tabla", "lista_de_personas", "juicio", "nombres_de_nivel"]

# The numbers a correction names; the rest are counted.
MAX_LISTED_NUMBERS = 8

CLOSING = "Do not call tools. Reply with the whole corrected answer in Spanish, with no preamble."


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


def verify_answer(text: str, *, results: Iterable[str], sources: Iterable[str]) -> list[Violation]:
    """The rules `text` breaks, in a fixed order; an empty list when it breaks none."""
    found: list[Violation] = []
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
    words = invented_level_words(text)
    if words:
        found.append(Violation("nombres_de_nivel", tuple(words)))
    return found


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
        else:
            lines.append(
                f"- It uses level names that do not exist: {_quoted(items)}. The only levels are "
                "AD (Logro destacado), A (Logro esperado), B (En proceso) and C (En inicio)."
            )
    lines.append("Change only what breaks these rules; keep the rest of the answer as it is.")
    lines.append(CLOSING)
    return "\n".join(lines)
