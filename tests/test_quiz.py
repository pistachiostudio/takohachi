import asyncio
import json
import random
from unittest.mock import AsyncMock, patch

import pytest
from tenacity import wait_none

from libs import fact_check, gemini, gemini_decision, quiz
from libs.http_client import APIError


def _draft_json(**overrides):
    data = {
        "question": "日本で一番高い山は？",
        "correct_answer": "富士山",
        "wrong_answers": ["北岳", "奥穂高岳", "槍ヶ岳"],
        "explanation": "富士山の標高は3,776mです。",
        "search_terms": ["富士山", "日本の山一覧"],
        "correct_article": "富士山",
        "wrong_articles": ["北岳", "奥穂高岳", "槍ヶ岳"],
    }
    return json.dumps(data | overrides, ensure_ascii=False)


def _gemini(text=None):
    text = _draft_json() if text is None else text
    return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}


class FakeApi:
    """GeminiとGemini Decisionの応答をまとめて返す。"""

    def __init__(
        self,
        outputs=None,
        other_answer=0.0,
        decision_error=None,
        score_error=None,
        scores=(),
        **nouls,
    ):
        self.outputs = list(outputs or [])
        self.other_answer = other_answer
        self.decision_error = decision_error
        self.score_error = score_error
        # 難易度の見積もり(0始まり)。足りなければ4.2(難易度5.2)を返す。
        self.scores = list(scores)
        self.nouls = nouls
        self.generated = []
        self.decisions = []

    async def post(self, url, json=None, **kwargs):
        if url.endswith(":generateContent"):
            self.generated.append((url, json))
            return _gemini(self.outputs.pop(0) if self.outputs else None)
        if self.decision_error:
            raise self.decision_error
        self.decisions.append(json)
        if "difficulty" in json["questions"]:
            if self.score_error:
                raise self.score_error
            score = self.scores.pop(0) if self.scores else 4.2
            return {"answers": {"difficulty": {"score": score}}}
        if "answer" in json["questions"]:
            options = json["questions"]["answer"]["criteria"]
            others = [k for k, v in options.items() if v != "富士山"]
            probabilities = dict.fromkeys(options, 0.0)
            probabilities[others[0]] = self.other_answer
            correct = next(k for k, v in options.items() if v == "富士山")
            probabilities[correct] = 1 - self.other_answer
            return {"answers": {"answer": {"probabilities": probabilities}}}
        answers = {q: {"noul": self.nouls.get(q, 0.01)} for q in quiz.CHECK_QUESTIONS}
        return {"answers": answers}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini")


@pytest.fixture(autouse=True)
def check_facts():
    # Wikipediaとの照らし合わせ(tests/test_fact_check.py で確認)は、既定では合格にする
    async def check(question, choices, correct, explanation, search_terms, choice_articles):
        return fact_check.FactCheck([], explanation)

    with patch("libs.fact_check.check", new=AsyncMock(side_effect=check)) as mock:
        yield mock


def _run(api, *args, genre=None, **kwargs):
    choose = quiz.choose_genre if genre is None else lambda *_: genre
    with (
        patch("libs.http_client.HTTPClient.post", new=AsyncMock(side_effect=api.post)),
        patch("libs.quiz.choose_genre", new=choose),
    ):
        return asyncio.run(quiz.create_quiz(*args, **kwargs))


def test_parse_keeps_track_of_the_answer_after_shuffle():
    positions = set()
    for _ in range(200):
        draft = quiz.parse_quiz(_draft_json())
        assert draft.choices[draft.correct] == "富士山"
        positions.add(draft.correct)
    assert positions == {0, 1, 2, 3}


@pytest.mark.parametrize(
    "text",
    [
        "JSONではない",
        "[]",
        _draft_json(wrong_answers=["北岳", "槍ヶ岳"]),
        _draft_json(wrong_answers=["北岳", "富士山 ", "槍ヶ岳"]),
        _draft_json(wrong_answers=["北岳", 3, "槍ヶ岳"]),
        _draft_json(wrong_answers="北岳"),
        _draft_json(question=" "),
        _draft_json(search_terms=None),
        _draft_json(search_terms=[""]),
        _draft_json(correct_article=None),
        _draft_json(wrong_articles=["北岳", "槍ヶ岳"]),
        _draft_json(wrong_articles=["北岳", "", "槍ヶ岳"]),
        _draft_json(explanation="あ" * (quiz.MAX_EXPLANATION_CHARS + 1)),
    ],
)
def test_parse_rejects_malformed_quiz(text):
    with pytest.raises(ValueError):
        quiz.parse_quiz(text)


