"""apps.answerpacks.translate: a CV's or cover letter's copied-across facts
turned into a destination's own language, with a safe fallback to the original
text on any failure (M3-8). These are pure unit tests: no model, no database.
"""

from apps.answerpacks.translate import PURPOSE, translate_strings
from apps.core.llm import LlmPermanentError


def test_a_blank_language_returns_the_originals_without_calling_the_model(fake_llm):
    strings = ["Data Analyst", "Built SQL reporting for branch performance"]
    assert translate_strings(strings, "") == strings
    assert fake_llm.calls(PURPOSE) == []


def test_nothing_is_sent_when_there_is_no_real_text(fake_llm):
    assert translate_strings(["", "   "], "German") == ["", "   "]
    assert fake_llm.calls(PURPOSE) == []


def test_nothing_is_sent_when_the_model_is_off(settings):
    settings.AI_LLM_BACKEND, settings.AI_GATEWAY_API_KEY = "vercel", ""
    assert translate_strings(["Data Analyst"], "German") == ["Data Analyst"]


def test_blanks_are_kept_in_place_and_only_real_text_is_translated(fake_llm):
    fake_llm.script(PURPOSE, {"items": ["Datenanalyst", "SQL-Reporting aufgebaut"]})
    out = translate_strings(["Data Analyst", "", "Built SQL reporting"], "German")
    assert out == ["Datenanalyst", "", "SQL-Reporting aufgebaut"]
    # Exactly one batched call, carrying only the two non-blank strings.
    assert len(fake_llm.calls(PURPOSE)) == 1


def test_a_model_error_falls_back_to_the_originals(fake_llm):
    fake_llm.script(PURPOSE, LlmPermanentError("gateway down"))
    strings = ["Data Analyst", "Built SQL reporting"]
    assert translate_strings(strings, "German") == strings


def test_a_wrong_count_is_not_spliced_in(fake_llm):
    # One translation for two inputs: unsafe to align, so keep the originals.
    fake_llm.script(PURPOSE, {"items": ["Datenanalyst"]})
    strings = ["Data Analyst", "Built SQL reporting"]
    assert translate_strings(strings, "German") == strings


def test_a_partly_empty_result_is_not_spliced_in(fake_llm):
    # The model dropped one string (returned a blank): don't trust the batch.
    fake_llm.script(PURPOSE, {"items": ["Datenanalyst", ""]})
    strings = ["Data Analyst", "Built SQL reporting"]
    assert translate_strings(strings, "German") == strings
