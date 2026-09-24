"""What a rule can read.

Rules stay simple JSON; the domain knowledge lives here, in tested Python. The
context is built from the candidate's *confirmed* profile only
(apps.candidates.services.confirmed_profile), plus derived values that would be
painful to express in JSON Logic: the highest education level as a rank, the
best score per language test, CEFR levels as numbers.

``VARIABLES`` documents every path a researcher may use. The staff API serves
it to the rule editor, and the tests check that every documented path exists.
"""

from __future__ import annotations

from datetime import date

EDUCATION_RANK = {
    "secondary": 1,
    "vocational": 2,
    "diploma": 3,
    "bachelor": 4,
    "master": 5,
    "doctorate": 6,
    "other": 0,
}
CEFR_RANK = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}

VARIABLES: dict[str, str] = {
    "today": "Today's date, YYYY-MM-DD.",
    "nationality": "ISO code of the candidate's nationality, e.g. NG.",
    "nationalities": "Every nationality the candidate holds (list).",
    "age": "Age in whole years.",
    "marital_status": "single, married, partnered, divorced or widowed.",
    "dependants": "Number of dependants.",
    "partner_accompanying": "Will a partner come too? (true/false)",
    "savings_band": "under_1m, 1m_5m, 5m_15m, 15m_40m or over_40m (naira).",
    "previous_refusals": "Any previous visa refusal? (true/false)",
    "open_to_study": "Willing to study first? (true/false)",
    "open_to_retrain": "Willing to retrain? (true/false)",
    "months_of_experience": "Total months of confirmed work, overlaps counted once.",
    "education.highest_rank": "0 other, 1 secondary, 2 vocational, 3 diploma, 4 bachelor, 5 master, 6 doctorate.",
    "education.has_degree": "Holds a bachelor's degree or higher (true/false).",
    "tests.IELTS": "Best IELTS overall band (number).",
    "tests.IELTS_UKVI": "Best IELTS for UKVI overall band (number).",
    "tests.TOEFL": "Best TOEFL iBT total (number).",
    "tests.PTE": "Best PTE Academic overall (number).",
    "tests.DUOLINGO": "Best Duolingo English Test score (number).",
    "tests.CELPIP": "Best CELPIP overall (number).",
    "english.cefr_rank": "Best English level as a number: A1=1 … C2=6, native=7.",
    "german.cefr_rank": "Best German level as a number (A1=1 … C2=6, native=7).",
    "french.cefr_rank": "Best French level as a number.",
    "occupation.system": "Classification of the chosen occupation, e.g. soc2020.",
    "occupation.code": "The chosen occupation code.",
    "occupation.codes": "Codes for the chosen occupation in every system (object of lists).",
    "offer.exists": "Does the candidate have a job offer? (unknown until B9/B14 record offers)",
    "offer.salary": "Offered annual salary, in the destination's currency.",
    "offer.sponsor_licensed": "Is the employer a licensed sponsor? (true/false)",
    "offer.shortage_occupation": "Is the offered job on the destination's shortage list? (true/false)",
    "education.uk_degree_on_student_visa": "Completed a UK degree on a Student visa? (unknown until tracked)",
    "study_offer.cas": "Holds a UK Confirmation of Acceptance for Studies? (unknown until B13/B14 record offers)",
    "study_offer.i20": "Holds a US Form I-20? (unknown until B13/B14 record offers)",
}


def _best_scores(test_scores: list[dict]) -> dict[str, float]:
    best: dict[str, float] = {}
    for score in test_scores:
        try:
            value = float(score["overall"])
        except (KeyError, TypeError, ValueError):
            continue  # "B2" style overalls are captured via language levels
        test = score["test"]
        best[test] = max(best.get(test, value), value)
    return best


def _language_rank(languages: list[dict], name: str) -> int | None:
    ranks = [
        CEFR_RANK.get(str(language.get("level") or ""), 0)
        for language in languages
        if (language.get("language") or "").strip().lower() == name
    ]
    return max(ranks) if ranks else None


def build(profile: dict, *, today: date, offer: dict | None = None) -> dict:
    """Flatten a confirmed profile into the variables in ``VARIABLES``.

    Values the candidate hasn't given are left out (not ``None``), so the
    evaluator reads them as UNKNOWN: "we don't know yet", not "no".
    """
    questionnaire = profile.get("questionnaire", {})
    education = profile.get("education", [])
    tests = _best_scores(profile.get("test_scores", []))
    languages = profile.get("languages", [])
    occupation = profile.get("occupation")

    context: dict = {
        "today": today.isoformat(),
        "months_of_experience": profile["derived"]["months_of_experience"],
    }
    for field in (
        "nationality",
        "age",
        "marital_status",
        "dependants",
        "partner_accompanying",
        "savings_band",
        "previous_refusals",
        "open_to_study",
        "open_to_retrain",
    ):
        value = questionnaire.get(field)
        if value is not None:
            context[field] = value
    nationalities = [
        n for n in (questionnaire.get("nationality"), questionnaire.get("second_nationality")) if n
    ]
    if nationalities:
        context["nationalities"] = nationalities

    if education:
        highest = max(EDUCATION_RANK.get(entry.get("level"), 0) for entry in education)
        context["education"] = {"highest_rank": highest, "has_degree": highest >= EDUCATION_RANK["bachelor"]}

    if tests:
        context["tests"] = tests

    for language, key in (("english", "english"), ("german", "german"), ("french", "french")):
        rank = _language_rank(languages, language)
        if rank is not None:
            context[key] = {"cefr_rank": rank}

    if occupation:
        codes = {occupation["system"]: [occupation["code"]], **occupation.get("mapped", {})}
        context["occupation"] = {"system": occupation["system"], "code": occupation["code"], "codes": codes}

    if offer:
        context["offer"] = {key: value for key, value in offer.items() if value is not None}
    return context
