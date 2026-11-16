"""The AI/ML/LLM topic gate (scoring.topic_prefilter): vocabulary and probe window.

Case 0005 follow-up: 17 topic-gated vacancies later scored >= 40; the gate missed them for two
reasons: words it did not know ("agents", "Claude", the Russian "ИИ") and a 500-character
window that ends before the AI vocabulary in long hn_hiring posts. Both are pinned here.
"""
import pytest

from job_hunter import pipeline, scoring, store
from job_hunter.pipeline import Deps

NEW_WORDS = ["agent", "agents", "agentic", "claude", "openai", "anthropic", "ии", "llms",
             "transformers", "embeddings"]
OLD_WORDS = ["ai", "ml", "llm", "gpt", "genai", "gen ai", "machine learning", "artificial intelligence",
             "deep learning", "nlp", "rag", "prompt", "prompt engineering", "data science",
             "data scientist", "computer vision", "neural network", "искусственный интеллект",
             "машинное обучение", "нейросет"]

# A neutral filler that carries none of the gate's words (checked by test_filler_is_neutral).
FILLER = "Senior accountant for a Warsaw office, Excel and ledgers. "


def _keep(text, title=None):
    return scoring.topic_prefilter(text, title).keep


def test_filler_is_neutral():
    assert _keep(FILLER * 40) is False


@pytest.mark.parametrize("word", NEW_WORDS)
def test_each_new_word_passes(word):
    assert _keep(f"Backend engineer, we build {word} products. Apply @hr") is True
    assert _keep(f"Backend engineer, we build {word.upper()} products. Apply @hr") is True


@pytest.mark.parametrize("word", OLD_WORDS)
def test_old_words_still_pass(word):
    assert _keep(f"Backend engineer working on {word} for our team. Apply @hr") is True


def test_old_off_topic_posts_are_still_dropped():
    assert _keep("Senior accountant needed in Warsaw office, Excel and 1C, full time position") is False
    assert _keep("Ищем менеджера по продажам недвижимости, оклад + процент, офис в центре") is False
    assert _keep("Frontend developer, React and TypeScript, remote, apply @hr") is False


# --- the Russian "ИИ" is a whole word only -----------------------------------

@pytest.mark.parametrize("text", [
    "Ищем разработчика в ИИ-стартап, удалёнка",
    "Нужен специалист по ИИ, офис в центре",
    "ищем (ии) инженера",
    "ИИ",
])
def test_russian_ii_as_a_whole_word_passes(text):
    assert _keep(text) is True


@pytest.mark.parametrize("text", [
    "Бухгалтер в компании, участие в решении налоговых вопросов",
    "Работа в нашей компании: обучение, питание, страхование",
    "Специалист по организации мероприятий, участие в мероприятии обязательно",
])
def test_russian_ii_inside_words_does_not_pass(text):
    assert "ии" in text.lower()                     # the trap really is in the text
    assert _keep(text) is False


@pytest.mark.parametrize("text", [
    "Lab technician, chemical reagent handling, shifts",          # 'agent' inside 'reagent'
    "Lab technician, reagents and consumables, shifts",
    "Claudette from HR is hiring a receptionist",                  # 'claude' inside 'Claudette'
    "Electrical engineer, substation and transformerstation operator",
    "Email marketing and HTML newsletters for the average shop",
])
def test_new_words_need_word_boundaries(text):
    assert _keep(text) is False


# --- the probe window --------------------------------------------------------

def _word_at(position, word="agentic"):
    """A post whose only gate word starts exactly at ``position``."""
    pad = (FILLER * 60)[:position - 1] + " "        # ends on a space: the word has a left boundary
    assert not scoring._AI_TOPIC_RE.search(pad)
    return pad + word + " engineer"


def test_window_is_1500_chars():
    assert scoring._TOPIC_PROBE_CHARS == 1500


def test_word_beyond_the_old_500_window_is_caught():
    assert _keep(_word_at(600)) is True
    assert _keep(_word_at(1200)) is True


def test_word_inside_the_last_probed_chars_is_caught_and_the_one_after_is_not():
    assert _keep(_word_at(1500 - len("agentic"))) is True      # ends exactly at char 1500
    assert _keep(_word_at(1500 - len("agentic") + 1)) is False  # cut by one char
    assert _keep(_word_at(1600)) is False


def test_title_is_still_checked_in_full():
    assert _keep(FILLER * 50, title="Agentic Engineer") is True
    assert _keep(FILLER * 50, title="Accountant") is False


def test_empty_probe_still_keeps():
    assert _keep("") is True
    assert _keep(None) is True


# --- pipeline: the gate is what decides between the model extract and the heuristic ---------

def _deps(client, fx, **kw):
    return Deps(llm_client=client, fx=fx, use_llm_extract=True, min_persist_score=25,
                score_stats=pipeline.ScoreRunStats(halt_on_fatal=True), **kw)


class _Extract:
    def __init__(self):
        self.calls = 0

    def complete(self, system, user, **kw):
        self.calls += 1
        return ('{"title": "Engineer", "company": "Acme", "stack": [], "seniority": "senior", "remote": true,'
                ' "relocation": false, "location": null, "salary_min": null, "salary_max": null, "currency": null,'
                ' "contact": "@hr", "contact_type": "dm", "benefits": [], "reasons": []}')

    def complete_tool(self, *a, **k):
        raise AssertionError("scoring is not part of this test")


def test_hn_style_post_with_late_agents_goes_to_the_model_extract(conn, fake_fx):
    header = "Acme Corp | Warsaw | Full-time | Onsite or remote | " + FILLER * 8
    text = header + "We ship agents in production for logistics customers. Apply @hr"
    assert 500 < text.index("agents") < 1500
    client = _Extract()
    deps = _deps(client, fake_fx, topic_gate_enforce=True)
    iid = store.insert_item(conn, raw_text=text, source_channel="@c", source_message_id="1")
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert store.get_item(conn, iid).extract_mode == "llm"
    assert client.calls == 1


def test_off_topic_post_is_still_topic_filtered_without_a_model_call(conn, fake_fx):
    client = _Extract()
    deps = _deps(client, fake_fx, topic_gate_enforce=True)
    iid = store.insert_item(conn, raw_text=FILLER * 6, source_channel="@c", source_message_id="2")
    pipeline.advance_by_id(conn, iid, deps=deps)
    assert store.get_item(conn, iid).extract_mode == "heuristic:topic"
    assert client.calls == 0
