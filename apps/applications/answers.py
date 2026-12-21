"""Questions a checklist item asks, and checking a student's answers to them.

A requirement that needs structured answers (a questionnaire, or the score
that goes with a test certificate) carries a ``data_spec``:

    {"fields": [
        {"key": "highest_qualification", "label": "Highest qualification",
         "type": "select", "options": ["SSCE", "OND", "HND", "Bachelor's"]},
        {"key": "graduation_year", "label": "Year you graduated", "type": "number"},
        {"key": "visa_refusals", "label": "Ever been refused a visa?", "type": "boolean"},
        {"key": "gap_explanation", "label": "Explain any gaps", "type": "textarea",
         "required": false, "help": "Leave blank if there are none."}
    ]}

A bare list of fields is accepted too. ``type`` is one of :data:`TYPES` (text
by default); fields are required unless ``"required": false``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from rest_framework.exceptions import ValidationError

TYPES = ("text", "textarea", "number", "date", "select", "boolean")
MAX_TEXT = 5000


def questions(spec) -> list[dict]:
    """The spec's fields, normalised; anything malformed is left out."""
    fields = spec.get("fields") if isinstance(spec, dict) else spec
    found = []
    for field in fields or []:
        if not isinstance(field, dict) or not field.get("key") or not field.get("label"):
            continue
        kind = field.get("type") if field.get("type") in TYPES else "text"
        found.append(
            {
                "key": str(field["key"]),
                "label": str(field["label"]),
                "type": kind,
                "required": field.get("required", True) is not False,
                "options": [str(option) for option in field.get("options") or []] if kind == "select" else [],
                "help": str(field.get("help") or ""),
            }
        )
    return found


def _clean(field: dict, value):
    kind = field["type"]
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        raise ValueError("Answer yes or no.")
    if kind == "number":
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Enter a number.") from exc
        return int(number) if number == number.to_integral_value() else float(number)
    text = str(value).strip()
    if kind == "date":
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise ValueError("Enter a date as YYYY-MM-DD.") from exc
    if kind == "select" and text not in field["options"]:
        raise ValueError("Choose one of the options.")
    if len(text) > MAX_TEXT:
        raise ValueError(f"Keep this under {MAX_TEXT} characters.")
    return text


def clean_answers(spec, data: dict) -> dict:
    """Answers to the spec's questions, checked and typed; raises a
    ``ValidationError`` keyed by question (top level, so clients map each
    message to its field). Unknown keys are dropped."""
    errors: dict[str, list[str]] = {}
    cleaned: dict = {}
    for field in questions(spec):
        value = data.get(field["key"])
        if value is None or (isinstance(value, str) and not value.strip()):
            if field["required"]:
                errors[field["key"]] = ["This question needs an answer."]
            continue
        try:
            cleaned[field["key"]] = _clean(field, value)
        except ValueError as exc:
            errors[field["key"]] = [str(exc)]
    if errors:
        raise ValidationError(errors)
    return cleaned
