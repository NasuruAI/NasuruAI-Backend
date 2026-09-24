"""Seed data for the points schemes.

Transcribed from the official criteria pages as understood in September 2026.
**Not yet checked by a researcher**: ``seed_points`` stores them unverified, so
every result says "awaiting re-verification" until someone compares each table
with its source and verifies it. Change a figure here only to fix a
transcription error; real changes are new versions through the staff API.

Keys are strings throughout (JSON has no integer keys).
"""

CA_CRS_SOURCE = (
    "https://www.canada.ca/en/immigration-refugees-citizenship/services/immigrate-canada/"
    "express-entry/check-score/crs-criteria.html"
)
DE_OPPORTUNITY_CARD_SOURCE = (
    "https://www.make-it-in-germany.com/en/visa-residence/types/job-search-opportunity-card"
)
GB_SKILLED_WORKER_SOURCE = "https://www.gov.uk/skilled-worker-visa"

CA_CRS = {
    "age": {
        "single": {
            "18": 99,
            "19": 105,
            "20": 110,
            "21": 110,
            "22": 110,
            "23": 110,
            "24": 110,
            "25": 110,
            "26": 110,
            "27": 110,
            "28": 110,
            "29": 110,
            "30": 105,
            "31": 99,
            "32": 94,
            "33": 88,
            "34": 83,
            "35": 77,
            "36": 72,
            "37": 66,
            "38": 61,
            "39": 55,
            "40": 50,
            "41": 39,
            "42": 28,
            "43": 17,
            "44": 6,
        },
        "spouse": {
            "18": 90,
            "19": 95,
            "20": 100,
            "21": 100,
            "22": 100,
            "23": 100,
            "24": 100,
            "25": 100,
            "26": 100,
            "27": 100,
            "28": 100,
            "29": 100,
            "30": 95,
            "31": 90,
            "32": 85,
            "33": 80,
            "34": 75,
            "35": 70,
            "36": 65,
            "37": 60,
            "38": 55,
            "39": 50,
            "40": 45,
            "41": 35,
            "42": 25,
            "43": 15,
            "44": 5,
        },
    },
    "education": {
        "single": {
            "none": 0,
            "secondary": 30,
            "one_year": 90,
            "two_year": 98,
            "bachelor": 120,
            "two_or_more": 128,
            "master": 135,
            "doctorate": 150,
        },
        "spouse": {
            "none": 0,
            "secondary": 28,
            "one_year": 84,
            "two_year": 91,
            "bachelor": 112,
            "two_or_more": 119,
            "master": 126,
            "doctorate": 140,
        },
    },
    "first_language_per_ability": {
        "single": {"4": 6, "5": 6, "6": 9, "7": 17, "8": 23, "9": 31, "10": 34},
        "spouse": {"4": 6, "5": 6, "6": 8, "7": 16, "8": 22, "9": 29, "10": 32},
    },
    "second_language_per_ability": {"5": 1, "6": 1, "7": 3, "8": 3, "9": 6, "10": 6},
    "second_language_max": {"single": 24, "spouse": 22},
    "canadian_work": {
        "single": {"0": 0, "1": 40, "2": 53, "3": 64, "4": 72, "5": 80},
        "spouse": {"0": 0, "1": 35, "2": 46, "3": 56, "4": 63, "5": 70},
    },
    "spouse_education": {
        "none": 0,
        "secondary": 2,
        "one_year": 6,
        "two_year": 7,
        "bachelor": 8,
        "two_or_more": 9,
        "master": 10,
        "doctorate": 10,
    },
    "spouse_language_per_ability": {"5": 1, "6": 1, "7": 3, "8": 3, "9": 5, "10": 5},
    "spouse_canadian_work": {"0": 0, "1": 5, "2": 7, "3": 8, "4": 9, "5": 10},
    "transferability": {
        "education_language": {
            "clb7": {"one_year_plus": 13, "two_or_more_or_master": 25},
            "clb9": {"one_year_plus": 25, "two_or_more_or_master": 50},
        },
        "education_canadian_work": {
            "1": {"one_year_plus": 13, "two_or_more_or_master": 25},
            "2": {"one_year_plus": 25, "two_or_more_or_master": 50},
        },
        "foreign_work_language": {"1_2": {"clb7": 13, "clb9": 25}, "3": {"clb7": 25, "clb9": 50}},
        "foreign_work_canadian_work": {"1_2": {"1": 13, "2": 25}, "3": {"1": 25, "2": 50}},
        "education_cap": 50,
        "foreign_work_cap": 50,
        "total_cap": 100,
    },
    "additional": {
        "provincial_nomination": 600,
        "french_nclc7_english_clb4_or_less": 25,
        "french_nclc7_english_clb5_plus": 50,
        "canadian_study_1_2": 15,
        "canadian_study_3_plus": 30,
        "sibling": 15,
    },
    # IELTS General Training → CLB, per ability: the lowest score giving each level.
    "ielts_to_clb": {
        "10": {"listening": 8.5, "reading": 8.0, "writing": 7.5, "speaking": 7.5},
        "9": {"listening": 8.0, "reading": 7.0, "writing": 7.0, "speaking": 7.0},
        "8": {"listening": 7.5, "reading": 6.5, "writing": 6.5, "speaking": 6.5},
        "7": {"listening": 6.0, "reading": 6.0, "writing": 6.0, "speaking": 6.0},
        "6": {"listening": 5.5, "reading": 5.0, "writing": 5.5, "speaking": 5.5},
        "5": {"listening": 5.0, "reading": 4.0, "writing": 5.0, "speaking": 5.0},
        "4": {"listening": 4.5, "reading": 3.5, "writing": 4.0, "speaking": 4.0},
    },
}

DE_OPPORTUNITY_CARD = {
    "threshold": 6,
    "partial_recognition": 4,
    "shortage_occupation": 1,
    "experience": {"two_in_last_five": 2, "five_in_last_seven": 3},
    "german": {"A2": 1, "B1": 2, "B2": 3, "C1": 3, "C2": 3, "native": 3},
    "english_c1_or_better": 1,
    "age": {"under_35": 2, "35_to_40": 1},
    "previous_stay_in_germany": 1,
    "partner_also_eligible": 1,
}

GB_SKILLED_WORKER = {
    "threshold": 70,
    "mandatory": {"sponsored_offer": 20, "skill_level": 20, "english_b2": 10},
    "tradeable": {"salary_general": 20, "salary_new_entrant": 20},
    # Salary thresholds are NOT repeated here: they are read from the published
    # gb-skilled-worker rules, so a threshold exists in exactly one place.
    "rule_route": "gb-skilled-worker",
    "rule_keys": {"salary_general": "salary_general", "salary_new_entrant": "salary_new_entrant"},
}