def test_creates_verified_quiz_with_current_json_format():
    api = FakeApi()

    result = _run(api)

    assert result.choices[result.correct] == "富士山"
    assert result.difficulty in quiz.DIFFICULTY_GUIDES
    assert result.model == gemini.GEMINI_MODELS[0]
    text_format = api.generated[0][1]["generationConfig"]["responseFormat"]["text"]
    assert text_format == {"mimeType": "APPLICATION_JSON", "schema": quiz.QUIZ_SCHEMA}


def test_blind_check_does_not_reveal_the_answer():
    api = FakeApi()

    _run(api)

    blind, checked, _ = api.decisions
    assert "正解:" not in blind["input"]
    assert "3,776m" not in blind["input"]
    assert "正解: 富士山" in checked["input"]


def test_malformed_output_falls_back_to_next_model():
    api = FakeApi(outputs=["壊れたJSON"])

    assert _run(api).model == gemini.GEMINI_MODELS[1]


@pytest.mark.parametrize("problem", list(quiz.CHECK_QUESTIONS))
def test_rejects_quiz_with_problems(problem):
    api = FakeApi(**{problem: 0.9})

    assert _run(api) is None
    assert len(api.generated) == quiz.MAX_ATTEMPTS


def test_rejects_when_solver_is_confident_in_another_answer():
    assert _run(FakeApi(other_answer=0.9)) is None


def test_hard_quiz_is_kept_when_solver_is_only_unsure():
    # 判定モデルが解けないだけで落とすと、難問が出なくなってしまう
    assert _run(FakeApi(other_answer=0.5), genre="地理") is not None


def test_unverified_quiz_is_never_used():
    assert _run(FakeApi(decision_error=RuntimeError("decision down"))) is None


def test_difficulty_rating_failure_does_not_block_the_quiz():
    with patch.object(quiz.random, "choice", side_effect=lambda seq: seq[-1]):
        result = _run(FakeApi(score_error=RuntimeError("score not supported")))

    # 見積もれなければ、指定した難易度を表示する
    assert result.difficulty == 10


def test_rated_difficulty_is_shown_instead_of_the_target():
    with patch.object(quiz.random, "choice", side_effect=lambda seq: seq[-1]):
        result = _run(FakeApi(scores=[6.5]))

    assert result.difficulty == 8  # 7.5を四捨五入


def test_quiz_rated_too_easy_is_made_again():
    # 指定は7でも、判定モデルが3.3と見積もった問題(実際にあった例)は使わない
    api = FakeApi(scores=[2.3, 3.5])

    result = _run(api)

    assert len(api.generated) == 2
    assert result.difficulty == quiz.MIN_DIFFICULTY  # 4.5を四捨五入


def test_only_too_easy_quizzes_gives_up():
    api = FakeApi(scores=[2.3] * quiz.MAX_ATTEMPTS)

    assert _run(api) is None
    assert len(api.generated) == quiz.MAX_ATTEMPTS


def test_parse_accepts_json_in_code_block():
    draft = quiz.parse_quiz(f"```json\n{_draft_json()}\n```")

    assert draft.choices[draft.correct] == "富士山"


def test_facts_are_checked_against_wikipedia(check_facts):
    result = _run(FakeApi(), genre="地理")

    check_facts.assert_awaited_once_with(
        result.question,
        result.choices,
        result.correct,
        result.explanation,
        ["富士山", "日本の山一覧"],
        ["富士山", "北岳", "奥穂高岳", "槍ヶ岳"],
    )


def test_quiz_contradicting_wikipedia_is_rejected(check_facts):
    check_facts.side_effect = None
    check_facts.return_value = fact_check.FactCheck(["contradicted_claim_1"], "")

    assert _run(FakeApi(), genre="地理") is None
    assert check_facts.await_count == quiz.MAX_ATTEMPTS


def test_only_the_verified_explanation_is_used(check_facts):
    check_facts.side_effect = None
    check_facts.return_value = fact_check.FactCheck([], "裏付けられた文。")

    assert _run(FakeApi(), genre="地理").explanation == "裏付けられた文。"


def test_wikipedia_outage_stops_without_using_the_quiz(check_facts):
    check_facts.side_effect = fact_check.SourceUnavailableError("down")

    assert _run(FakeApi(), genre="地理") is None
    check_facts.assert_awaited_once()


def test_quota_error_in_the_fact_check_stops_the_run(check_facts):
    check_facts.side_effect = fact_check.QuotaExceededError("limit")
    api = FakeApi()

    assert _run(api, genre="地理") is None
    assert len(api.generated) == 1


def test_quota_error_in_the_first_check_stops_the_run(monkeypatch):
    monkeypatch.setattr(gemini_decision.decide.retry, "wait", wait_none())
    api = FakeApi(decision_error=APIError("too many requests", status_code=429))

    assert _run(api, genre="地理") is None
    assert len(api.generated) == 1


