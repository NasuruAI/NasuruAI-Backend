"""The funds checker (M5-3, US-502): bank statements against a visa's
maintenance-funds rule, before the officer sees them.

The model only *reads* each statement into dated lines and balances. Every
judgement is plain arithmetic, shown with its numbers:

* **Coverage** — the longest run of consecutive days the statements cover,
  against the rule's period (e.g. 28 days for the UK).
* **Lowest balance** — the lowest end-of-day balance in the most recent
  period, against the required amount (converted, with the rate and date).
* **Large deposits** — credits big enough to prompt "where did this come from?".
* **Age** — how long ago the statements end, against the rule's limit.
* **Account holder** — whether the account is in the candidate's name.

The rule's numbers come from researcher-maintained, sourced data: the route's
proof-of-funds ``RouteCost`` and the facts ``funds.<route>.days`` and
``funds.<route>.max_age_days``. Missing ones are said, never guessed. The
output is information, not advice, and links to the official guidance.
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta
from decimal import Decimal

from django.utils import timezone
from pydantic import BaseModel, ConfigDict

from apps.core import document_text, llm
from apps.core.llm import LlmPermanentError

PURPOSE = "candidates.read_statement"


class Line(BaseModel):
    model_config = ConfigDict(extra="ignore")
    date: str
    description: str = ""
    amount: float | None = None
    balance: float | None = None


class Statement(BaseModel):
    model_config = ConfigDict(extra="ignore")
    account_holder: str | None = None
    bank: str | None = None
    currency: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    opening_balance: float | None = None
    closing_balance: float | None = None
    lines: list[Line] = []


SYSTEM_PROMPT = """You read bank statements for Nasuru AI's funds checker. Copy what the statement prints; never estimate or fill gaps.

