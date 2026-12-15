"""Automatic document validation.

A wrong document is bounced back to the student before it reaches the human
review queue, and the per-type standard it is checked against is derived once
(by the model) and then reused deterministically for every later upload.

These are service-level tests on purpose: they exercise the validation logic
directly, so they do not depend on the HTTP layer (which redirects under the
suite's DEBUG=False settings).
"""

import pytest

from apps.applications import validation
from apps.applications.models import DocumentStandard
from apps.applications.services import generate_checklist


def _item(application, label="Passport"):
    checklist = generate_checklist(application)
    return checklist.items.get(label=label)


@pytest.fixture
def llm_off(settings):
    """Force the model off, so derivation takes the deterministic keyword path
    and no test can reach the network even with a key in the environment."""
    settings.AI_LLM_BACKEND = "vercel"
    settings.AI_GATEWAY_API_KEY = ""
    return settings


@pytest.mark.django_db
class TestMatching:
    def test_a_strong_keyword_alone_passes(self):
        standard = DocumentStandard(
            key="passport",
            strong_keywords=["passport no"],
            supporting_keywords=["nationality", "date of birth"],
            min_supporting=2,
        )
        assert validation.matches_standard("Passport No AB1234567 issued Abuja", standard) is True

    def test_supporting_keywords_need_the_threshold(self):
        standard = DocumentStandard(
            key="passport",
            strong_keywords=[],
            supporting_keywords=["nationality", "date of birth", "sex"],
            min_supporting=2,
        )
        assert validation.matches_standard("Nationality: Nigerian. Date of birth: 2000.", standard) is True
        assert validation.matches_standard("Nationality only, nothing else here.", standard) is False

    def test_an_empty_standard_defers_to_a_human(self):
        standard = DocumentStandard(key="x", strong_keywords=[], supporting_keywords=[], min_supporting=2)
        assert validation.matches_standard("literally anything at all", standard) is True

    def test_a_substring_is_not_a_match(self):
        standard = DocumentStandard(
            key="cv", strong_keywords=["cv"], supporting_keywords=[], min_supporting=1
        )
        assert validation.matches_standard("great customer service record", standard) is False
        assert validation.matches_standard("please find my cv attached", standard) is True


@pytest.mark.django_db
class TestCheckDocument:
    def test_a_wrong_document_is_rejected_with_a_reason(self, application):
        item = _item(application)
        DocumentStandard.objects.create(
            key="passport",
            label="Passport",
            strong_keywords=["passport no"],
            supporting_keywords=["nationality", "date of birth"],
            min_supporting=2,
            reject_hint="Please upload your international passport data page.",
            source=DocumentStandard.Source.SEED,
        )
        content = b"ACME BANK\nStatement of account\nClosing balance: 5000\n" * 3
        ok, reason = validation.check_document(item, content, "text/plain")
        assert ok is False
        assert "passport" in reason.lower()

    def test_the_right_document_is_accepted(self, application):
        item = _item(application)
        DocumentStandard.objects.create(
            key="passport",
            label="Passport",
            strong_keywords=["passport no"],
            supporting_keywords=["nationality", "date of birth"],
            min_supporting=1,
            reject_hint="Please upload your passport.",
            source=DocumentStandard.Source.SEED,
        )
        content = b"Federal Republic of Nigeria\nPassport No A01234567\nNationality Nigerian\n" * 2
        ok, reason = validation.check_document(item, content, "text/plain")
        assert ok is True
        assert reason == ""

    def test_an_unreadable_image_passes_straight_to_review(self, application):
        item = _item(application)
        ok, reason = validation.check_document(item, b"\xff\xd8\xff\xe0 raw jpeg bytes here", "image/jpeg")
        assert ok is True
        assert reason == ""
        # We do not burn a standard derivation on a file we could not read.
        assert not DocumentStandard.objects.filter(key="passport").exists()


@pytest.mark.django_db
class TestStandardDerivation:
    def test_keyword_fallback_when_the_model_is_off(self, application, llm_off):
        item = _item(application)
        standard = validation.standard_for(item)
        assert standard.source == DocumentStandard.Source.FALLBACK
        assert "passport" in standard.supporting_keywords
        # Reused, never re-derived.
        again = validation.standard_for(item)
        assert again.pk == standard.pk
        assert DocumentStandard.objects.filter(key="passport").count() == 1

    def test_the_fallback_is_lenient_but_still_catches_a_clear_mismatch(self, application, llm_off):
        item = _item(application)
        ok, _reason = validation.check_document(
            item, b"Passport No A12345, nationality Nigerian, issued in Abuja.", "text/plain"
        )
        assert ok is True
        bad_ok, bad_reason = validation.check_document(
            item, b"Shopping list: milk, bread, eggs and butter to buy today.", "text/plain"
        )
        assert bad_ok is False
        assert bad_reason

    def test_the_model_is_called_once_then_the_standard_is_cached(self, application, settings):
        from apps.core.llm import FakeLlm

        settings.AI_LLM_BACKEND = "fake"
        fake = FakeLlm.reset()
        fake.script(
            validation.PURPOSE,
            {
                "strong_keywords": ["passport no"],
                "supporting_keywords": ["nationality", "date of birth"],
                "min_supporting": 2,
                "reject_hint": "Upload your passport data page.",
            },
        )
        item = _item(application)

        standard = validation.standard_for(item)
        assert standard.source == DocumentStandard.Source.LLM
        assert standard.strong_keywords == ["passport no"]

        validation.standard_for(item)  # a second upload of the same type
        assert len(fake.calls(validation.PURPOSE)) == 1
        assert DocumentStandard.objects.filter(key="passport").count() == 1