def test_quota_error_of_every_generation_model_stops_the_run():
    error = APIError("too many requests", status_code=429)
    with patch("libs.gemini._generate_with_model", new=AsyncMock(side_effect=error)) as generate:
        assert asyncio.run(quiz.create_quiz()) is None

    assert generate.await_count == len(gemini.GEMINI_MODELS)


@pytest.mark.parametrize(
    "errors",
    [
        # 先のモデルの429が、最後のモデルの503に隠れる場合(2026年12月2日に実際に起きた)
        [APIError("limit", status_code=429), APIError("overloaded", status_code=503)],
        [APIError("overloaded", status_code=503)] * 2,
        [APIError("timeout")] * 2,
    ],
)
def test_saving_quota_stops_when_no_model_can_generate(errors):
    with patch("libs.gemini._generate_with_model", new=AsyncMock(side_effect=errors)) as generate:
        result = quiz.create_quiz(models=gemini.PREFERRED_MODELS, save_quota=True)
        assert asyncio.run(result) is None

    assert generate.await_count == len(gemini.PREFERRED_MODELS)


def test_overloaded_models_are_retried_unless_saving_quota():
    error = APIError("overloaded", status_code=503)
    with patch("libs.gemini._generate_with_model", new=AsyncMock(side_effect=error)) as generate:
        assert asyncio.run(quiz.create_quiz()) is None

    assert generate.await_count == quiz.MAX_ATTEMPTS * len(gemini.GEMINI_MODELS)


def test_saving_quota_limits_rejected_quizzes():
    api = FakeApi(is_wrong=0.9)

    assert _run(api, genre="地理", save_quota=True) is None
    assert len(api.generated) == quiz.SAVING_MAX_ATTEMPTS == 2


def test_other_api_errors_do_not_stop_the_run():
    api = FakeApi(decision_error=APIError("bad request", status_code=400))

    assert _run(api, genre="地理") is None
    assert len(api.generated) == quiz.MAX_ATTEMPTS


def test_wikipedia_is_not_accessed_for_already_rejected_quiz(check_facts):
    assert _run(FakeApi(is_wrong=0.9), genre="地理") is None
    check_facts.assert_not_awaited()


@pytest.mark.parametrize("genre", sorted(quiz.UNSOURCED_GENRES))
def test_calculation_quiz_must_be_solved_instead(check_facts, genre):
    assert genre in quiz.GENRES
    assert _run(FakeApi(other_answer=0.1), genre=genre) is not None
    # ほかのジャンルなら許す程度の迷いでも、計算や推理の問題では使わない
    assert _run(FakeApi(other_answer=0.5), genre=genre) is None
    check_facts.assert_not_awaited()


def test_only_the_given_models_are_used():
    api = FakeApi(outputs=["壊れたJSON"] * 9)

    assert _run(api, models=gemini.PREFERRED_MODELS) is None
    assert len(api.generated) == quiz.MAX_ATTEMPTS * len(gemini.PREFERRED_MODELS)
    assert not any("flash-lite" in url for url, _ in api.generated)


def test_returns_none_without_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    api = FakeApi()

    assert _run(api) is None
    assert api.generated == []


def test_prompt_avoids_recent_questions_and_genres():
    # 両方のグループのジャンルを混ぜる
    used = [*quiz.SUBCULTURE_GENRES[:5], *quiz.OTHER_GENRES[:5]]
    recent = [(genre, f"過去問{i}") for i, genre in enumerate(used)]
    api = FakeApi()

    result = _run(api, recent)

    prompt = api.generated[0][1]["contents"][0]["parts"][0]["text"]
    assert "過去問0" in prompt and "過去問9" in prompt
    assert result.genre not in used


# --- ジャンルのグループと割合 ---


def _prompts(api):
    return [body["contents"][0]["parts"][0]["text"] for _, body in api.generated]


def test_genres_never_run_out():
    for group, genres in quiz.GENRE_GROUPS.items():
        recent = genres[: quiz.RECENT_GENRES]
        genre = quiz.choose_genre(group, recent)
        if len(genres) > quiz.RECENT_GENRES:
            assert genre not in recent
        else:
            # すべて最近使っていれば、一番前に使ったジャンルを選ぶ
            assert genre == recent[-1]
    assert len(set(quiz.GENRES)) == len(quiz.GENRES)
    assert set(quiz.OTHER_GENRES) >= quiz.UNSOURCED_GENRES
    assert set(quiz.GROUP_RATIOS) == set(quiz.GENRE_GROUPS)
    assert sum(quiz.GROUP_RATIOS.values()) == pytest.approx(1)


