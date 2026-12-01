import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from tenacity import wait_none

from libs import fact_check, gemini_decision
from libs.http_client import APIError
from libs.utils import USER_AGENT

QUESTION = "日本の新幹線で、営業運転の最高速度が最も速い車両は？"
CHOICES = ["E7系", "800系", "E5系", "N700S"]
ARTICLES = ["新幹線E5系電車", "新幹線E7系電車", "新幹線800系電車", "新幹線N700S系電車"]
REASON = "E5系は最高320km/hで走ります。"
DETAIL = "N700Sは山陽新幹線で最高285km/hです。"


@pytest.fixture(autouse=True)
def _no_previous_check(monkeypatch):
    monkeypatch.setattr(fact_check, "_last_sent", None)


def _page(title, text="本文", **extra):
    return {"title": title, "revisions": [{"slots": {"main": {"content": text}}}], **extra}


class FakeWikipedia:
    """記事名での取得と検索をまねる。

    pages: {記事名: ページ}、searches: {検索語: 検索結果のページ}、
    redirects / normalized: 指定した名前から実際の記事名への対応
    """

    def __init__(self, pages=None, searches=None, redirects=None, normalized=None):
        self.pages = pages or {}
        self.searches = searches or {}
        self.redirects = redirects or {}
        self.normalized = normalized or {}
        self.titles = []
        self.searched = []
        self.calls = []

    async def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((params, headers))
        if "gsrsearch" in params:
            self.searched.append(params["gsrsearch"])
            found = self.searches.get(params["gsrsearch"], [])
            return {"query": {"pages": found}} if found else {"batchcomplete": True}

        names = params["titles"].split("|")
        self.titles.append(names)
        query = {"pages": []}
        for key, table in (("normalized", self.normalized), ("redirects", self.redirects)):
            query[key] = [{"from": a, "to": b} for a, b in table.items()]
        for name in names:
            title = self.normalized.get(name, name)
            while title in self.redirects:
                title = self.redirects[title]
            query["pages"].append(self.pages.get(title, {"title": title, "missing": True}))
        return {"query": query}


def _fetch(wikipedia, search_terms, choices):
    sleep = AsyncMock()
    with (
        patch("libs.fact_check.HTTPClient.get", new=AsyncMock(side_effect=wikipedia.get)),
        patch("libs.fact_check.asyncio.sleep", new=sleep),
    ):
        articles = asyncio.run(fact_check.fetch_articles(search_terms, choices))
    return articles, sleep


def _check(explanation=REASON + DETAIL, verdicts=(), other_answer=0.01, articles=None):
    """check を実行する。verdicts は、各文の (裏付けあり, 食い違い) の確率。"""
    articles = {"E5系": "E5系の記事", "N700S": "N700Sの記事"} if articles is None else articles

    async def decide(input, questions, timeout=30):
        answers = {"other_answer": {"noul": other_answer}}
        for i in range(len(questions) - 1):
            supported, contradicted = verdicts[i] if i < len(verdicts) else (0.95, 0.01)
            answers[f"claim_{i}"] = {
                "probabilities": {
                    "supported": supported,
                    "contradicted": contradicted,
                    "not_found": 1 - supported - contradicted,
                }
            }
        return answers

    fetch = AsyncMock(return_value=articles)
    decide_mock = AsyncMock(side_effect=decide)
    with (
        patch("libs.fact_check.fetch_articles", new=fetch),
        patch("libs.fact_check.gemini_decision.decide_long", new=decide_mock),
    ):
        result = asyncio.run(
            fact_check.check(QUESTION, CHOICES, 2, explanation, ["新幹線"], ARTICLES)
        )
    return result, fetch, decide_mock


# --- 記事の取得 ---


def test_exact_titles_are_fetched_in_one_request():
    names = ["枕草子", "清少納言", "土佐日記", "徒然草"]
    wikipedia = FakeWikipedia(pages={name: _page(name, f"{name}の記事") for name in names})

    articles, _ = _fetch(wikipedia, names[:2], ["枕草子", *names[2:]])

    assert articles == {name: f"{name}の記事" for name in names}
    # 選択肢の記事を先に調べる(1回の取得にまとめる)
    assert wikipedia.titles == [["枕草子", "土佐日記", "徒然草", "清少納言"]]
    assert wikipedia.searched == []


def test_normalized_and_redirected_titles_are_followed():
    wikipedia = FakeWikipedia(
        pages={"新幹線E5系・H5系電車": _page("新幹線E5系・H5系電車", "最高320km/h")},
        normalized={"e5系": "E5系"},
        redirects={"E5系": "E5系電車", "E5系電車": "新幹線E5系・H5系電車"},
    )

    articles, _ = _fetch(wikipedia, [], ["e5系"])

    assert articles == {"新幹線E5系・H5系電車": "最高320km/h"}
    assert wikipedia.searched == []


