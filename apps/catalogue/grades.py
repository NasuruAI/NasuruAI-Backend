"""Converting a candidate's degree result for admissions (M4-2).

Two conversions, both shown to the candidate with their working (principle A4):

* **UK degree class.** West African universities use the same class names as
  the UK (First, Second Class Upper, …), and UK admissions pages compare them
  class for class. A CGPA on the Nigerian 5-point scale maps to a class by the
  NUC bands.
* **German grade** by the *modified Bavarian formula*, which German
  universities and uni-assist use for foreign grades:
  ``1 + 3 × (best − yours) / (best − lowest pass)``, clamped to 1.0–4.0.

Both are indicative: a university may convert differently, and we say so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

#: UK classes, best first. The index is the rank used for comparisons.
UK_CLASSES = ["first", "2:1", "2:2", "third", "pass"]
UK_LABELS: dict[str | None, str] = {
    "first": "First",
    "2:1": "Upper second (2:1)",
    "2:2": "Lower second (2:2)",
    "third": "Third",
    "pass": "Pass",
}

#: NUC bands on the 5-point CGPA scale (lower bound of each class).
NUC_5_POINT = [
    (Decimal("4.50"), "first"),
    (Decimal("3.50"), "2:1"),
    (Decimal("2.40"), "2:2"),
    (Decimal("1.50"), "third"),
    (Decimal("1.00"), "pass"),
]
#: Lowest passing CGPA by scale, for the Bavarian formula.
LOWEST_PASS = {Decimal("5"): Decimal("1.0"), Decimal("4"): Decimal("1.0"), Decimal("7"): Decimal("1.0")}

_CLASS_WORDS = [
    (re.compile(r"\bfirst\b|\b1st\b", re.I), "first"),
    # "2:1" and "2.1" only as a standalone token: never the "21" inside "3.21/4".
    (
        re.compile(
            r"second\s+class\s*\(?\s*upper|\bupper\s+second|2nd\s+class\s+upper|(?<![\d.])2\s*[:.]\s*1(?![\d.])",
            re.I,
        ),
        "2:1",
    ),
    (
        re.compile(
            r"second\s+class\s*\(?\s*lower|\blower\s+second|2nd\s+class\s+lower|(?<![\d.])2\s*[:.]\s*2(?![\d.])",
            re.I,
        ),
        "2:2",
    ),
    (re.compile(r"\bthird\b|\b3rd\b", re.I), "third"),
    (re.compile(r"\bpass\b", re.I), "pass"),
]
_CGPA = re.compile(r"(\d+(?:\.\d+)?)\s*(?:/|out of|on a|of)\s*(\d+(?:\.\d+)?)", re.I)


@dataclass
class Converted:
    source_text: str
    uk_class: str | None = None  # key into UK_CLASSES
    german_grade: Decimal | None = None
    cgpa: Decimal | None = None
    scale: Decimal | None = None
    working: str = ""

    def as_dict(self) -> dict:
        return {
            "as_written": self.source_text,
            "uk_class": self.uk_class,
            "uk_class_label": UK_LABELS.get(self.uk_class or "", None),
            "german_grade": str(self.german_grade) if self.german_grade is not None else None,
            "cgpa": str(self.cgpa) if self.cgpa is not None else None,
            "scale": str(self.scale) if self.scale is not None else None,
            "working": self.working,
            "indicative": True,
        }


def bavarian(value: Decimal, best: Decimal, lowest: Decimal) -> Decimal:
    grade = 1 + 3 * (best - value) / (best - lowest)
    grade = min(Decimal("4.0"), max(Decimal("1.0"), grade))
    return grade.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def convert(grade_text: str | None) -> Converted:
    text = (grade_text or "").strip()
    result = Converted(source_text=text)
    if not text:
        result.working = "No grade recorded on your degree."
        return result
    steps = []
    match = _CGPA.search(text)
    if match:
        cgpa, scale = Decimal(match.group(1)), Decimal(match.group(2))
        if Decimal("0") < cgpa <= scale and scale in LOWEST_PASS:
            result.cgpa, result.scale = cgpa, scale
            lowest = LOWEST_PASS[scale]
            result.german_grade = bavarian(cgpa, scale, lowest)
            steps.append(
                f"German grade = 1 + 3 × ({scale} − {cgpa}) / ({scale} − {lowest}) = {result.german_grade}"
            )
            if scale == Decimal("5"):
                result.uk_class = (
                    next(cls for bound, cls in NUC_5_POINT if cgpa >= bound)
                    if cgpa >= Decimal("1.00")
                    else None
                )
                if result.uk_class:
                    steps.append(f"CGPA {cgpa}/5 is in the NUC band for {UK_LABELS[result.uk_class]}")
    for pattern, cls in _CLASS_WORDS:
        if pattern.search(text):
            if result.uk_class is None:
                result.uk_class = cls
                steps.append(f"“{text}” reads as {UK_LABELS[cls]} by its class name")
            break
    if result.german_grade is None and result.uk_class is not None:
        # Without a CGPA, the class's NUC band gives a range; use its lower bound, the cautious choice.
        bound = next(bound for bound, cls in NUC_5_POINT if cls == result.uk_class)
        result.german_grade = bavarian(bound, Decimal("5"), Decimal("1.0"))
        steps.append(
            f"No CGPA given: the lowest CGPA for that class ({bound}/5) gives a German grade of {result.german_grade}"
        )
    result.working = "; ".join(steps) or f"We couldn't read “{text}” as a class or a CGPA."
    return result


def meets_uk_class(candidate: str | None, required: str) -> bool | None:
    if candidate is None:
        return None
    return UK_CLASSES.index(candidate) <= UK_CLASSES.index(required)


def meets_german_grade(candidate: Decimal | None, required: Decimal) -> bool | None:
    """German grades: lower is better."""
    if candidate is None:
        return None
    return candidate <= required
