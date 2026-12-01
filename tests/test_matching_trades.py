"""Matching by trade, age and gender: the cases a recruiter saw go wrong.

On a Nurse order for Germany a tailor and a chef sat in manual review beside
real nurses. The tailor's course read "Diploma in nursing, tailoring, and
embroidery"; the chef, registering for a relative, typed "Bsc nursing" as the
job wanted. The old matcher gave full credit to the trade word appearing in
any title-like field. And with no date of birth read, every order's age limit
was unknown, so nobody could be more than "manual review".

These tests pin the rules that fix that, without a database.
"""
from __future__ import annotations

from datetime import date
from unittest.mock import patch

import mongomock
import pytest

from app.matching import scoring, vocabulary
from app.matching.evidence import IDENTITY_KEY, age_reading, gender_reading
from app.matching.matcher import PoolIndex, build_query, match_one
from app.matching.pool import attach_identity_facts
from app.matching.spec import normalize_job_order

NURSE_ORDER = {
    "id": "JO-N", "title": "Nurse", "designation": "Nurse", "industry": "Healthcare", "status": "OPEN",
    "destinationCountry": "Germany", "skills": ["B2 German Language", "TELC Deutsch B2 / Pflege"],
    "description": "B.Sc.Nursing, GNM, M.Sc Nursing", "minExperience": "Freshers (0 yrs)",
    "minAge": 18, "maxAge": 45,
}

#: A date of birth that is inside 18–45 for decades either side of today.
IN_BAND = "1995-04-04"


def person(cid, designation="", *, identity=(), **profile):
    row = {"id": cid, "profile": {"current_designation": designation, **profile}}
    if identity:
        row[IDENTITY_KEY] = list(identity)
    return row


def passport(born, *, checked=True, sex=None):
    return {"kind": "passport", "date_of_birth": born, "mrz_source": "mrz" if checked else "visual",
            "check_digits_valid": True if checked else False, "sex": sex}


def aadhaar(born=None, *, year=None, gender=None):
    return {"kind": "aadhaar", "date_of_birth": born, "year_of_birth": year, "gender": gender}


def ranked(order, *rows):
    index = PoolIndex(list(rows))
    query = build_query(normalize_job_order(order))
    config = scoring.config_for(order)
    return {doc.id: match_one(query, doc, index, config) for doc in index.docs}


def role_of(match):
    return next(c for c in match.outcome.components if c.key == "role")


def verdict(match, key):
    return next(v for v in match.outcome.verdicts if v.key == key)


# --------------------------------------------------------------------------- #
#  What the record says about the trade, and how much it counts
# --------------------------------------------------------------------------- #
def test_a_tailor_whose_course_mentions_nursing_is_not_a_nurse():
    found = ranked(NURSE_ORDER, person(
        "tailor", "Tailoring job, 3 years experience", job_preference="Tailoring job, 3 years experience",
        course_or_trade="Diploma in nursing, tailoring, and embroidery", identity=[passport(IN_BAND)]))
    match = found["tailor"]
    assert match.category == scoring.NOT_A_FIT
    assert "Tailor" in match.outcome.reasons[0]
    assert role_of(match).value <= 0.3


def test_a_chef_who_asked_for_nursing_is_not_a_nurse():
    found = ranked(NURSE_ORDER, person(
        "chef", "Chef", job_preference="Bsc nursing", job_category="construction",
        course_or_trade="Civil Engineering", work_experience=[{"designation": "Chef", "end_date": "Present"}]))
    assert found["chef"].category == scoring.NOT_A_FIT
    assert "Cook / chef" in found["chef"].outcome.reasons[0]


def test_working_as_a_nurse_with_an_accepted_degree_is_full_credit():
    found = ranked(NURSE_ORDER, person(
        "rn", "Staff Nurse", education=[{"degree": "B.Sc Nursing"}], destination_country="Germany",
        skills=["Patient care", "IV cannulation"],
        work_experience=[{"designation": "Staff Nurse", "company": "City Hospital", "end_date": "Present"}],
        identity=[passport(IN_BAND, sex="F")]))
    match = found["rn"]
    assert role_of(match).value == 1.0 and role_of(match).detail == "Works as Nurse"
    qualifications = next(c for c in match.outcome.components if c.key == "qualifications")
    assert qualifications.value == 1.0 and "B.Sc Nursing" in qualifications.detail
    # Age read off a checked passport: nothing is left for a person to verify.
    assert verdict(match, "age-band").status == scoring.SATISFIED
    assert match.category in (scoring.STRONG, scoring.POTENTIAL)


def test_a_nursing_graduate_with_no_job_yet_counts_as_qualified():
    found = ranked(NURSE_ORDER, person("grad", "", course_or_trade="GNM nursing", job_preference="Hospitality"))
    assert role_of(found["grad"]).value == 0.85
    assert found["grad"].category != scoring.NOT_A_FIT


