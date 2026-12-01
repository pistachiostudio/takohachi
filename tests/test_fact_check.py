import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from libs import fact_check
from libs.http_client import APIError
from libs.utils import USER_AGENT

QUESTION = "日本の新幹線で、営業運転の最高速度が最も速い車両は？"
CHOICES = ["E7系", "800系", "E5系", "N700S"]
EXPLANATION = "E5系は最高320km/hで走ります。N700Sは山陽新幹線で最高285km/hです。"


def _page(title, text="本文"):
    page = {"title": title, "revisions": [{"slots": {"main": {"content": text}}}]}
    return {"query": {"pages": [page]}}


def _run(pages=None, supported=(), other_answer=0.01):
    """find_unsupported を実行する。supported は、各文が裏付けられる確率(省略した文は0.95)。"""

    async def get(url, params=None, headers=None, timeout=None):
        if pages is not None:
            return pages
        return _page(params["gsrsearch"], f"{params['gsrsearch']}の記事")

    async def decide(input, questions, timeout=30):
        answers = {"other_answer": {"noul": other_answer}}
        for i in range(len(questions) - 1):
            p = supported[i] if i < len(supported) else 0.95
            rest = {"contradicted": 1 - p, "not_found": 0.0}
            answers[f"claim_{i}"] = {"probabilities": {"supported": p, **rest}}
        return answers

    get_mock = AsyncMock(side_effect=get)
    decide_mock = AsyncMock(side_effect=decide)
    sleep = AsyncMock()
    with (
        patch("libs.fact_check.HTTPClient.get", new=get_mock),
        patch("libs.fact_check.gemini_decision.decide", new=decide_mock),
        patch("libs.fact_check.asyncio.sleep", new=sleep),
    ):
        problems = asyncio.run(
            fact_check.find_unsupported(QUESTION, CHOICES, 2, EXPLANATION, ["新幹線"])
        )
    return problems, get_mock, decide_mock, sleep


def test_every_sentence_of_the_explanation_is_checked():
    claims = fact_check.split_claims("問題？", "答え", "1文目。2文目！\n3文目は句点なし")

    assert claims == [
        "「問題？」という問題の正解は「答え」である。",
        "1文目。",
        "2文目！",
        "3文目は句点なし",
    ]


def test_decimals_and_units_are_not_split():
    claims = fact_check.split_claims("問題", "答え", "標高は3,776.12mで、速度は320km/hです。")

    assert claims[1:] == ["標高は3,776.12mで、速度は320km/hです。"]


def test_passes_when_every_claim_is_supported():
    problems, _, decide, _ = _run()

    assert problems == []
    text, questions = decide.await_args.args
    # 不正解の選択肢の記事も根拠として渡す
    for title in (*CHOICES, "新幹線"):
        assert f"### {title}\n{title}の記事" in text
    assert "N700Sは山陽新幹線で最高285km/hです。" in questions["claim_2"]["instructions"]


def test_one_wrong_detail_in_the_explanation_rejects_the_quiz():
    # 正解は合っていても、不正解の選択肢の説明が記事と食い違う場合
    problems, *_ = _run(supported=[0.99, 0.99, 0.05])

    assert problems == ["unsupported_claim_2"]


def test_unsupported_answer_rejects_the_quiz():
    problems, *_ = _run(supported=[0.5])

    assert problems == ["unsupported_claim_0"]


def test_another_possible_answer_rejects_the_quiz():
    problems, *_ = _run(other_answer=0.5)

    assert problems == ["other_answer"]


def test_quiz_without_any_article_is_rejected_without_asking_the_model():
    problems, _, decide, _ = _run(pages={"batchcomplete": True})

    assert problems == ["no_source"]
    decide.assert_not_awaited()


def test_wikipedia_is_accessed_politely():
    _, get, _, sleep = _run()

    # 正解を最初に調べ、同じ言葉は2回調べない
    terms = [call.kwargs["params"]["gsrsearch"] for call in get.await_args_list]
    assert terms == ["E5系", "E7系", "800系", "N700S", "新幹線"]
    for call in get.await_args_list:
        assert call.kwargs["headers"] == {"User-Agent": USER_AGENT}
        assert call.kwargs["params"]["maxlag"] == 5
    assert [call.args for call in sleep.await_args_list] == [(5,)] * 4


def test_number_and_length_of_articles_are_limited():
    async def get(url, params=None, **kwargs):
        return _page(params["gsrsearch"], "あ" * (fact_check.MAX_ARTICLE_CHARS + 1))

    with (
        patch("libs.fact_check.HTTPClient.get", new=AsyncMock(side_effect=get)),
        patch("libs.fact_check.asyncio.sleep", new=AsyncMock()),
    ):
        articles = asyncio.run(fact_check.fetch_articles([str(i) for i in range(20)]))

    assert len(articles) == fact_check.MAX_ARTICLES
    assert {len(text) for text in articles.values()} == {fact_check.MAX_ARTICLE_CHARS}


@pytest.mark.parametrize(
    "response",
    [
        APIError("too many requests", status_code=429),
        [{"error": {"code": "maxlag"}}],
        [{"query": {"pages": [{"title": "本文なし"}]}}],
    ],
)
def test_wikipedia_failure_is_reported_as_unavailable(response):
    with (
        patch("libs.fact_check.HTTPClient.get", new=AsyncMock(side_effect=response)),
        pytest.raises(fact_check.SourceUnavailableError),
    ):
        asyncio.run(fact_check.fetch_articles(["富士山"]))
