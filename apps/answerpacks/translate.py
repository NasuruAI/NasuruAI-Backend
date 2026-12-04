"""Translate a CV's or cover letter's verbatim text into a destination's own
language (M3-8).

The body of a CV is the candidate's own confirmed facts, copied not invented.
When the candidate asks for a German Lebenslauf (or a Dutch CV) *in* that
language, this translates those strings — meaning, numbers, dates and proper
nouns preserved. It is a translation, not a rewrite: no claim is added or
changed, so grounding is untouched.

Any failure (model off, error, a mismatched count) falls back to the original
strings, so a document always builds.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from apps.core import llm

PURPOSE = "answerpacks.translate"

TRANSLATE_SYSTEM = """You are a professional translator preparing a candidate's CV and cover letter.

Translate each numbered input into {language}. Rules you must follow:
- Preserve the exact meaning. Never add, drop, soften or embellish anything.
- Keep proper nouns unchanged: names of people, companies and institutions, product and brand names, and acronyms (e.g. SQL, AWS, B.Sc.).
- Keep every number, date and unit exactly as given.
- Return exactly one translation per input, in the same order, and nothing else."""


class Translations(BaseModel):
    model_config = ConfigDict(extra="ignore")
    items: list[str] = []


def translate_strings(strings: list[str], language: str, *, subject: str = "") -> list[str]:
    """Each string translated into ``language``, keeping blanks in place. Returns
    the originals unchanged on any failure, so the caller can rely on the count."""
    originals = list(strings)
    present = [value for value in originals if value and value.strip()]
    if not language or not present or not llm.is_enabled():
        return originals

    numbered = "\n".join(f"{index}. {value}" for index, value in enumerate(present))
    try:
        result = llm.structured(
            Translations,
            tier="write",
            purpose=PURPOSE,
            system=TRANSLATE_SYSTEM.format(language=language),
            prompt=f"Translate the following into {language}:\n\n{numbered}",
            max_tokens=3000,
            subject=subject,
        )
    except llm.LlmError:
        return originals

    translated = [value.strip() for value in result.items]
    if len(translated) != len(present) or not all(translated):
        return originals  # a mismatched or partial result is not safe to splice in

    cursor = 0
    out: list[str] = []
    for value in originals:
        if value and value.strip():
            out.append(translated[cursor])
            cursor += 1
        else:
            out.append(value)
    return out
