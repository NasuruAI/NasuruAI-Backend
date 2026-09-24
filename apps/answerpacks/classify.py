"""What kind of question is this field? (M3-3)

Plain rules on the label, the field name and the type. Order matters: the
sensitive categories are tested first, so "Will you now or in the future
require sponsorship?" is never mistaken for a yes/no eligibility question the
system could answer (M3-6).
"""

from __future__ import annotations

import re

from .models import FormField

C = FormField.Category
T = FormField.Type

_RULES: list[tuple[str, re.Pattern]] = [
    (
        C.SPONSORSHIP,
        re.compile(
            r"sponsor|visa|right to work|authori[sz]ed to work|work (permit|authori[sz]ation)|"
            r"legally (able|eligible|permitted) to work|eligible to work|immigration",
            re.I,
        ),
    ),
    (
        C.CRIMINAL,
        re.compile(r"criminal|convict|offen[cs]e|background check|dbs check|police (check|record)", re.I),
    ),
    (
        C.EQUAL_OPPORTUNITIES,
        re.compile(
            r"\bgender\b|\bsex\b|pronoun|\brace\b|ethnic|veteran|disabilit|sexual orientation|"
            r"demographic|self[- ]identify|religio|transgender|caste|age range|equal opportunit",
            re.I,
        ),
    ),
    (
        C.SALARY,
        re.compile(
            r"salary|compensation|pay expectation|expected pay|desired pay|remuneration|rate expectation",
            re.I,
        ),
    ),
    (
        C.NOTICE,
        re.compile(
            r"notice period|start date|available to start|earliest (date|start)|when can you start|availability",
            re.I,
        ),
    ),
    (
        C.CONTACT,
        re.compile(
            r"e-?mail|phone|mobile|linkedin|github|website|portfolio|twitter|\burl\b|address|city|"
            r"location|country of residence|where are you (based|located)",
            re.I,
        ),
    ),
    (
        C.PERSONAL,
        re.compile(
            r"first name|last name|full name|^name$|preferred name|surname|given name|family name", re.I
        ),
    ),
    (
        C.WORK_HISTORY,
        re.compile(
            r"current (company|employer|title|role|position)|years of (relevant )?experience|"
            r"most recent (employer|title)|job title",
            re.I,
        ),
    ),
    (
        C.EDUCATION,
        re.compile(
            r"degree|school|university|college|education|qualification|graduat|field of study|major", re.I
        ),
    ),
]
# In a one-line box only an unmistakable essay question is written for;
# "How did you hear about us?" is not one.
_FREE_TEXT = re.compile(r"\b(why|describe|tell us|explain|motivat|cover letter)", re.I)


def classify(label: str, key: str, field_type: str) -> str:
    text = f"{label} {key.replace('_', ' ')}"
    if field_type == T.FILE:
        return C.FILE_UPLOAD
    for category, pattern in _RULES:
        if pattern.search(text):
            return category
    if field_type == T.TEXTAREA or (field_type == T.TEXT and _FREE_TEXT.search(label)):
        return C.FREE_TEXT
    if field_type in (T.BOOLEAN, T.SELECT) and re.search(
        r"^(do|does|are|have|has|can|will|would|is)\b", label.strip(), re.I
    ):
        return C.ELIGIBILITY
    return C.OTHER


def section_for(category: str, default: str = "Application") -> str:
    if category == C.EQUAL_OPPORTUNITIES:
        return "Equal opportunities"
    return default
