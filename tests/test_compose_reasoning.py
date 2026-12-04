"""«Обоснование» as composed for a card: one verdict, no repeats, the model's opinion under its own heading.

Order: verdict (with its reason) -> the other flags -> the model's opinion with its score (and, when the code's
verdict and the score disagree, why) -> what to stress -> the folded requirements. Texts are made up.
"""
from __future__ import annotations

from job_hunter import requirements, scoring, verdict

SOFT = scoring.Flag("years_gap", scoring.FLAG_SOFT, "Просят 6+ лет, у тебя 2")
SOFT_2 = scoring.Flag("visa_unclear", scoring.FLAG_SOFT, "Про визу не сказано")
BADGE = scoring.Flag("part_time", scoring.FLAG_BADGE, "Part-time")
CAP = scoring.Flag("geo_unchecked", scoring.FLAG_CAP, "Гео не проверено")
BLOCK = "Требования: 9 из 14 указаны в профиле, 3 частично, 2 не указаны.\n• Просят (раздел «Пожелания»): «Опыт с Rust»."
OPINION = "Хороший фит по роли — 72/100\n\n✅ Роль про LLM-сервисы.\n\n⚠️ Просят опыт в команде."


def _v(flags, score, threshold=50):
    result, reason = scoring.compute_verdict(flags, score, threshold)
    return verdict.Verdict(result, reason, flags)


def test_the_flag_that_is_the_reason_is_not_repeated_below():
    v = _v([BADGE, SOFT], 72)
    text = verdict.compose_reasoning(v, OPINION, None, score=72, threshold=50).split("\n")
    assert text[0] == "Откликаться: под вопросом — Просят 6+ лет, у тебя 2"
    assert text.count("⚠️ Просят 6+ лет, у тебя 2") == 0 and "ℹ️ Part-time" in text


def test_other_flags_stay_under_the_verdict():
    v = _v([SOFT, SOFT_2], 72)
    text = verdict.compose_reasoning(v, None, None).split("\n")
    assert text == ["Откликаться: нет — Просят 6+ лет, у тебя 2", "⚠️ Про визу не сказано"]


def test_the_models_own_verdict_line_gives_way_to_a_heading_with_the_score():
    v = _v([], 72)
    text = verdict.compose_reasoning(v, OPINION, None, score=72, threshold=50)
    assert "Хороший фит по роли — 72/100" not in text
    assert text == ("Откликаться: да — стоп-факторов нет\n\nМнение модели — 72/100\n✅ Роль про LLM-сервисы.\n\n"
                    "⚠️ Просят опыт в команде.")


def test_a_text_without_a_verdict_line_is_kept_whole():
    v = _v([], 72)
    text = verdict.compose_reasoning(v, "✅ Роль про LLM-сервисы.", None, score=72, threshold=50)
    assert text.endswith("Мнение модели — 72/100\n✅ Роль про LLM-сервисы.")


def test_when_the_verdict_and_the_score_point_different_ways_it_says_why():
    v = _v([SOFT], 72)                                    # score above the threshold, verdict «maybe»
    text = verdict.compose_reasoning(v, OPINION, None, score=72, threshold=50).split("\n")
    assert text[text.index("Мнение модели — 72/100") + 1] == "Почему расходятся: Просят 6+ лет, у тебя 2"


def test_no_such_line_when_they_agree():
    low = verdict.compose_reasoning(_v([], 40), OPINION, None, score=40, threshold=50)   # «no» by the score alone
    assert "Почему расходятся" not in low
    high = verdict.compose_reasoning(_v([], 80), OPINION, None, score=80, threshold=50)
    assert "Почему расходятся" not in high


def test_a_cap_flag_with_a_high_score_diverges_too():
    text = verdict.compose_reasoning(_v([CAP], 80), OPINION, None, score=80, threshold=50)
    assert "Почему расходятся: Гео не проверено" in text


def test_the_requirements_come_last_folded():
    v = _v([], 72)
    text = verdict.compose_reasoning(v, OPINION, "опыт с RAG", BLOCK, score=72, threshold=50)
    assert text.index("Откликаться") < text.index("Мнение модели") < text.index("Что подчеркнуть") < text.index("Требования:")
    assert text.endswith(BLOCK)


def test_no_text_of_the_model_no_heading():
    text = verdict.compose_reasoning(_v([SOFT], 72), None, None, BLOCK, score=72, threshold=50)
    assert "Мнение модели" not in text and "Почему расходятся" not in text
    assert text.endswith(BLOCK)


def test_an_english_card_gets_english_headings():
    block = "Requirements: 1 of 2 stated in the profile, 0 partly, 1 not stated."
    text = verdict.compose_reasoning(_v([SOFT], 72), "Good fit — 72/100\n✅ Role fits.", None, block,
                                     score=72, threshold=50)
    assert "The model's opinion — 72/100" in text and "Why they differ: " in text


def test_only_the_opinion_is_cut_to_fit_a_telegram_card():
    long_opinion = "слово " * 2000
    text = verdict.compose_reasoning(_v([], 72), long_opinion, None, BLOCK, requirements.MAX_CARD_CHARS,
                                     score=72, threshold=50)
    assert text.endswith(BLOCK) and len(text) <= requirements.MAX_CARD_CHARS + 100 and "…" in text


def test_without_a_score_nothing_else_changes():
    text = verdict.compose_reasoning(_v([], 72), OPINION, None)
    assert text.split("\n")[2] == "Мнение модели" and "/100" not in text.split("\n")[2]