@pytest.mark.parametrize(
    "page",
    [
        _page("ヘラ", "一覧", pageprops={"disambiguation": ""}),
        _page("ヘラ", "一覧\n{{Aimai}}"),
        _page("ヘラ", "一覧\n{{ 曖昧さ回避 }}"),
    ],
)
def test_disambiguation_page_is_replaced_by_searching_with_the_topic(page):
    # 実際に「ヘラ」で曖昧さ回避ページを取得し、正しい問題を不合格にした
    wikipedia = FakeWikipedia(
        pages={"ヘラ": page, "ゼウス": _page("ゼウス", "最高神")},
        searches={"ヘラ ゼウス": [_page("ヘーラー", "結婚の女神", index=2), page | {"index": 1}]},
    )

    articles, _ = _fetch(wikipedia, ["ゼウス"], ["ヘラ"])

    assert articles == {"ゼウス": "最高神", "ヘーラー": "結婚の女神"}
    assert wikipedia.searched == ["ヘラ ゼウス"]


def test_search_falls_back_to_the_name_alone():
    wikipedia = FakeWikipedia(searches={"光合成の仕組み": [_page("光合成", index=1)]})

    articles, _ = _fetch(wikipedia, ["植物"], ["光合成の仕組み"])

    assert articles == {"光合成": "本文"}
    assert wikipedia.searched == ["光合成の仕組み 植物", "光合成の仕組み", "植物"]


def test_names_that_cannot_be_titles_are_only_searched():
    wikipedia = FakeWikipedia(pages={"C言語": _page("C言語")})

    _fetch(wikipedia, ["C言語"], ["A|B", "C#"])

    assert wikipedia.titles == [["C言語"]]
    assert {"A|B", "C#"} <= set(wikipedia.searched)


def test_page_without_text_is_treated_as_missing():
    wikipedia = FakeWikipedia(pages={"富士山": {"title": "富士山"}})

    assert _fetch(wikipedia, [], ["富士山"])[0] == {}


def test_wikipedia_is_accessed_politely():
    wikipedia = FakeWikipedia()

    _, sleep = _fetch(wikipedia, ["新幹線"], CHOICES)

    for params, headers in wikipedia.calls:
        assert headers == {"User-Agent": USER_AGENT}
        assert params["maxlag"] == 5
    assert [call.args for call in sleep.await_args_list] == [(5,)] * len(wikipedia.calls)


def test_number_and_length_of_articles_are_limited():
    names = [str(i) for i in range(20)]
    long_text = "あ" * (fact_check.MAX_ARTICLE_CHARS + 1)
    wikipedia = FakeWikipedia(pages={name: _page(name, long_text) for name in names})

    articles, _ = _fetch(wikipedia, names[:4], names[4:])

    assert len(articles) == fact_check.MAX_ARTICLES
    assert {len(text) for text in articles.values()} == {fact_check.MAX_ARTICLE_CHARS}


@pytest.mark.parametrize(
    "response",
    [
        APIError("too many requests", status_code=429),
        APIError("timeout"),
        [{"error": {"code": "maxlag"}}],
        [{"error": {"code": "ratelimited"}}],
        [{"error": {"code": "internal_api_error_DBQueryError"}}],
    ],
)
def test_wikipedia_failure_is_reported_as_unavailable(response):
    with (
        patch("libs.fact_check.HTTPClient.get", new=AsyncMock(side_effect=response)),
        patch("libs.fact_check.asyncio.sleep", new=AsyncMock()),
        pytest.raises(fact_check.SourceUnavailableError),
    ):
        asyncio.run(fact_check.fetch_articles([], ["富士山"]))


@pytest.mark.parametrize(
    "error",
    [
        {"error": {"code": "cirrussearch-query-too-long"}},
        APIError("bad request", status_code=400),
        APIError("uri too long", status_code=414),
    ],
)
def test_error_of_one_request_is_not_treated_as_an_outage(error):
    found = {"query": {"pages": [_page("富士山")]}}
    # 記事名での取得だけがエラーになっても、検索で続ける
    with (
        patch("libs.fact_check.HTTPClient.get", new=AsyncMock(side_effect=[error, found])),
        patch("libs.fact_check.asyncio.sleep", new=AsyncMock()),
    ):
        articles = asyncio.run(fact_check.fetch_articles([], ["富士山"]))

    assert articles == {"富士山": "本文"}