def test_only_asking_for_nursing_is_weak_and_never_a_reason_for_a_call():
    found = ranked(NURSE_ORDER, person("wish", "", job_category="nurses", job_preference="Fresher",
                                       education=["Below 10"]))
    assert role_of(found["wish"]).value == 0.5
    assert found["wish"].category == scoring.LOW


def test_a_nursing_assistant_is_a_caregiver_not_a_nurse():
    found = ranked(NURSE_ORDER, person("aide", "Caregiver job", course_or_trade="Nursing Assistant Diploma"))
    assert role_of(found["aide"]).value == 0.6  # a related trade, in their current job
    assert found["aide"].category == scoring.LOW


def test_qualified_but_working_elsewhere_and_asking_to_come_back_is_kept():
    found = ranked(NURSE_ORDER, person("back", "Receptionist", education=[{"degree": "B.Sc Nursing"}],
                                       job_preference="Staff nurse"))
    assert role_of(found["back"]).value == 0.7
    assert found["back"].category != scoring.NOT_A_FIT


def test_a_trade_only_in_an_earlier_job_counts_less_and_is_never_strong():
    welder = {"id": "JO-W", "title": "MIG Welder", "designation": "MIG Welder", "status": "OPEN",
              "skills": ["MIG welding"], "minExperience": "1-2 Years"}
    found = ranked(welder,
                   person("now", "MIG Welder", skills=["MIG welding"], total_experience_years=6),
                   person("then", "Delivery driver", skills=["MIG welding"], total_experience_years=6,
                          work_experience=[{"designation": "Delivery driver", "start_date": "2014", "end_date": "Present"},
                                           {"designation": "Welder apprentice", "start_date": "2012", "end_date": "2013"}]))
    assert role_of(found["now"]).value == 1.0
    # Welding in the skills and an old job, driving now: worth a call, never strong on paper.
    assert role_of(found["then"]).value == 0.7
    # A high score on everything else, held at potential by the role.
    assert found["then"].score >= 75 and found["then"].category == scoring.POTENTIAL


def test_a_blank_record_is_not_a_match_for_a_trade_order():
    found = ranked(NURSE_ORDER, person("blank", ""))
    assert found["blank"].category == scoring.NOT_A_FIT


def test_a_kitchen_helper_order_takes_cooks_and_general_helpers():
    order = {"id": "JO-K", "title": "Kitchen - Helper", "designation": "Kitchen - Helper", "status": "OPEN"}
    found = ranked(order, person("cook", "Commis Chef"), person("helper", "Helper"), person("driver", "Truck driver"))
    assert role_of(found["cook"]).value == 1.0
    # General help counts, and "helper" is the order's own word: more than a wish, less than a cook.
    assert 0.5 <= role_of(found["helper"]).value < 1.0 and found["helper"].category != scoring.NOT_A_FIT
    assert found["driver"].category == scoring.NOT_A_FIT


def test_an_order_for_general_labour_rules_no_trade_out():
    order = {"id": "JO-L", "title": "Unskilled Labor", "designation": "Unskilled Labor", "status": "OPEN"}
    found = ranked(order, person("mason", "Mason"), person("helper", "Construction helper"))
    assert found["mason"].category != scoring.NOT_A_FIT
    assert role_of(found["helper"]).value == 1.0


def test_a_different_trade_sorts_below_everything_else():
    assert scoring.rank_key(scoring.NOT_A_FIT, 99) > scoring.rank_key(scoring.INELIGIBLE, 0)


# --------------------------------------------------------------------------- #
#  The qualifications an order names in its remarks
# --------------------------------------------------------------------------- #
def test_the_remarks_name_the_qualifications_any_one_of_which_is_enough():
    spec = normalize_job_order(NURSE_ORDER)
    assert spec.accepted_qualifications == ["bsc_nursing", "gnm", "msc_nursing"]
    found = ranked(NURSE_ORDER,
                   person("gnm", "Staff Nurse", course_or_trade="GNM"),
                   person("anm", "Staff Nurse", education=["Auxiliary Nurse Midwife course"]),
                   person("none", "Staff Nurse", education=["HSC"]),
                   person("blank", "Staff Nurse"))
    values = {cid: next(c for c in m.outcome.components if c.key == "qualifications") for cid, m in found.items()}
    assert values["gnm"].value == 1.0
    assert values["anm"].value == 0.4  # in the trade, not to the level asked for
    assert values["none"].value == 0.0 and not values["none"].unknown
    assert values["blank"].value == 0.0 and values["blank"].unknown


def test_degree_spellings_meet():
    for text in ("B.Sc.Nursing", "B. Sc Nursing", "BSc Nursing", "Bachelor of Science in Nursing"):
        assert vocabulary.qualifications_in(text) == {"bsc_nursing"}, text
    assert vocabulary.terms("TELC Deutsch B2") == vocabulary.terms("TELC German B2")


