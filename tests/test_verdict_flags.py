"""The verdict over the score: one pure function per flag, compute_verdict, the repeat matching and the
sort. All numbers, names and places are fictional (the real floor and experience live in the private
profile)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from job_hunter import geo, repeats, scoring, verdict
from job_hunter.profile import parse_profile
from job_hunter.schema_extract import from_dict, with_requirements_from

NOW = datetime(2030, 6, 15, 12, 0, tzinfo=timezone.utc)
ELIG = geo.parse_eligibility({"home_markets": [{"names": ["freedonia", "фридония"]}]})
RUB_FLOOR, EUR_FLOOR = 200_000.0, 2_000.0


# --- salary --------------------------------------------------------------------

@pytest.mark.parametrize("lo,hi,cur", [
    (90_000, 120_000, "RUB"),        # the top of the range
    (110_000, 110_000, "RUB"),       # a single amount
    (None, 150_000, "RUB"),          # "up to"
    (900, 1_500, "EUR"),
    (100_000, 190_000, "rub"),        # currency case does not matter
])
def test_salary_below_floor(lo, hi, cur):
    f = scoring.salary_below_floor_flag(lo, hi, cur, RUB_FLOOR, EUR_FLOOR, "llm")
    assert f is not None and f.code == "salary_below_floor" and f.kind == scoring.FLAG_BLOCK


def test_salary_below_floor_text():
    f = scoring.salary_below_floor_flag(90_000, 120_000, "RUB", RUB_FLOOR, EUR_FLOOR, "llm")
    assert f.text == "Зарплата 120 000 ₽ ниже твоего порога 200 000 ₽"


def test_salary_yearly_figure_is_compared_as_monthly():
    # from INTL_ANNUAL_MIN (20 000 EUR) a figure reads as yearly: 60 000 = 5 000/month, 21 600 = 1 800/month
    assert scoring.salary_below_floor_flag(None, 60_000, "EUR", RUB_FLOOR, EUR_FLOOR, "llm") is None
    f = scoring.salary_below_floor_flag(None, 21_600, "EUR", RUB_FLOOR, EUR_FLOOR, "llm")
    assert f is not None and "1 800 €" in f.text


@pytest.mark.parametrize("lo,hi,cur,mode", [
    (150_000, 250_000, "RUB", "llm"),            # the top clears the floor
    (100_000, 120_000, "USD", "llm"),            # other currencies: no conversion, no flag
    (100_000, 120_000, None, "llm"),
    (None, None, "RUB", "llm"),                  # no salary
    (50_000, 90_000, "RUB", "heuristic:topic"),  # regex amounts are never flagged
    (50_000, 90_000, "RUB", "heuristic:fallback"),
    (None, 15, "EUR", "llm"),                    # an hourly rate is not a monthly salary
])
def test_salary_below_floor_not_set(lo, hi, cur, mode):
    assert scoring.salary_below_floor_flag(lo, hi, cur, RUB_FLOOR, EUR_FLOOR, mode) is None


def test_salary_no_floor_in_profile_no_flag():
    assert scoring.salary_below_floor_flag(1, 90_000, "RUB", None, EUR_FLOOR, "llm") is None
    assert scoring.salary_from_below_floor_flag(90_000, None, "RUB", None, EUR_FLOOR, "llm") is None


def test_unknown_extract_mode_is_treated_as_llm():
    assert scoring.salary_below_floor_flag(1, 90_000, "RUB", RUB_FLOOR, EUR_FLOOR, None) is not None


def test_salary_from_below_floor_is_soft():
    f = scoring.salary_from_below_floor_flag(150_000, None, "RUB", RUB_FLOOR, EUR_FLOOR, "llm")
    assert f.code == "salary_from_below_floor" and f.kind == scoring.FLAG_SOFT
    assert f.text == "Вилка от 150 000 ₽, верх не указан, порог 200 000 ₽"
    # and the blocking one stays quiet for a lower bound alone
    assert scoring.salary_below_floor_flag(150_000, None, "RUB", RUB_FLOOR, EUR_FLOOR, "llm") is None


@pytest.mark.parametrize("lo,hi,mode", [(250_000, None, "llm"), (150_000, 190_000, "llm"),
                                        (150_000, None, "heuristic:topic"), (None, None, "llm")])
def test_salary_from_below_floor_not_set(lo, hi, mode):
    assert scoring.salary_from_below_floor_flag(lo, hi, "RUB", RUB_FLOOR, EUR_FLOOR, mode) is None


# --- geo / years / visa / badges ------------------------------------------------

def test_geo_excluded():
    f = scoring.geo_excluded_flag(True, "must be EU-based", "remote", None)
    assert (f.code, f.kind, f.text) == ("geo_excluded", scoring.FLAG_SOFT, "Не берут из РФ: must be EU-based")
    assert "резидентство" in scoring.geo_excluded_flag(True, None, "remote", False).text
    for value in (False, None):
        assert scoring.geo_excluded_flag(value, "x", "remote", None) is None


@pytest.mark.parametrize("work_format,relocation", [
    ("office", None), ("hybrid", None), (None, None), ("remote", True), ("office", True)])
def test_geo_excluded_only_for_remote_without_relocation(work_format, relocation):
    assert scoring.geo_excluded_flag(True, "x", work_format, relocation) is None


def test_geo_excluded_alone_is_maybe_and_with_another_soft_flag_is_no():
    base = {"title": "LLM Engineer", "work_format": "remote", "ru_excluded": True, "ru_excluded_requirement": "EU only"}
    alone = _evaluate(base)
    assert (alone.verdict, alone.reason) == ("maybe", "Не берут из РФ: EU only")
    two = _evaluate({**base, "years_required_min": 6})
    assert two.verdict == "no" and [f.code for f in two.flags] == ["geo_excluded", "years_gap"]


# --- the 60 % line for a lower bound ---------------------------------------------

def test_salary_from_far_below_the_floor_blocks():
    assert scoring.SALARY_FROM_BLOCK_RATIO == 0.6
    f = scoring.salary_below_floor_flag(119_999, None, "RUB", RUB_FLOOR, EUR_FLOOR, "llm")
    assert (f.code, f.kind) == ("salary_below_floor", scoring.FLAG_BLOCK)
    assert f.text == "Вилка от 119 999 ₽, это меньше 60% твоего порога 200 000 ₽"
    assert scoring.salary_from_below_floor_flag(119_999, None, "RUB", RUB_FLOOR, EUR_FLOOR, "llm") is None
    assert scoring.salary_below_floor_flag(1_199, None, "EUR", RUB_FLOOR, EUR_FLOOR, "llm") is not None
    assert scoring.salary_below_floor_flag(100_000, None, "RUB", RUB_FLOOR, EUR_FLOOR, "heuristic:topic") is None


def test_salary_from_exactly_sixty_percent_stays_soft():
    assert scoring.salary_below_floor_flag(120_000, None, "RUB", RUB_FLOOR, EUR_FLOOR, "llm") is None
    f = scoring.salary_from_below_floor_flag(120_000, None, "RUB", RUB_FLOOR, EUR_FLOOR, "llm")
    assert (f.code, f.kind) == ("salary_from_below_floor", scoring.FLAG_SOFT)


@pytest.mark.parametrize("raw,expected", [
    ("Ireland", "Ireland"), ("Trinidad and Tobago", "Trinidad and Tobago"), ("UK, USA", None),
    ("Multiple (France, Spain)", None), ("France / Spain", None), ("various", None)])
def test_job_country_is_one_country_or_nothing(raw, expected):
    assert from_dict({"job_country": raw}).job_country == expected


def test_with_requirements_from_replaces_all_of_them_and_nothing_else():
    base = from_dict({"title": "T", "salary_min": 1, "work_format": "office", "ru_excluded": True, "travel_pct": 40})
    source = from_dict({"title": "Other", "salary_min": 9, "work_format": "hybrid", "years_required_min": 5})
    out = with_requirements_from(base, source)
    assert (out.title, out.salary_min) == ("T", 1)
    assert (out.work_format, out.years_required_min, out.ru_excluded, out.travel_pct) == ("hybrid", 5, None, None)


def test_years_gap_compares_with_ai_years_plus_one():
    f = scoring.years_gap_flag(5, 2)
    assert (f.code, f.kind, f.text) == ("years_gap", scoring.FLAG_SOFT, "Просят 5+ лет, у тебя 2")
    assert scoring.years_gap_flag(3, 2) is None          # one year over is tolerated
    assert scoring.years_gap_flag(None, 2) is None
    assert scoring.years_gap_flag(10, None) is None      # no experience in the profile: nothing to compare


@pytest.mark.parametrize("fmt", ["office", "hybrid"])
def test_visa_unclear(fmt):
    for visa in (None, False):
        f = scoring.visa_unclear_flag(fmt, True, visa)
        assert (f.code, f.kind, f.text) == ("visa_unclear", scoring.FLAG_SOFT, "Про визу не сказано")


@pytest.mark.parametrize("fmt,abroad,visa", [
    ("remote", True, None), (None, True, None), ("office", False, None), ("office", None, None),
    ("hybrid", True, True),
])
def test_visa_unclear_not_set(fmt, abroad, visa):
    assert scoring.visa_unclear_flag(fmt, abroad, visa) is None


def test_is_abroad_uses_the_home_markets():
    assert geo.is_abroad("Ireland", ELIG) is True
    assert geo.is_abroad("Freedonia", ELIG) is False and geo.is_abroad("фридония", ELIG) is False
    assert geo.is_abroad(None, ELIG) is None and geo.is_abroad("  ", ELIG) is None
    assert geo.is_abroad("Ireland", geo.Eligibility()) is None      # no home market: cannot tell
    assert geo.is_abroad("Ireland", None) is None


def test_part_time_badge():
    f = scoring.part_time_badge("part")
    assert (f.code, f.kind, f.text) == ("part_time", scoring.FLAG_BADGE, "Part-time")
    assert scoring.part_time_badge("full") is None and scoring.part_time_badge(None) is None


def test_travel_badge_from_30_percent():
    assert scoring.travel_badge(50).text == "Командировки до 50%"
    assert scoring.travel_badge(30).kind == scoring.FLAG_BADGE
    assert scoring.travel_badge(29) is None and scoring.travel_badge(None) is None


def test_repeat_flags():
    when = datetime(2030, 5, 3, tzinfo=timezone.utc)
    a = scoring.already_applied_flag(when)
    assert (a.code, a.kind, a.text) == ("already_applied", scoring.FLAG_BLOCK, "Откликалась 03.05")
    d = scoring.previously_declined_flag(when, "офис далеко")
    assert (d.code, d.kind, d.text) == ("previously_declined", scoring.FLAG_SOFT, "Отклоняла 03.05: офис далеко")
    assert scoring.previously_declined_flag(when, None).text == "Отклоняла 03.05"
    assert scoring.already_applied_flag(None) is None and scoring.previously_declined_flag(None, "x") is None


# --- grade_by_requirements -------------------------------------------------------

@pytest.mark.parametrize("title,seniority", [
    ("AI Solutions Architect, Tech Lead / Senior", None), ("Senior LLM Engineer", None),
    ("LLM Engineer", "senior"), ("Prompt Engineer", "lead"), ("Тимлид AI-команды", None),
    ("Ведущий инженер по ИИ", None), ("Team Lead, AI agents", None),
])
def test_grade_by_requirements_applies(title, seniority):
    assert scoring.grade_by_requirements(title, seniority, 3, False, 2, "") is True
    assert scoring.grade_by_requirements(title, seniority, 3, None, 2, "") is True


@pytest.mark.parametrize("title,years,manages,ai", [
    ("Senior LLM Engineer", 5, False, 2),      # asks for more than ai + 1
    ("Senior LLM Engineer", None, False, 2),   # years not stated: no guessing
    ("Senior LLM Engineer", 3, True, 2),       # people management
    ("Senior LLM Engineer", 3, False, None),   # no experience in the profile
    ("LLM Engineer", 3, False, 2),             # no senior / lead wording
    ("Leadership coach", 3, False, 2),         # 'lead' only as a whole word
])
def test_grade_by_requirements_does_not_apply(title, years, manages, ai):
    assert scoring.grade_by_requirements(title, None, years, manages, ai, "Найм в команду") is False


# --- people management: the model's «True» needs a hiring / evaluation word in the text ---

@pytest.mark.parametrize("text", [
    "Найм и развитие команды", "участие в найме", "наём инженеров", "будете нанимать людей",
    "Подбор персонала", "проводить собеседования", "Формирование команды с нуля", "формировать новую команду",
    "оценка сотрудников", "оценивать эффективность сотрудников", "увольнение", "принимать решения об увольнении",
    "You own hiring for the team", "interviewing candidates", "interview engineering candidates",
    "run performance reviews", "5 direct reports", "manage headcount",
])
def test_people_marker_confirms_the_model(text):
    assert scoring.has_people_marker(text) is True
    assert scoring.grade_by_requirements("Tech Lead", None, 3, True, 2, text) is False   # a real manager


@pytest.mark.parametrize("text", [
    "Ставить задачи разработчикам, контролировать выполнение и проводить code review",
    "Регулярные 1:1 с разработчиками и менторство", "Lead the technical design; weekly 1:1s",
    "оценивать реализуемость и трудозатраты", "оценка качества ответов модели", "формировать план реализации",
    "interview users to find pain points", "review the performance of the model", "", None,
])
def test_task_setting_and_one_to_ones_are_not_people_management(text):
    assert scoring.has_people_marker(text) is False
    # the model said True, nothing in the text backs it: the senior / lead label is not penalised
    assert scoring.grade_by_requirements("Tech Lead", None, 3, True, 2, text) is True


@pytest.mark.parametrize("text", [
    "We're hiring an AI Engineer", "We’re hiring: Product Engineer", "Acme is hiring", "We are hiring for this market",
    "we are  hiring\nacross teams",
])
def test_an_advert_that_the_company_hires_is_not_a_marker(text):
    assert scoring.has_people_marker(text) is False


@pytest.mark.parametrize("text", [
    "We're hiring. You will own hiring for your team", "Acme is hiring a lead to run hiring and onboarding",
])
def test_hiring_as_a_duty_next_to_an_advert_still_counts(text):
    assert scoring.has_people_marker(text) is True


def test_a_marker_without_the_models_true_changes_nothing():
    assert scoring.grade_by_requirements("Tech Lead", None, 3, False, 2, "We are hiring") is True


# --- a time-zone condition is not an exclusion --------------------------------------

@pytest.mark.parametrize("requirement", [
    "International candidates considered subject to ET time-zone overlap", "must work UTC+1 to UTC+3",
    "GMT working hours", "CET +/- 2h", "4 hours overlap with the team", "overlap hours with US East",
    "compatible timezone", "в часовом поясе Москвы", "пересечение по часовым поясам",
])
def test_time_zone_requirement_is_ignored(requirement):
    assert scoring.geo_excluded_flag(True, requirement, "remote", None) is None


@pytest.mark.parametrize("requirement", [
    # the place word only NAMES the time zone: still a condition about hours
    "International candidates will be considered subject to US ET time-zone overlap", "US time zones preferred",
    "EU timezone preferred", "US East Coast hours overlap",
    "at least 4 hours overlap with us",
])
def test_a_place_that_names_the_time_zone_is_not_a_place_requirement(requirement):
    assert scoring.geo_excluded_flag(True, requirement, "remote", None) is None


@pytest.mark.parametrize("requirement", [
    "Only US, EST overlap", "US only, 4 hours overlap", "USA / Canada, PST overlap", "EU residents, CET overlap",
    "based in Europe, UTC+1 to UTC+3", "work authorization required, EST overlap", "must reside in the Americas, PT hours",
    "located in LATAM with US time zones", "Germany or Poland, CET overlap", "UK (GMT)",
    "только из ЕС, пересечение по часовым поясам",
])
def test_a_place_next_to_a_time_zone_is_still_flagged(requirement):
    f = scoring.geo_excluded_flag(True, requirement, "remote", None)
    assert f is not None and f.text == f"Не берут из РФ: {requirement}"


@pytest.mark.parametrize("requirement", [
    "must be based in Austria", "Remote · UK, USA", "EU residents only", "US work authorization required",
    "etcetera: EU only", None,
])
def test_a_residency_requirement_is_still_flagged(requirement):
    assert scoring.geo_excluded_flag(True, requirement, "remote", None) is not None


# --- compute_verdict -------------------------------------------------------------

def _f(code, kind):
    return scoring.Flag(code, kind, f"text of {code}")


B = _f("salary_below_floor", scoring.FLAG_BLOCK)
S1 = _f("years_gap", scoring.FLAG_SOFT)
S2 = _f("visa_unclear", scoring.FLAG_SOFT)
BADGE = _f("travel", scoring.FLAG_BADGE)
CAP = _f("geo_unchecked", scoring.FLAG_CAP)


@pytest.mark.parametrize("flags,score,expected,reason", [
    ([], 80, "yes", "стоп-факторов нет"),
    ([BADGE], 50, "yes", "стоп-факторов нет"),           # badges never count; at the threshold is fine
    ([S1], 80, "maybe", "text of years_gap"),
    ([S1, S2], 80, "no", "text of years_gap"),
    ([B], 99, "no", "text of salary_below_floor"),
    ([S1, B], 99, "no", "text of salary_below_floor"),   # blocking beats soft in the reason
    ([], 49, "no", "скор 49 ниже порога 50"),
    ([S1], 40, "no", "text of years_gap"),               # priority: blocking, soft, score
    ([], None, "yes", "стоп-факторов нет"),              # unscored is not "below"
    ([CAP], 99, "maybe", "text of geo_unchecked"),
    ([S1, CAP], 80, "maybe", "text of years_gap"),       # a cap is not counted towards «no»
    ([S1, S2, CAP], 80, "no", "text of years_gap"),
    ([CAP], 40, "no", "скор 40 ниже порога 50"),
    ([B, CAP], 99, "no", "text of salary_below_floor"),
])
def test_compute_verdict(flags, score, expected, reason):
    assert scoring.compute_verdict(flags, score, 50) == (expected, reason)


def test_soft_limit_is_a_constant():
    assert scoring.SOFT_FLAGS_FOR_NO == 2


# --- repeats ---------------------------------------------------------------------

def _past(kind, company="Examplesoft", title="Senior LLM Engineer", days=10, item_id=1, reason=None):
    return repeats.PastDecision(item_id, company, title, kind, NOW - timedelta(days=days), reason)


def _find(history, company="Examplesoft", title="Senior LLM Engineer", item_id=100):
    return repeats.find_repeats(item_id, company, title, history, NOW)


@pytest.mark.parametrize("company,title", [
    ("examplesoft", "Senior LLM Engineer"),
    ("ООО «Examplesoft»", "Senior  LLM-Engineer"),
    ("Examplesoft Inc.", "Senior LLM Engineers"),
])
def test_repeat_matches_normalised_company_and_similar_title(company, title):
    applied, declined = _find([_past("applied")], company=company, title=title)
    assert applied is not None and declined is None


@pytest.mark.parametrize("company,title", [
    ("Otherfirm", "Senior LLM Engineer"),
    ("Examplesoft", "Frontend Developer"),
    (None, "Senior LLM Engineer"),
    ("", "Senior LLM Engineer"),
    ("Examplesoft", ""),
])
def test_repeat_does_not_match(company, title):
    assert _find([_past("applied"), _past("declined")], company=company, title=title) == (None, None)


def test_repeat_window_is_120_days():
    assert _find([_past("applied", days=120)])[0] is not None
    assert _find([_past("applied", days=121)])[0] is None


def test_repeat_ignores_the_card_itself_and_takes_the_latest():
    assert _find([_past("applied", item_id=100)]) == (None, None)
    old = _past("declined", days=60, item_id=1, reason="old")
    new = _past("declined", days=5, item_id=2, reason="new")
    assert _find([new, old])[1] is new and _find([old, new])[1] is new


def test_past_decision_from_journal_rows():
    base = {"item_id": 7, "extracted_json": '{"company": "Examplesoft", "title": "LLM Engineer"}',
            "created_at": "2030-05-03T10:00:00+00:00", "chips": None}
    sent = repeats.from_row({**base, "from_state": "drafted", "to_state": "sent", "reason": "human:send"})
    assert (sent.kind, sent.company, sent.reason) == ("applied", "Examplesoft", None)
    typed = repeats.from_row({**base, "from_state": "surfaced", "to_state": "skipped", "reason": "далеко ехать"})
    assert (typed.kind, typed.reason) == ("declined", "далеко ехать")
    # «human:skip» is the journal's placeholder, not a reason: fall back to the chips, without the emoji
    chips = repeats.from_row({**base, "from_state": "surfaced", "to_state": "skipped", "reason": "human:skip",
                              "chips": "geo,pay"})
    assert chips.reason == "не возьмут: гео/виза/резидентство, зарплата"
    assert repeats.from_row({**base, "extracted_json": "not json", "from_state": "drafted",
                             "to_state": "declined", "reason": None}).company is None


# --- assembly, text and sort -------------------------------------------------------

PROFILE = parse_profile({
    "salary_floor_eur": EUR_FLOOR, "salary_floor_rub": RUB_FLOOR, "years_experience": {"it": 5, "ai": 2},
    "eligibility": {"home_markets": [{"names": ["freedonia"]}]},
})


def test_profile_fields():
    assert PROFILE.salary_floor_rub == RUB_FLOOR and PROFILE.years_experience == {"it": 5.0, "ai": 2.0}
    assert PROFILE.ai_years == 2.0
    empty = parse_profile({})
    assert empty.salary_floor_rub is None and empty.years_experience == {} and empty.ai_years is None
    junk = parse_profile({"salary_floor_rub": "много", "years_experience": {"ai": "x", "it": True}})
    assert junk.salary_floor_rub is None and junk.years_experience == {}


def _evaluate(extracted, score=80, history=(), mode="llm", item_id=100, stored=None, geo_verdict="eligible"):
    """By default a card whose geography was checked: every geo key stored, a geo guard verdict."""
    if stored is None:
        stored = {**dict.fromkeys(scoring.GEO_FIELDS), **extracted}
    return verdict.evaluate(item_id, from_dict(extracted), mode, score, PROFILE, history, NOW, 50,
                            stored=stored, geo_verdict=geo_verdict)


def test_evaluate_orders_flags_blocking_first():
    v = _evaluate({"title": "LLM Engineer", "company": "Examplesoft", "salary_min": 100_000,
                   "salary_max": 120_000, "currency": "RUB", "years_required_min": 6, "employment": "part"},
                  history=[_past("applied", title="LLM Engineer"), _past("declined", title="LLM Engineer")])
    assert [f.code for f in v.flags] == ["salary_below_floor", "already_applied", "years_gap",
                                         "previously_declined", "part_time"]
    assert v.verdict == "no" and v.reason.startswith("Зарплата 120 000 ₽")
    assert v.badges == ["Откликалась 05.06", "Отклоняла 05.06", "Part-time"]


def test_evaluate_checked_row_with_nothing_wrong_is_yes():
    v = _evaluate({"title": "LLM Engineer", "company": "Examplesoft"})
    assert (v.verdict, v.flags, v.badges) == ("yes", [], [])


OLD_ROW = {"title": "LLM Engineer", "company": "Examplesoft"}


@pytest.mark.parametrize("stored, geo_verdict", [
    (OLD_ROW, "eligible"),                                                        # extracted before the fields
    ({"ru_excluded": None, "job_country": None}, "eligible"),                     # one key missing
    ({"ru_excluded": None, "work_format": None}, "eligible"),
    ({"job_country": None, "work_format": None}, "eligible"),
    (dict.fromkeys(("ru_excluded", "job_country", "work_format")), None),         # the guard never decided
    (dict.fromkeys(("ru_excluded", "job_country", "work_format")), ""),
    ({}, None),
])
def test_unchecked_geography_is_never_above_maybe(stored, geo_verdict):
    v = _evaluate(OLD_ROW, stored=stored, geo_verdict=geo_verdict)
    assert (v.verdict, v.reason, [f.code for f in v.flags]) == ("maybe", "Гео не проверено", ["geo_unchecked"])
    assert verdict.compose_reasoning(v, None, "опыт с RAG") == "Откликаться: под вопросом — Гео не проверено"   # not repeated below


@pytest.mark.parametrize("geo_verdict", ["eligible", "unknown"])
def test_stored_nulls_and_a_guard_verdict_count_as_checked(geo_verdict):
    v = _evaluate(OLD_ROW, stored=dict.fromkeys(scoring.GEO_FIELDS), geo_verdict=geo_verdict)
    assert (v.verdict, v.flags) == ("yes", [])


def test_unchecked_geography_does_not_push_a_card_to_no():
    v = _evaluate({**OLD_ROW, "years_required_min": 6}, geo_verdict=None)
    assert [f.code for f in v.flags] == ["years_gap", "geo_unchecked"]
    assert v.verdict == "maybe" and v.reason.startswith("Просят 6+ лет")


def test_compose_reasoning():
    v = _evaluate({"title": "LLM Engineer", "years_required_min": 6, "travel_pct": 40})
    text = verdict.compose_reasoning(v, "Хороший фит — 80/100\n✅ Роль про LLM.", "не должно появиться",
                                     score=80, threshold=50)
    # the reason is in the first line only; the model's own verdict line gives way to a heading with the score
    assert text == ("Откликаться: под вопросом — Просят 6+ лет, у тебя 2\n"
                    "ℹ️ Командировки до 40%\n"
                    "\n"
                    "Мнение модели — 80/100\n"
                    "Почему расходятся: Просят 6+ лет, у тебя 2\n"
                    "✅ Роль про LLM.")


def test_compose_reasoning_highlight_only_for_yes():
    v = _evaluate({"title": "LLM Engineer"})
    assert verdict.compose_reasoning(v, "Фит — 80/100\n✅ Роль про RAG.", "опыт с RAG", score=80, threshold=50) == (
        "Откликаться: да — стоп-факторов нет\n\nМнение модели — 80/100\n✅ Роль про RAG.\n\n✅ Что подчеркнуть: опыт с RAG")
    assert verdict.compose_reasoning(v, None, None) == "Откликаться: да — стоп-факторов нет"


def test_sort_pending_yes_maybe_no_then_score_and_leaves_other_rows_in_place():
    rows = [("a", "surfaced", "no", 90), ("x", "sent", None, 88), ("b", "surfaced", "yes", 60),
            ("c", "surfaced", "maybe", 80), ("y", "approved", None, 70), ("d", "surfaced", "yes", 75),
            ("e", "surfaced", "no", 40)]
    out = verdict.sort_surfaced(rows, state=lambda r: r[1], verdict_of=lambda r: r[2], score=lambda r: r[3])
    assert [r[0] for r in out] == ["d", "x", "b", "c", "y", "a", "e"]
    assert [r[0] for r in out if r[1] == "surfaced"] == ["d", "b", "c", "a", "e"]


def test_garbage_extract_values_become_unknown():
    ex = from_dict({"years_required_min": "five", "travel_pct": 250, "employment": "sometimes",
                    "visa_sponsorship_explicit": "yes", "manages_people": 1, "ru_excluded": "true",
                    "work_format": "moon", "job_country": "  ", "ru_excluded_requirement": 5})
    assert (ex.years_required_min, ex.travel_pct, ex.employment, ex.visa_sponsorship_explicit,
            ex.manages_people, ex.ru_excluded, ex.work_format, ex.job_country,
            ex.ru_excluded_requirement) == (None,) * 9


def test_good_extract_values_survive_and_strings_of_numbers_are_read():
    ex = from_dict({"years_required_min": "3", "travel_pct": 50.0, "employment": "PART",
                    "visa_sponsorship_explicit": False, "manages_people": True, "ru_excluded": True,
                    "ru_excluded_requirement": "EU only", "work_format": "Hybrid", "job_country": "Ireland"})
    assert (ex.years_required_min, ex.travel_pct, ex.employment, ex.visa_sponsorship_explicit,
            ex.manages_people, ex.ru_excluded, ex.ru_excluded_requirement, ex.work_format,
            ex.job_country) == (3, 50, "part", False, True, True, "EU only", "hybrid", "Ireland")