def test_long_names_stay_within_wikipedia_limits():
    wikipedia = FakeWikipedia()

    _fetch(wikipedia, ["い" * 150], ["あ" * 150])

    assert wikipedia.titles == []  # 記事名としては長すぎるので、検索だけをする
    assert max(len(text) for text in wikipedia.searched) == fact_check.MAX_SEARCH_CHARS


def test_unused_parts_are_removed_but_the_infobox_is_kept():
    text = (
        '{{鉄道車両\n| 最高運転速度 = 山陽：300km/h<ref name="a">出典1</ref><ref name="a" />\n}}\n'
        "<!-- 編集者向けの\nメモ -->'''N700S'''は[[新幹線]]の車両。<references />\n"
        "[[ファイル:n700s.jpg|thumb|[[東京駅]]の車両]]\n[[Category:新幹線]]"
    )
    wikipedia = FakeWikipedia(pages={"N700S": _page("N700S", text)})

    article = _fetch(wikipedia, [], ["N700S"])[0]["N700S"]

    assert "最高運転速度 = 山陽：300km/h" in article
    assert "[[新幹線]]の車両" in article
    for unused in ("出典1", "編集者", "n700s.jpg", "東京駅", "Category"):
        assert unused not in article


# --- 資料の選び方 ---


def _filler(name, count=200):
    """確認する文と関係のない、長い記事の本文を作る。"""
    return [f"{name}についての無関係な記述{i}。" + "あいうえお" * 40 for i in range(count)]


def test_sources_are_limited_in_total():
    articles = {f"記事{i}": "\n".join(_filler(f"話題{i}")) for i in range(8)}

    sources = fact_check.select_sources(articles, ["正解は富士山である。"])

    assert len(sources) <= fact_check.MAX_SOURCE_CHARS
    assert len(sources) > fact_check.MAX_SOURCE_CHARS * 0.9
    # どの記事も、何の記事かが分かる先頭は入っている
    for i in range(8):
        assert f"### 記事{i}\n話題{i}についての無関係な記述0。" in sources


def test_relevant_part_is_found_even_at_the_end_of_a_long_article():
    fact = "ペコリーノ・ロマーノは羊乳から作られるチーズである。"
    articles = {
        "カルボナーラ": "\n".join(_filler("料理")),
        "ペコリーノ・ロマーノ": "\n".join([*_filler("チーズ"), fact, *_filler("産地", 5)]),
    }

    sources = fact_check.select_sources(articles, ["ペコリーノ・ロマーノは羊乳のチーズだ。"])

    assert fact in sources
    # 元の記事の順番を保ち、省いた部分は「…」で分かるようにする
    assert sources.index("チーズについての無関係な記述0。") < sources.index(fact)
    assert "\n…\n" in sources


def test_answer_article_gets_a_longer_lead():
    articles = {name: "\n".join(_filler(name)) for name in ("正解", "不正解")}

    with patch("libs.fact_check.MAX_SOURCE_CHARS", 2_300):
        answer, wrong = fact_check.select_sources(articles, ["関係ない"]).split("### 不正解")

    assert len(answer) > len(wrong) * 2


def test_short_articles_are_used_as_they_are():
    articles = {"富士山": "富士山は日本一高い山。\n標高は3,776m。", "北岳": "北岳は2番目に高い。"}

    sources = fact_check.select_sources(articles, ["富士山は日本一高い。"])

    assert sources == (
        "### 富士山\n富士山は日本一高い山。\n標高は3,776m。\n\n### 北岳\n北岳は2番目に高い。"
    )


def test_long_lines_and_empty_articles_are_handled():
    sources = fact_check.select_sources({"空": " \n ", "長い": "あ" * 50_000}, ["い"])

    assert "### 空" not in sources
    assert 0 < len(sources) <= fact_check.MAX_SOURCE_CHARS


# --- 利用上限 ---


def _decide(side_effect, elapsed=0):
    """前回の照合から elapsed 秒たった状態で、判定モデルに送る。待った秒数も返す。"""
    clock = [1000.0]

    async def sleep(seconds):
        waited.append(seconds)
        clock[0] += seconds

    waited = []
    decide = AsyncMock(side_effect=side_effect)
    fact_check._last_sent = None if elapsed is None else clock[0] - elapsed
    with (
        patch("libs.fact_check.gemini_decision.decide_long", new=decide),
        patch("libs.fact_check.asyncio.sleep", new=sleep),
        patch("libs.fact_check.time.monotonic", side_effect=lambda: clock[0]),
    ):
        try:
            result = asyncio.run(fact_check._decide("資料", {}))
        except Exception as e:
            result = e
    return result, decide.await_count, waited