- account_holder: the name on the account, exactly as printed. bank: the bank's name. currency: the ISO code (NGN, GBP, EUR, USD…).
- period_start and period_end: the statement period, as YYYY-MM-DD.
- opening_balance and closing_balance: as printed, as numbers without currency symbols or thousands separators.
- lines: every transaction row in order: date (YYYY-MM-DD), description, amount (positive for money in, negative for money out) and the running balance after it, when the statement shows one.
- If this is not a bank statement, return an empty list of lines and no period."""


def read_statement(document, candidate, content: bytes) -> dict:
    """``content`` is the decrypted file, read (and logged) by the caller.

    The statement's text is pulled out in code first; only the text is sent to the
    model. A statement with no text layer (a scan or photo) raises a permanent
    error, which the caller turns into "upload a clearer copy or the bank's PDF".
    """
    text = document_text.extract_text(content, document.content_type)
    if not text.has_text:
        raise LlmPermanentError(f"No text layer in {document.original_filename!r} ({document.content_type}).")
    parsed = llm.structured(
        Statement,
        tier="extract",
        purpose=PURPOSE,
        system=SYSTEM_PROMPT,
        max_tokens=16000,
        prompt=f"Read this statement, given as text.\n\n{text.as_prompt()}",
        subject=f"candidate:{candidate.pk}",
    )
    return parsed.model_dump(mode="json")


# ---------------------------------------------------------------------------
# The arithmetic
# ---------------------------------------------------------------------------


def _day(value: str | None) -> date | None:
    try:
        return date.fromisoformat((value or "")[:10])
    except ValueError:
        return None


def daily_balances(statement: dict) -> dict[date, Decimal]:
    """End-of-day balance for every day of the statement's period, carrying the
    balance forward over days without transactions."""
    start, end = _day(statement.get("period_start")), _day(statement.get("period_end"))
    known: dict[date, Decimal] = {}
    for line in statement.get("lines", []):
        day = _day(line.get("date"))
        if day is not None and line.get("balance") is not None:
            known[day] = Decimal(str(line["balance"]))  # the last row of a day is its closing balance
    if start is None or end is None:
        if not known:
            return {}
        start, end = min(known), max(known)
    balance = (
        Decimal(str(statement["opening_balance"])) if statement.get("opening_balance") is not None else None
    )
    days, current = {}, start
    while current <= end:
        balance = known.get(current, balance)
        if balance is not None:
            days[current] = balance
        current += timedelta(days=1)
    return days


def longest_run(days: set[date]) -> tuple[date, date] | None:
    if not days:
        return None
    ordered = sorted(days)
    best = run = (ordered[0], ordered[0])
    for day in ordered[1:]:
        run = (run[0], day) if day == run[1] + timedelta(days=1) else (day, day)
        if (run[1] - run[0]) > (best[1] - best[0]):
            best = run
    return best


def _result(check: str, outcome: str, detail: str, **numbers) -> dict:
    return {
        "check": check,
        "outcome": outcome,
        "detail": detail,
        **{k: str(v) if isinstance(v, Decimal) else v for k, v in numbers.items()},
    }


def analyse(
    statements: list[dict],
    *,
    holder_names: list[str],
    required: Decimal | None,
    required_currency: str,
    days_needed: int | None,
    max_age_days: int | None,
    convert=None,
    today: date | None = None,
) -> dict:
    """Pure: the same statements and rule always give the same answer."""
    today = today or timezone.localdate()
    currencies = {(s.get("currency") or "").upper() for s in statements if s.get("currency")}
    balances: dict[date, Decimal] = {}
    credits = []
    for statement in statements:
        balances.update(daily_balances(statement))
        credits += [
            (line, _day(line.get("date")))
            for line in statement.get("lines", [])
            if (line.get("amount") or 0) > 0
        ]
    results = []

    run = longest_run(set(balances))
    run_days = (run[1] - run[0]).days + 1 if run else 0
    if not balances or run is None:
        results.append(
            _result("coverage", "unknown", "We couldn't read any dated balances from these statements.")
        )
    elif days_needed is None:
        results.append(
            _result(
                "coverage",
                "unknown",
                f"Your statements cover {run_days} consecutive days. We don't "
                "have this route's required period on record yet.",
                days=run_days,
            )
        )
    else:
        ok = run_days >= days_needed
        results.append(
            _result(
                "coverage",
                "pass" if ok else "fail",
                f"Your statements cover {run_days} consecutive days ({run[0]:%d %b} to {run[1]:%d %b %Y}); "
                f"the rule asks for {days_needed}.",
                days=run_days,
                needed=days_needed,
            )
        )

    currency = currencies.pop() if len(currencies) == 1 else ""
    window = sorted(balances)[-(days_needed or len(balances)) :] if balances else []
    lowest = min((balances[d] for d in window), default=None)
    if lowest is None:
        results.append(_result("lowest_balance", "unknown", "No balances to compare."))
    elif required is None:
        results.append(
            _result(
                "lowest_balance",
                "unknown",
                f"Your lowest balance was {lowest:,.2f} {currency}. We don't "
                "have this route's required amount on record yet.",
                lowest=lowest,
            )
        )
    elif not currency:
        results.append(
            _result(
                "lowest_balance",
                "unknown",
                "The statements are in more than one currency (or none is shown).",
            )
        )
    else:
        needed: Decimal | None
        needed, rate_note = required, ""
        if currency != required_currency.upper():
            converted = convert(required, required_currency, currency) if convert else None
            if converted is None:
                results.append(
                    _result(
                        "lowest_balance",
                        "unknown",
                        f"We have no {required_currency}→{currency} rate to compare with.",
                    )
                )
                needed = None
            else:
                needed, rate_note = converted
        if needed is not None:
            ok = lowest >= needed
            results.append(
                _result(
                    "lowest_balance",
                    "pass" if ok else "fail",
                    f"Your lowest end-of-day balance was {lowest:,.2f} {currency}; the rule needs {needed:,.2f} {currency}"
                    f"{rate_note} held throughout.",
                    lowest=lowest,
                    needed=needed,
                )
            )

    typical = statistics.median(balances.values()) if balances else Decimal("0")
    threshold = max(Decimal(str(typical)) * Decimal("0.25"), (required or Decimal("0")) * Decimal("0.2"))
    large = [
        {
            "date": day.isoformat() if day else None,
            "amount": str(Decimal(str(line["amount"]))),
            "description": (line.get("description") or "")[:120],
        }
        for line, day in credits
        if threshold and Decimal(str(line["amount"])) >= threshold
    ]
    if large:
        results.append(
            _result(
                "large_deposits",
                "warn",
                f"{len(large)} large deposit(s). Officers often ask where such money came from: keep evidence "
                "of the source (salary slips, sale receipts, a gift letter).",
                deposits=large,
            )
        )
    else:
        results.append(_result("large_deposits", "pass", "No sudden large deposits."))

    last = max(balances) if balances else None
    if last is None:
        results.append(_result("age", "unknown", "We couldn't find when the statements end."))
    else:
        age = (today - last).days
        if max_age_days is None:
            results.append(
                _result(
                    "age",
                    "unknown",
                    f"Your statements end {age} days ago. We don't have this route's limit on record yet.",
                    days_old=age,
                )
            )
        else:
            ok = age <= max_age_days
            results.append(
                _result(
                    "age",
                    "pass" if ok else "fail",
                    f"Your statements end {age} days ago; the rule accepts up to {max_age_days}.",
                    days_old=age,
                )
            )

    holders = {(s.get("account_holder") or "").strip() for s in statements if s.get("account_holder")}
    wanted = {part.lower() for name in holder_names for part in name.split() if len(part) > 1}
    mismatched = [h for h in holders if not wanted & {part.lower().strip(",.") for part in h.split()}]
    if not holders:
        results.append(_result("account_holder", "unknown", "We couldn't read the account holder's name."))
    elif mismatched:
        results.append(
            _result(
                "account_holder",
                "warn",
                f"The account is held by {mismatched[0]}, not you. If a parent or sponsor holds it, you'll "
                "need proof of your relationship and their written consent: check the rule.",
                holders=sorted(holders),
            )
        )
    else:
        results.append(_result("account_holder", "pass", "The account is in your name."))

    outcomes = {r["outcome"] for r in results if r["check"] in ("coverage", "lowest_balance", "age")}
    verdict = "falls_short" if "fail" in outcomes else "cant_tell" if "unknown" in outcomes else "meets"
    return {"verdict": verdict, "checks": results, "currency": currency}