@pytest.mark.parametrize(
    ("mania", "subculture", "others", "weights"),
    [
        (0, 0, 0, [0.25, 0.25, 0.5]),
        (2, 3, 5, [0.35, 0.15, 0.5]),
        (0, 0, 10, [0.75, 0.75, 0.2]),  # 下限は目安の4割
        (6, 0, 0, [0.1, 0.75, 1.5]),
    ],
)
def test_chance_follows_recent_ratio(mania, subculture, others, weights):
    recent = (
        quiz.MANIA_GENRES[:mania]
        + quiz.SUBCULTURE_GENRES[:subculture]
        + quiz.OTHER_GENRES[:others]
    )
    # みんなの投稿は数えない
    recent = [quiz.USER_QUIZ_LABEL, *recent]

    with patch("libs.quiz.random.choices", return_value=["other"]) as choices:
        quiz.choose_group(recent)

    assert choices.call_args.args[1] == pytest.approx(weights)


# グループ(マニア, サブカルチャー系, それ以外)ごとの、1回の作成で検証に通る確率
@pytest.mark.parametrize("pass_rates", [(1.0, 1.0, 1.0), (0.6, 0.8, 0.9), (0.9, 0.6, 0.5)])
def test_groups_follow_the_ratios(pass_rates):
    random.seed(0)
    rates = dict(zip(quiz.GROUP_RATIOS, pass_rates, strict=True))
    history: list[str] = []  # 新しい順
    while len(history) < 4000:
        group = quiz.choose_group(history)
        genre = quiz.choose_genre(group, history)
        if random.random() < rates[group]:
            history.insert(0, genre)

    for group, ratio in quiz.GROUP_RATIOS.items():
        share = sum(genre in quiz.GENRE_GROUPS[group] for genre in history) / len(history)
        assert share == pytest.approx(ratio, abs=0.06)


@pytest.mark.parametrize("group", list(quiz.GENRE_GROUPS))
def test_group_stays_the_same_across_retries(group):
    api = FakeApi(is_wrong=0.9)
    with patch("libs.quiz.choose_group", side_effect=[group] + ["other"] * 5):
        _run(api)

    genres = [p.split("ジャンル: ")[1].splitlines()[0] for p in _prompts(api)]
    assert len(genres) == quiz.MAX_ATTEMPTS
    assert set(genres) <= set(quiz.GENRE_GROUPS[group])


def test_mania_quiz_gets_extra_rules_and_is_hard():
    for _ in range(30):
        api = FakeApi()
        with patch("libs.quiz.choose_group", return_value="mania"):
            _run(api)
        [prompt] = _prompts(api)
        assert quiz.MANIA_RULES in prompt
        level = int(prompt.split("10段階中の")[1].split("(")[0])
        assert level >= quiz.MANIA_MIN_DIFFICULTY


@pytest.mark.parametrize("group", ["subculture", "other"])
def test_other_quizzes_have_no_mania_rules(group):
    api = FakeApi()
    with patch("libs.quiz.choose_group", return_value=group):
        _run(api)

    assert "マニア" not in _prompts(api)[0]


@pytest.mark.parametrize("genre", quiz.GENRES)
def test_prompt_has_only_the_rules_for_its_genre(genre):
    prompt = quiz.build_prompt(genre, 7, ["過去の{問題}"])

    solving = genre in quiz.UNSOURCED_GENRES
    assert (quiz.SOLVING_RULES in prompt) == solving
    assert (quiz.SOURCE_RULES in prompt) == (not solving)
    assert (quiz.WORK_RULES in prompt) == (genre not in quiz.OTHER_GENRES)
    assert (quiz.MANIA_RULES in prompt) == (genre in quiz.MANIA_GENRES)
    # 問題文に波かっこがあっても、そのまま入る
    assert "- 過去の{問題}\n" in prompt


def test_prompt_without_past_questions():
    assert "過去の問題" not in quiz.build_prompt("宇宙", 7, [])


def test_difficulty_stays_the_same_across_retries():
    api = FakeApi(is_wrong=0.9)

    _run(api)

    lines = {
        next(
            line
            for line in body["contents"][0]["parts"][0]["text"].splitlines()
            if line.startswith("難易度:")
        )
        for _, body in api.generated
    }
    assert len(lines) == 1


def test_easy_difficulties_are_not_chosen():
    chosen = set()
    for _ in range(300):
        api = FakeApi()
        with patch("libs.quiz.choose_group", return_value="other"):
            _run(api)
        prompt = api.generated[0][1]["contents"][0]["parts"][0]["text"]
        line = next(line for line in prompt.splitlines() if line.startswith("難易度:"))
        chosen.add(int(line.split("10段階中の")[1].split("(")[0]))

    assert chosen == set(range(5, 11))


def test_every_difficulty_has_a_guide_and_iq_level():
    assert list(quiz.DIFFICULTY_GUIDES) == list(range(1, 11))
    assert set(quiz.IQ_LEVELS) == set(quiz.DIFFICULTY_GUIDES)