@pytest.mark.parametrize(("elapsed", "expected"), [(None, []), (5, [60]), (300, [0])])
def test_checks_are_spaced_out(elapsed, expected):
    assert _decide([{"ok": 1}], elapsed) == ({"ok": 1}, 1, expected)


def test_rate_limit_is_retried_once_after_waiting():
    limited = APIError("too many requests", status_code=429)

    assert _decide([limited, {"ok": 1}], None) == ({"ok": 1}, 2, [65])


def test_rate_limit_is_reported_when_waiting_does_not_help():
    limited = APIError("too many requests", status_code=429)

    result, count, _ = _decide([limited, limited], None)

    assert isinstance(result, fact_check.QuotaExceededError)
    assert count == 2


@pytest.mark.parametrize(
    ("status", "error", "posts"),
    [(429, fact_check.QuotaExceededError, 2), (503, APIError, 3)],
)
def test_number_of_requests_actually_sent(monkeypatch, status, error, posts):
    # 通信だけを置き換え、共通の再試行も含めて、資料を何回送るかを確かめる
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini")
    monkeypatch.setattr(gemini_decision.decide_long.retry, "wait", wait_none())
    post = AsyncMock(side_effect=APIError("error", status_code=status))
    with (
        patch("libs.http_client.HTTPClient.post", new=post),
        patch("libs.fact_check.CHECK_INTERVAL_SECONDS", 0),
        pytest.raises(error),
    ):
        asyncio.run(fact_check._decide("資料", {}))

    assert post.await_count == posts


def test_other_errors_are_not_retried():
    error = APIError("bad request", status_code=400)

    result, count, waited = _decide([error], None)

    assert (result, count, waited) == (error, 1, [])


# --- 照らし合わせ ---


def test_sentences_are_split_without_breaking_numbers():
    text = "標高は3,776.12mです。2文目！\n3文目は句点なし"

    assert fact_check.split_sentences(text) == [
        "標高は3,776.12mです。",
        "2文目！",
        "3文目は句点なし",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "『ラブライブ!』は作品です。2文目です。",
            ["『ラブライブ!』は作品です。", "2文目です。"],
        ),
        ("モーニング娘。は歌手です。2文目。", ["モーニング娘。は歌手です。", "2文目。"]),
        ("けいおん!の作者です。次です。", ["けいおん!の作者です。", "次です。"]),
        ("「行く。」と言った。次の文。", ["「行く。」と言った。", "次の文。"]),
        ("3!=6です。N700Sは速い。", ["3!=6です。", "N700Sは速い。"]),
        ("本当ですか！？そうです。", ["本当ですか！？", "そうです。"]),
        # かっこが閉じていない場合は、分けずにまとめて確認する
        ("「閉じない。次の文。", ["「閉じない。次の文。"]),
    ],
)
def test_names_with_punctuation_are_not_split(text, expected):
    assert fact_check.split_sentences(text) == expected


def test_passes_when_everything_is_supported():
    result, fetch, decide = _check()

    assert result == fact_check.FactCheck([], REASON + DETAIL)
    # 選択肢の言葉ではなく、選択肢ごとの正式な記事名で調べる
    fetch.assert_awaited_once_with(["新幹線"], ARTICLES)
    text, questions = decide.await_args.args
    assert "### N700S\nN700Sの記事" in text
    assert "「E5系」である" in questions["claim_0"]["instructions"]
    assert DETAIL in questions["claim_2"]["instructions"]


def test_contradiction_rejects_the_quiz():
    # 正解は合っていても、不正解の選択肢の説明が記事と食い違う場合
    result, *_ = _check(verdicts=[(0.99, 0.0), (0.99, 0.0), (0.05, 0.9)])

    assert result.problems == ["contradicted_claim_2"]


def test_unsupported_detail_is_removed_from_the_explanation():
    # 実際に「枕草子」の問題で出た確率。正しい問題なので、2文目だけを削って使う
    result, *_ = _check(verdicts=[(0.744, 0.1), (0.942, 0.0), (0.566, 0.189)])

    assert result == fact_check.FactCheck([], REASON)


def test_unsupported_answer_rejects_the_quiz():
    result, *_ = _check(verdicts=[(0.6, 0.1)])

    assert result.problems == ["unsupported_answer"]


def test_unsupported_reason_rejects_the_quiz():
    result, *_ = _check(verdicts=[(0.9, 0.0), (0.6, 0.1)])

    assert result.problems == ["unsupported_explanation"]


def test_another_possible_answer_rejects_the_quiz():
    result, *_ = _check(other_answer=0.5)

    assert result.problems == ["other_answer"]


def test_quiz_without_any_article_is_rejected_without_asking_the_model():
    result, _, decide = _check(articles={})

    assert result.problems == ["no_source"]
    decide.assert_not_awaited()