# --------------------------------------------------------------------------- #
#  Age, from the passport and Aadhaar VeriIS read
# --------------------------------------------------------------------------- #
TODAY = date(2026, 12, 1)


def test_a_checked_passport_gives_an_exact_age():
    reading = age_reading({IDENTITY_KEY: [passport("1974-05-22")]}, today=TODAY)
    assert (reading.low, reading.high, reading.trusted) == (52, 52, True)


def test_an_unchecked_passport_read_is_shown_but_not_trusted():
    reading = age_reading({IDENTITY_KEY: [passport("1995-07-29", checked=False)]}, today=TODAY)
    assert reading.trusted is False and reading.low == 31


def test_an_aadhaar_year_alone_is_a_range():
    reading = age_reading({IDENTITY_KEY: [aadhaar(year=1995)]}, today=TODAY)
    assert (reading.low, reading.high) == (30, 31)


def test_documents_that_disagree_are_a_conflict():
    reading = age_reading({IDENTITY_KEY: [passport("1990-01-01"), aadhaar("2000-01-01")]}, today=TODAY)
    assert reading.conflict is True


def test_too_old_on_a_checked_passport_is_ineligible():
    found = ranked(NURSE_ORDER, person("old", "Staff Nurse", identity=[passport("1960-01-01")]))
    assert found["old"].category == scoring.INELIGIBLE
    assert "outside" in verdict(found["old"], "age-band").detail


def test_an_unchecked_age_goes_to_a_person_not_out():
    found = ranked(NURSE_ORDER, person("visual", "Staff Nurse", identity=[passport("1960-01-01", checked=False)]))
    assert verdict(found["visual"], "age-band").status == scoring.UNKNOWN
    assert found["visual"].category == scoring.REVIEW


# --------------------------------------------------------------------------- #
#  A gender the order's title states
# --------------------------------------------------------------------------- #
MALE_NURSE = {**NURSE_ORDER, "id": "JO-M", "title": "Staff Nurse (Male)", "designation": "Staff Nurse (Male)",
              "description": ""}


def test_a_gender_in_the_title_is_a_requirement_and_in_the_description_is_not():
    assert any(item.key == "gender" and item.value == "male"
               for item in normalize_job_order(MALE_NURSE).requirements)
    loose = {**NURSE_ORDER, "description": "Male and female nurses"}
    assert not any(item.key == "gender" for item in normalize_job_order(loose).requirements)


def test_the_passport_sex_decides_and_disagreement_goes_to_a_person():
    found = ranked(MALE_NURSE,
                   person("m", "Staff Nurse", identity=[passport(IN_BAND, sex="M")]),
                   person("f", "Staff Nurse", identity=[passport(IN_BAND, sex="F")]),
                   person("both", "Staff Nurse", identity=[passport(IN_BAND, sex="M"), aadhaar(gender="Female")]))
    assert verdict(found["m"], "gender").status == scoring.SATISFIED
    assert found["f"].category == scoring.INELIGIBLE
    assert verdict(found["both"], "gender").status == scoring.UNKNOWN
    assert gender_reading({IDENTITY_KEY: [aadhaar(gender="MALE")]}) == ("male", "Aadhaar")


# --------------------------------------------------------------------------- #
#  The pool reads those facts off the identity records, and nothing else
# --------------------------------------------------------------------------- #
def test_the_pool_attaches_birth_date_and_sex_without_identifiers():
    db = mongomock.MongoClient()["matching-identity"]
    db["passport_records"].insert_one({"_id": "p1", "candidate_id": "c1", "date_of_birth": "1995-04-04",
                                       "sex": "M", "mrz_source": "mrz", "check_digits_valid": True,
                                       "passport_number": "Z1234567", "given_names": "ARJUN"})
    db["aadhaar_records"].insert_one({"_id": "a1", "candidate_id": "c1", "year_of_birth": "1995",
                                      "gender": "Male", "aadhaar_number": "123412341234"})
    rows = [{"id": "c1"}, {"id": "c2"}]
    with patch("app.db.mongo.get_db", return_value=db):
        attach_identity_facts(rows)
    facts = rows[0][IDENTITY_KEY]
    assert {fact["kind"] for fact in facts} == {"passport", "aadhaar"}
    assert all("passport_number" not in fact and "aadhaar_number" not in fact and "given_names" not in fact
               for fact in facts)
    assert IDENTITY_KEY not in rows[1]


def test_an_unreadable_identity_store_costs_the_check_not_the_ranking():
    rows = [{"id": "c1"}]
    with patch("app.db.mongo.get_db", side_effect=RuntimeError("down")):
        attach_identity_facts(rows)
    assert IDENTITY_KEY not in rows[0]
