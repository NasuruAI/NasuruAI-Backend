"""apps.rules.logic — three-valued JSON Logic. No database needed."""

import pytest

from apps.rules.logic import UNKNOWN, LogicError, evaluate, truth, validate


def ev(logic, data=None, value=None):
    return evaluate(logic, data or {}, value).value


def test_missing_data_is_unknown_not_false():
    assert ev({"var": "offer.salary"}) is UNKNOWN
    assert ev({">=": [{"var": "offer.salary"}, 41700]}) is UNKNOWN
    assert ev({">=": [{"var": "offer.salary"}, 41700]}, {"offer": {"salary": 50000}}) is True


def test_an_unanswered_question_is_unknown_not_falsy():
    assert ev({"==": [{"var": "previous_refusals"}, False]}, {"previous_refusals": None}) is UNKNOWN


def test_kleene_and_or():
    known_false = {"==": [1, 2]}
    known_true = {"==": [1, 1]}
    unknown = {"var": "x"}
    assert ev({"and": [known_false, unknown]}) is False  # false dominates
    assert ev({"and": [known_true, unknown]}) is UNKNOWN
    assert ev({"or": [known_true, unknown]}) is True  # true dominates
    assert ev({"or": [known_false, unknown]}) is UNKNOWN
    assert ev({"!": [unknown]}) is UNKNOWN


def test_rule_values_are_read_through_dollar_value():
    logic = {">=": [{"var": "offer.salary"}, {"var": "$value"}]}
    assert ev(logic, {"offer": {"salary": 41700}}, value=41700) is True
    assert ev(logic, {"offer": {"salary": 41699}}, value=41700) is False


def test_comparisons_coerce_numeric_strings_and_order_dates():
    assert ev({">=": [{"var": "tests.IELTS"}, 6.5]}, {"tests": {"IELTS": "7.0"}}) is True
    assert ev({"<": ["2021-03", "2022-01"]}) is True
    assert ev({"<=": [18, {"var": "age"}, 35]}, {"age": 29}) is True  # between
    assert ev({"<": [1, {"var": "age"}, 10]}, {"age": 10}) is False
    assert ev({"==": ["5", 5]}) is True
    assert ev({"===": ["5", 5]}) is False
    assert ev({">": ["abc", 3]}) is UNKNOWN  # incomparable is unknown, never a crash


def test_if_in_and_arithmetic():
    assert ev({"if": [{"var": "married"}, "family", "single"]}, {"married": True}) == "family"
    assert ev({"if": [{"var": "married"}, "family", "single"]}) is UNKNOWN
    assert ev({"in": ["NG", {"var": "nationalities"}]}, {"nationalities": ["NG", "GB"]}) is True
    assert ev({"+": [1, 2, 3]}) == 6
    assert ev({"/": [1, 0]}) is UNKNOWN
    assert ev({"max": [{"var": "a"}, 3]}, {"a": 7}) == 7
    assert ev({"cat": ["B", 2]}) == "B2"


def test_array_quantifiers_are_three_valued():
    tests = [{"test": "IELTS", "overall": 7}, {"test": "TOEFL", "overall": None}]
    assert ev({"some": [{"var": "tests"}, {">=": [{"var": "overall"}, 6.5]}]}, {"tests": tests}) is True
    assert ev({"all": [{"var": "tests"}, {">=": [{"var": "overall"}, 6.5]}]}, {"tests": tests}) is UNKNOWN
    assert ev({"none": [{"var": "tests"}, {">": [{"var": "overall"}, 9]}]}, {"tests": tests}) is UNKNOWN
    assert ev({"all": [[], True]}) is False
    assert ev({"count": [{"var": "tests"}]}, {"tests": tests}) == 2


def test_missing_lists_what_we_do_not_know():
    assert ev({"missing": ["age", "nationality"]}, {"age": 30}) == ["nationality"]
    assert ev({"missing_some": [1, ["a", "b"]]}, {"b": 1}) == []


def test_every_read_is_recorded_for_the_trace():
    result = evaluate({"and": [{">=": [{"var": "age"}, 18]}, {"var": "offer.salary"}]}, {"age": 30})
    assert result.reads == {"age": 30, "offer.salary": None}


def test_reads_inside_array_items_are_not_confused_with_top_level_vars():
    result = evaluate(
        {"some": [{"var": "tests"}, {">=": [{"var": "overall"}, 6]}]}, {"tests": [{"overall": 7}]}
    )
    assert "overall" not in result.reads


def test_validation_rejects_unknown_operators_and_deep_nesting():
    validate({"and": [{">=": [{"var": "age"}, 18]}]})
    with pytest.raises(LogicError):
        validate({"eval": ["import os"]})
    with pytest.raises(LogicError):
        validate({"==": [1, 1], "!=": [1, 2]})
    deep = 1
    for _ in range(70):
        deep = {"!": [deep]}
    with pytest.raises(LogicError):
        validate(deep)
    with pytest.raises(LogicError):
        ev({"exec": [1]})


def test_truthiness_follows_json_logic():
    assert truth([]) is False and truth([0]) is True
    assert truth("") is False and truth("0") is True
    assert truth(0) is False and truth(None) is False
    assert truth(UNKNOWN) is UNKNOWN
