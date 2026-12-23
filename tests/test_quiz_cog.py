import asyncio
import sqlite3
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.quiz import Quiz as QuizCog
from cogs.quiz import (
    QUIZ_LIFETIME,
    REVEAL_TIMES,
    STOCK_LOW,
    STOCK_TARGET,
    QuizTest,
    _add_user_quiz,
    is_production,
)
from libs import quiz_db, trivia
from libs.fallback_quizzes import _ENTRIES, get_fallback_quizzes
from libs.gemini import PREFERRED_MODELS, STOCK_MODELS
from libs.quiz import (
    GENRES,
    IQ_LEVELS,
    MAX_CHOICE_CHARS,
    MAX_EXPLANATION_CHARS,
    MAX_QUESTION_CHARS,
    SAVING_MAX_ATTEMPTS,
    Quiz,
    make_user_quiz,
)
from libs.utils import JST, now_jst
from views.quiz import (
    RANKING_TITLE,
    REVEAL_TITLE,
    USER_QUIZ_MARK,
    QuizButton,
    build_quiz_embed,
    build_quiz_view,
    build_ranking_embed,
    build_result_embed,
    build_reveal_embeds,
    escape_markdown,
)

DAY = "2026-12-01"
QUIZ = Quiz("地理", 8, "一番高い山は？", ["北岳", "富士山", "槍ヶ岳", "穂高岳"], 1, "解説文", "m")


@pytest.fixture(autouse=True)
def _db(monkeypatch, tmp_path):
    monkeypatch.setattr(quiz_db, "DB_PATH", str(tmp_path / "test.db"))


def _save(day=DAY):
    with quiz_db.connect() as conn:
        quiz_db.save_quiz(conn, day, QUIZ)


# --- DB ---


def test_saved_quiz_can_be_loaded():
    _save()

    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, DAY) == quiz_db.StoredQuiz(QUIZ, None, False)
        assert quiz_db.get_quiz(conn, "2026-12-02") is None


def test_only_one_quiz_per_day():
    _save()

    with pytest.raises(sqlite3.IntegrityError):
        _save()


def test_first_answer_is_final():
    _save()

    with quiz_db.connect() as conn:
        first = quiz_db.record_answer(conn, DAY, 42, 0)
        second = quiz_db.record_answer(conn, DAY, 42, 1)

        assert first.is_new is True
        assert second.is_new is False
        saved = conn.execute("select choice from quiz_answers").fetchall()
        assert saved == [(0,)]
        assert quiz_db.get_stats(conn, 42) == (0, 1)


def test_answer_for_unknown_quiz_is_not_recorded():
    with quiz_db.connect() as conn:
        assert quiz_db.record_answer(conn, DAY, 42, 0) is None
        assert quiz_db.get_stats(conn, 42) == (0, 0)


def test_stats_are_per_user_and_skip_voided_quizzes():
    for day in (DAY, "2026-12-02", "2026-12-03"):
        _save(day)

    with quiz_db.connect() as conn:
        quiz_db.record_answer(conn, DAY, 42, 1)
        quiz_db.record_answer(conn, "2026-12-02", 42, 0)
        quiz_db.record_answer(conn, "2026-12-03", 42, 0)
        quiz_db.record_answer(conn, DAY, 99, 0)

        assert quiz_db.void_quiz(conn, "2026-12-03") is True
        assert quiz_db.void_quiz(conn, "2000-01-01") is False
        assert quiz_db.get_stats(conn, 42) == (1, 2)
        assert quiz_db.get_stats(conn, 99) == (0, 1)


def _results():
    with quiz_db.connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("select * from quiz_results order by quiz_date").fetchall()
        return [dict(row) for row in rows]


def test_results_show_every_quiz_with_its_accuracy():
    _save()
    _save("2026-12-02")
    with quiz_db.connect() as conn:
        quiz_db.mark_posted(conn, "2026-12-02", 555)
        for user_id, choice in ((1, 1), (2, 1), (3, 1), (4, 0)):
            quiz_db.record_answer(conn, DAY, user_id, choice)

    answered, unanswered = _results()

    assert (answered["question"], answered["correct_answer"]) == ("一番高い山は？", "富士山")
    assert (answered["answer_count"], answered["correct_count"]) == (4, 3)
    assert answered["accuracy"] == 0.75
    # 誰も答えていない問題は「正答率0%」と区別する
    assert (unanswered["answer_count"], unanswered["correct_count"]) == (0, 0)
    assert unanswered["accuracy"] is None


def test_results_skip_quizzes_that_were_never_posted():
    _save()

    assert _results() == []


def test_results_keep_voided_quiz_with_a_flag():
    _save()
    with quiz_db.connect() as conn:
        quiz_db.mark_posted(conn, DAY, 555)
        quiz_db.void_quiz(conn, DAY)

    assert [row["voided"] for row in _results()] == [1]


def test_results_are_added_to_an_existing_db_without_losing_answers():
    # ビューを追加する前のバージョンで作ったDB
    _save()
    with quiz_db.connect() as conn:
        quiz_db.record_answer(conn, DAY, 42, 1)
        conn.execute("drop view quiz_results")
        conn.commit()

    assert [row["correct_count"] for row in _results()] == [1]


# --- 表示とボタン ---


def test_quiz_embed_shows_difficulty_but_not_the_answer():
    embed = build_quiz_embed(QUIZ)

    assert "8/10(IQ130レベル)" in embed.description
    assert "**2.** 富士山" in embed.description
    assert "解説文" not in embed.description


def test_longest_quiz_fits_in_discord_limits():
    quiz = QUIZ._replace(
        question="あ" * MAX_QUESTION_CHARS,
        choices=[str(i) + "あ" * (MAX_CHOICE_CHARS - 1) for i in range(4)],
        explanation="あ" * MAX_EXPLANATION_CHARS,
    )
    stored = quiz_db.StoredQuiz(quiz, None, True)

    assert len(build_quiz_embed(quiz).description) <= 4096
    assert len(build_result_embed(stored, 0).description) <= 4096
    assert _fits(build_reveal_embeds(quiz, 1))


def _fits(embeds):
    """Discordの上限(説明は4096文字、1回の投稿の合計は6000文字)に収まるか。"""
    return all(len(e.description) <= 4096 for e in embeds) and sum(map(len, embeds)) <= 6000


def test_embeds_with_many_symbols_fit_in_discord_limits():
    quiz = QUIZ._replace(
        question="*" * MAX_QUESTION_CHARS,
        choices=["*" * (MAX_CHOICE_CHARS - i) for i in range(4)],
        explanation="*" * MAX_EXPLANATION_CHARS,
    )
    stored = quiz_db.StoredQuiz(quiz, None, True)

    assert len(build_quiz_embed(quiz).description) <= 4096
    assert len(build_result_embed(stored, 0).description) <= 4096
    assert _fits(build_reveal_embeds(quiz, 1))
    # 1文字ごとに改行しても収まる
    lines = quiz._replace(question="*\n" * (MAX_QUESTION_CHARS // 2))
    assert len(build_quiz_embed(lines).description) <= 4096


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("__init__", r"\_\_init\_\_"),
        ("**kwargs", r"\*\*kwargs"),
        ("||答え||", r"\|\|答え\|\|"),
        (r"C:\temp", r"C:\\temp"),
        ("[名前](https://example.com)", r"\[名前](https://example.com)"),
        ("-5", r"\-5"),
        ("  - 項目", r"  \- 項目"),
        ("1行目\n\n# 3行目", "1行目\n\n\\# 3行目"),
        # URLと、書式にならない記号はそのまま残す
        ("https://ja.wikipedia.org/wiki/a_b", "https://ja.wikipedia.org/wiki/a_b"),
        ("C# と 3-1 の答え", "C# と 3-1 の答え"),
    ],
)
def test_symbols_are_shown_as_written(text, expected):
    assert escape_markdown(text) == expected


def test_symbols_are_escaped_everywhere_in_the_quiz():
    quiz = QUIZ._replace(
        question="__q__", choices=["__init__", "init", "*a", "**a"], correct=0, explanation="`x`"
    )
    embed = build_quiz_embed(quiz)
    result = build_result_embed(quiz_db.StoredQuiz(quiz, None, False), 2)

    assert r"### \_\_q\_\_" in embed.description
    assert r"**1.** \_\_init\_\_" in embed.description
    assert r"3. \*a" in result.description
    assert r"1. \_\_init\_\_" in result.description
    assert r"\`x\`" in result.description


def test_every_line_of_the_question_is_a_heading():
    embed = build_quiz_embed(QUIZ._replace(question="次のうち、\n\n一番高い山は？"))

    assert "### 次のうち、\n### 一番高い山は？\n**1.**" in embed.description


def test_result_embed_mentions_voided_quiz():
    stored = quiz_db.StoredQuiz(QUIZ, "1", True)

    assert "集計対象外" in build_result_embed(stored, 1).description


def _press(choice, user_id=42, quiz_date=DAY):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = MagicMock(id=user_id)
    interaction.response = MagicMock(defer=AsyncMock())
    interaction.followup = MagicMock(send=AsyncMock())

    async def scenario():
        # 再起動後と同じく、custom_idだけからボタンを復元して押す
        custom_id = build_quiz_view(quiz_date).children[choice].custom_id
        match = QuizButton.__discord_ui_compiled_template__.fullmatch(custom_id)
        button = await QuizButton.from_custom_id(interaction, MagicMock(), match)
        await button.callback(interaction)

    asyncio.run(scenario())
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
    return interaction.followup.send.await_args


def test_view_is_persistent_with_four_numbered_buttons():
    async def scenario():
        view = build_quiz_view(DAY)
        assert view.is_persistent()
        assert [child.item.label for child in view.children] == ["1", "2", "3", "4"]

    asyncio.run(scenario())


def test_button_replies_privately_with_result_and_explanation():
    _save()

    embed = _press(1).kwargs["embed"]

    assert "正解です" in embed.title
    assert "解説文" in embed.description


def test_second_press_only_says_already_answered():
    _save()
    _press(1)

    for choice in (1, 0):
        call = _press(choice)
        assert call.args == ("本日のクイズにはもう回答済みです",)
        assert "embed" not in call.kwargs


def test_answer_is_hidden_when_saving_fails():
    _save()
    with patch("views.quiz._record_answer", side_effect=sqlite3.OperationalError("locked")):
        call = _press(1)

    assert "記録できませんでした" in call.args[0]
    assert "embed" not in call.kwargs


def test_button_for_unknown_quiz():
    assert "見つかりません" in _press(1).args[0]


# --- 出題 ---


class FakeChannel:
    def __init__(self, history=(), send_error=None):
        self._history = history
        self.send = AsyncMock(return_value=MagicMock(id=555), side_effect=send_error)

    async def history(self, **kwargs):
        for message in self._history:
            yield message


def _cog():
    bot = MagicMock()
    bot.user.id = 1
    return QuizCog(bot)


def _today():
    return now_jst().date().isoformat()


def _prepare(times=1, create=None):
    """同じ日のクイズの準備を、times 回同時に行う。"""
    create = create or AsyncMock(return_value=QUIZ)

    async def scenario():
        cog = _cog()
        return await asyncio.gather(*(cog.prepare_quiz(_today()) for _ in range(times)))

    with patch("cogs.quiz.create_quiz", new=create):
        return asyncio.run(scenario()), create


def test_prepare_creates_only_one_quiz_and_does_not_post_it():
    results, create = _prepare(times=2)

    assert results == [QUIZ, QUIZ]
    create.assert_awaited_once_with([], models=None, timeout=60, save_quota=False)
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()).message_id is None


def test_prepare_can_be_retried_after_failure():
    results, _ = _prepare(create=AsyncMock(return_value=None))
    assert results == [None]

    results, _ = _prepare()
    assert results == [QUIZ]


# --- 必ず出題するための備え ---

FALLBACKS = [QUIZ._replace(question=q) for q in ("予備1", "予備2")]


def _claim(day, fallbacks=FALLBACKS):
    with quiz_db.connect() as conn:
        stored, is_new = quiz_db.claim_daily_quiz(conn, day, fallbacks)
        return stored.quiz.question, is_new


def _message_id(day):
    with quiz_db.connect() as conn:
        return quiz_db.get_quiz(conn, day).message_id


def _sent_message(day, message_id=777):
    """クイズの投稿が、チャンネルの履歴に残っている状態を作る。"""
    button = MagicMock(custom_id=f"quiz:{day}:0")
    message = MagicMock(id=message_id, components=[MagicMock(children=[button])])
    message.author.id = 1
    return message


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")


@pytest.fixture
def sleep():
    with patch("cogs.quiz.asyncio.sleep", new=AsyncMock()) as mock:
        yield mock


def test_oldest_stock_is_used_first_and_stays_the_same_for_the_day():
    with quiz_db.connect() as conn:
        quiz_db.save_quiz(conn, "stock-2", QUIZ._replace(question="新しい"))
        quiz_db.save_quiz(conn, "stock-1", QUIZ._replace(question="古い"))

    assert _claim("2026-12-02") == ("古い", True)
    assert _claim("2026-12-02") == ("古い", False)
    assert _claim("2026-12-03") == ("新しい", True)
    with quiz_db.connect() as conn:
        assert quiz_db.count_waiting(conn, quiz_db.STOCK_PREFIX) == 0


def _user_quiz(question):
    return make_user_quiz(question, "正解", ["a", "b", "c"], "解説")


def test_user_quizzes_come_first_then_stock_then_fallback():
    _save("stock-1")  # 作り置きのほうが先にあっても、投稿を優先する
    assert _add_user_quiz(1529875810931052585, _user_quiz("投稿2")) == 1
    assert _add_user_quiz(1529875810931052584, _user_quiz("投稿1")) == 2

    questions = [_claim(f"2026-12-{day:02}")[0] for day in range(2, 6)]

    assert questions == ["投稿1", "投稿2", QUIZ.question, "予備1"]


def test_user_quiz_submitted_later_waits_for_the_next_day():
    _save("stock-1")
    assert _claim("2026-12-02") == (QUIZ.question, True)

    _add_user_quiz(1, _user_quiz("投稿"))

    assert _claim("2026-12-02") == (QUIZ.question, False)
    assert _claim("2026-12-03") == ("投稿", True)


def test_retrying_a_submission_does_not_add_it_twice():
    quiz = _user_quiz("投稿")

    assert _add_user_quiz(1, quiz) == 1
    assert _add_user_quiz(1, quiz) == 1


def test_retrying_after_an_edit_saves_the_edited_quiz():
    # 1回目は保存できていたのに失敗と表示され、内容を直してやり直した場合
    _add_user_quiz(1, _user_quiz("直す前"))

    assert _add_user_quiz(1, _user_quiz("直した後")) == 1
    assert _claim(DAY) == ("直した後", True)


def test_failing_to_count_is_not_a_saving_failure():
    error = sqlite3.OperationalError("disk I/O error")
    with patch("libs.quiz_db.count_waiting", side_effect=error):
        assert _add_user_quiz(1, _user_quiz("投稿")) is None

    assert _claim(DAY) == ("投稿", True)


def test_user_quizzes_are_not_used_in_gemini_prompts():
    _add_user_quiz(1, _user_quiz("出題前の投稿"))
    _add_user_quiz(2, _user_quiz("出題前の投稿2"))
    _claim(DAY)
    _save("2026-12-02")

    with quiz_db.connect() as conn:
        # 出題前と出題後のどちらの投稿も含まない
        assert quiz_db.recent_quizzes(conn) == [(QUIZ.genre, QUIZ.question)]


def test_author_can_answer_their_own_quiz():
    quiz = _user_quiz("投稿")
    _add_user_quiz(1, quiz)
    _claim(DAY)

    assert "正解です" in _press(quiz.correct).kwargs["embed"].title
    with quiz_db.connect() as conn:
        assert quiz_db.get_stats(conn, 42) == (1, 1)


def test_waiting_user_quiz_is_not_listed_in_results():
    _add_user_quiz(1, _user_quiz("投稿"))

    assert _results() == []


def test_user_quiz_embed_has_no_difficulty():
    embed = build_quiz_embed(_user_quiz("投稿"))

    assert embed.description.startswith(USER_QUIZ_MARK)
    assert "ジャンル" not in embed.description
    assert "難易度" not in embed.description
    assert "IQ" not in embed.footer.text
    assert "Powered by" not in embed.footer.text


def test_user_quiz_is_marked_but_anonymous():
    quiz = _user_quiz("投稿")
    with quiz_db.connect() as conn:
        quiz_db.save_user_quiz(conn, "user-1234567890", quiz)

    embeds = [build_quiz_embed(quiz), *build_reveal_embeds(quiz, 0.5)]

    assert USER_QUIZ_MARK in embeds[0].description
    assert USER_QUIZ_MARK in embeds[1].description  # 答え合わせにも付ける
    # 投稿者が分かる情報(IDなど)は出さない
    for embed in embeds:
        assert "1234567890" not in str(embed.to_dict())


def test_every_quiz_footer_invites_people_to_submit():
    for quiz in (QUIZ, _user_quiz("投稿"), *get_fallback_quizzes()):
        last_line = build_quiz_embed(quiz).footer.text.splitlines()[-1]
        assert "/quizadd でオリジナルの問題を追加できるよ" in last_line


def test_quizadd_opens_the_first_form_and_saves_the_quiz():
    async def scenario():
        interaction = MagicMock(id=1529875810931052584)
        interaction.response.send_modal = AsyncMock()
        await QuizCog.quizadd.callback(_cog(), interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        assert modal.title == "クイズの問題を投稿(1/2)"
        assert await modal.submission.save(_user_quiz("投稿")) == 1

    asyncio.run(scenario())

    assert _claim(DAY) == ("投稿", True)


def test_everyone_can_use_quizadd():
    assert QuizCog.quizadd.default_permissions is None
    assert not QuizCog.quizadd.checks


def test_fallback_quizzes_never_run_out():
    questions = [_claim(f"2026-12-{day:02}")[0] for day in range(2, 7)]

    # まだ出していないものから使い、なくなったら一番前に出したものを使う
    assert questions == ["予備1", "予備2", "予備1", "予備2", "予備1"]


def test_quiz_voided_before_posting_is_replaced():
    _claim("2026-12-02")
    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, "2026-12-02")
    assert _claim("2026-12-02") == ("予備2", True)

    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, "2026-12-02")
    assert _claim("2026-12-02") == ("予備1", True)


def test_quiz_voided_after_posting_is_not_replaced():
    _claim("2026-12-02")
    with quiz_db.connect() as conn:
        quiz_db.mark_posted(conn, "2026-12-02", 555)
        quiz_db.void_quiz(conn, "2026-12-02")

    assert _claim("2026-12-02") == ("予備1", False)


def test_answered_quiz_is_never_replaced():
    _claim(DAY)
    with quiz_db.connect() as conn:
        quiz_db.record_answer(conn, DAY, 42, 0)
        quiz_db.void_quiz(conn, DAY)

    assert _claim(DAY) == ("予備1", False)


def _void_today():
    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, _today())


def _today_question():
    with quiz_db.connect() as conn:
        return quiz_db.get_quiz(conn, _today()).quiz.question


def test_voiding_an_unrecorded_post_does_not_change_its_quiz(production):
    # 投稿できたが記録に失敗し、その間に対象外にした場合
    _save(_today())
    cog, channel = _cog(), FakeChannel()
    with patch("cogs.quiz._mark_posted", side_effect=sqlite3.OperationalError("locked")):
        _post_daily(cog, channel)
    _void_today()

    assert asyncio.run(cog.get_daily_quiz(channel, _today())) is None
    assert _today_question() == QUIZ.question
    assert _message_id(_today()) == "555"


def test_voiding_an_unrecorded_post_is_safe_after_a_restart(production):
    # 再起動でメモリ上の記録がなくなっても、履歴から投稿済みだと分かる
    _save(_today())
    _void_today()
    channel = FakeChannel(history=[_sent_message(_today())])

    assert asyncio.run(_cog().get_daily_quiz(channel, _today())) is None
    assert _today_question() == QUIZ.question
    assert _message_id(_today()) == "777"


def test_answered_quiz_is_not_posted_again_without_any_record(production):
    _save(_today())
    _press(0, quiz_date=_today())
    _void_today()

    assert asyncio.run(_cog().get_daily_quiz(FakeChannel(), _today())) is None
    assert _today_question() == QUIZ.question


def test_voided_quiz_that_was_never_posted_is_replaced(production):
    _save(_today())
    _void_today()

    quiz = asyncio.run(_cog().get_daily_quiz(FakeChannel(), _today()))

    assert quiz.model == "予備の問題"


def test_stock_is_not_listed_in_results():
    _save("stock-1")

    assert _results() == []


def test_fallback_quizzes_are_valid():
    quizzes = get_fallback_quizzes()

    assert len(quizzes) >= 14
    assert len({quiz.question for quiz in quizzes}) == len(quizzes)
    for quiz in quizzes:
        assert quiz.genre in GENRES
        assert quiz.difficulty in IQ_LEVELS
        assert len(set(quiz.choices)) == 4
        assert quiz.explanation
        assert build_quiz_embed(quiz).description


def test_fallback_answers_survive_the_shuffle():
    expected = {entry[2]: entry[3] for entry in _ENTRIES}

    for _ in range(20):
        for quiz in get_fallback_quizzes():
            assert quiz.choices[quiz.correct] == expected[quiz.question]


def test_quiz_is_always_available_without_gemini_or_stock(production, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with patch("cogs.quiz.create_quiz", new=AsyncMock()) as create:
        quiz = asyncio.run(_cog().get_daily_quiz(FakeChannel(), _today()))

    assert quiz.model == "予備の問題"
    create.assert_not_awaited()


def test_daily_quiz_is_not_used_outside_production(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "takohachi-pr-294")

    assert asyncio.run(_cog().get_daily_quiz(FakeChannel(), _today())) is None


def test_database_error_is_retried(production, sleep):
    result = (quiz_db.StoredQuiz(QUIZ, None, False), True)
    with patch("cogs.quiz._claim", side_effect=[sqlite3.OperationalError("locked"), result]):
        assert asyncio.run(_cog().get_daily_quiz(FakeChannel(), _today())) == QUIZ


def test_database_outage_does_not_stop_the_morning_post(production, sleep):
    with patch("cogs.quiz._claim", side_effect=sqlite3.OperationalError("locked")) as claim:
        assert asyncio.run(_cog().get_daily_quiz(FakeChannel(), _today())) is None
    assert claim.call_count == 3


def test_already_sent_quiz_is_not_sent_again(production):
    # 投稿には成功したが、記録する前に落ちた場合
    _save(_today())
    channel = FakeChannel(history=[_sent_message(_today())])

    assert asyncio.run(_cog().get_daily_quiz(channel, _today())) is None
    assert _message_id(_today()) == "777"


def test_quiz_is_still_posted_when_history_cannot_be_read(production):
    _save(_today())
    channel = FakeChannel()
    channel.history = MagicMock(side_effect=RuntimeError("forbidden"))

    assert asyncio.run(_cog().get_daily_quiz(channel, _today())) == QUIZ


def _post_daily(cog, channel, times=1):
    async def scenario():
        await asyncio.gather(
            *(cog.post_daily_quiz(channel, _today(), QUIZ) for _ in range(times))
        )

    asyncio.run(scenario())


def test_daily_quiz_title_has_its_number():
    _save("2000-01-01")
    _save("2000-01-01-123")  # /quizpost の問題
    _save("stock-1")
    _save(_today())
    channel = FakeChannel()

    first = {"FIRST_QUIZ_DATE": datetime(2000, 1, 1).date()}
    with patch.dict(QuizCog.post_daily_quiz.__globals__, first):
        _post_daily(_cog(), channel)

    assert channel.send.await_args.kwargs["embed"].title == "🧠 今日のクイズ No.2"


def test_daily_quiz_is_posted_without_a_number_if_counting_fails():
    _save(_today())
    channel = FakeChannel()
    with patch.dict(
        QuizCog.post_daily_quiz.__globals__,
        _quiz_number=MagicMock(side_effect=sqlite3.OperationalError("locked")),
    ):
        _post_daily(_cog(), channel)

    assert channel.send.await_args.kwargs["embed"].title == "🧠 今日のクイズ"


def test_failed_send_is_retried(sleep):
    _save(_today())
    error = RuntimeError("discord down")
    channel = FakeChannel(send_error=[error, error, MagicMock(id=555)])

    _post_daily(_cog(), channel)

    assert channel.send.await_count == 3
    assert [call.args[0] for call in sleep.await_args_list] == [5, 10]
    assert _message_id(_today()) == "555"


def test_giving_up_for_now_does_not_raise(sleep):
    _save(_today())
    channel = FakeChannel(send_error=RuntimeError("discord down"))

    _post_daily(_cog(), channel)

    assert channel.send.await_count == 4
    assert _message_id(_today()) is None


def test_send_that_actually_succeeded_is_not_repeated(sleep):
    # 応答はエラーでも、Discord側では投稿できていた場合
    _save(_today())
    channel = FakeChannel(history=[_sent_message(_today())], send_error=RuntimeError("timeout"))

    _post_daily(_cog(), channel)

    channel.send.assert_awaited_once()
    assert _message_id(_today()) == "777"


def test_simultaneous_posts_result_in_one_quiz():
    _save(_today())
    channel = FakeChannel()

    _post_daily(_cog(), channel, times=3)

    channel.send.assert_awaited_once()


def test_recording_failure_does_not_cause_a_second_post(production):
    _save(_today())
    cog, channel = _cog(), FakeChannel()
    with patch("cogs.quiz._mark_posted", side_effect=sqlite3.OperationalError("locked")):
        _post_daily(cog, channel)
    assert _message_id(_today()) is None

    # 履歴から見つけられなくても投稿済みと判断し、記録を直す
    assert asyncio.run(cog.get_daily_quiz(channel, _today())) is None
    assert _message_id(_today()) == "555"
    channel.send.assert_awaited_once()


def _catch_up(now, cog=None, channel=None):
    cog = cog or _cog()
    channel = channel or FakeChannel()
    cog.bot.get_channel.return_value = channel
    with patch("cogs.quiz.now_jst", return_value=now):
        asyncio.run(QuizCog.catch_up.coro(cog))
    return channel


@pytest.mark.parametrize(
    ("day", "hour", "minute", "expected"),
    [
        (1, 12, 0, 0),  # 開始日より前には出さない
        (2, 0, 0, 0),
        (2, 7, 19, 0),
        (2, 7, 20, 1),
        (2, 23, 59, 1),  # 夜まで止まっていても、その日のうちに出す
    ],
)
def test_missed_quiz_is_posted_later_the_same_day(production, day, hour, minute, expected):
    channel = _catch_up(datetime(2026, 12, day, hour, minute, tzinfo=JST))

    assert channel.send.await_count == expected


def test_catch_up_does_nothing_after_the_quiz_was_posted(production):
    cog, channel = _cog(), FakeChannel()

    for minute in (20, 30, 40):
        _catch_up(datetime(2026, 12, 2, 7, minute, tzinfo=JST), cog, channel)
    # 再起動して、メモリ上の記録がなくなった場合
    _catch_up(datetime(2026, 12, 2, 7, 50, tzinfo=JST), _cog(), channel)

    channel.send.assert_awaited_once()


def test_catch_up_retries_after_an_outage(production, sleep):
    cog = _cog()
    down = FakeChannel(send_error=RuntimeError("discord down"))
    _catch_up(datetime(2026, 12, 2, 7, 20, tzinfo=JST), cog, down)
    with quiz_db.connect() as conn:
        first = quiz_db.get_quiz(conn, "2026-12-02").quiz

    channel = _catch_up(datetime(2026, 12, 2, 7, 30, tzinfo=JST), cog)

    channel.send.assert_awaited_once()
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, "2026-12-02") == quiz_db.StoredQuiz(first, "555", False)


def test_catch_up_waits_for_the_morning_post_but_not_forever(production):
    cog = _cog()
    cog.morning_in_progress = True

    waiting = _catch_up(datetime(2026, 12, 2, 7, 50, tzinfo=JST), cog)
    forced = _catch_up(datetime(2026, 12, 2, 8, 0, tzinfo=JST), cog)

    waiting.send.assert_not_awaited()
    forced.send.assert_awaited_once()


def test_catch_up_error_does_not_stop_the_loop(production):
    cog = _cog()
    cog.bot.get_channel.return_value = None
    cog.bot.fetch_channel = AsyncMock(side_effect=RuntimeError("discord down"))

    with patch("cogs.quiz.now_jst", return_value=datetime(2026, 12, 2, 9, 0, tzinfo=JST)):
        asyncio.run(QuizCog.catch_up.coro(cog))

    cog.bot.fetch_channel.assert_awaited_once()


def _fill_stock(count, results, hour=12):
    """作り置きが count 問ある状態で、補充を1回実行する。results は作成が成功するかどうか。"""
    for i in range(count):
        _save(f"stock-0{i}")
    create = AsyncMock(side_effect=[QUIZ if ok else None for ok in results])
    # 同じ時刻でもIDが重ならないよう、呼ばれるたびに時刻を進める
    times = (datetime(2026, 12, 2, hour, 0, i, tzinfo=JST) for i in range(60))
    with (
        patch("cogs.quiz.create_quiz", new=create),
        patch("cogs.quiz.now_jst", side_effect=lambda: next(times)),
    ):
        asyncio.run(QuizCog.fill_stock.coro(_cog()))
    with quiz_db.connect() as conn:
        stock = quiz_db.count_waiting(conn, quiz_db.STOCK_PREFIX)
    models = [c.kwargs["models"] for c in create.await_args_list]
    # 上位モデルだけで作るときは、利用回数も節約する
    assert [c.kwargs["save_quota"] for c in create.await_args_list] == [
        m == PREFERRED_MODELS for m in models
    ]
    return stock, models


def test_empty_stock_is_filled_quickly_with_all_models():
    stock, models = _fill_stock(0, [True, True, True])

    assert stock == STOCK_LOW
    assert models == [STOCK_MODELS] * STOCK_LOW


def test_enough_stock_is_filled_slowly_with_better_models():
    assert _fill_stock(STOCK_LOW, [True]) == (STOCK_LOW + 1, [PREFERRED_MODELS])


def test_enough_stock_is_filled_only_every_two_hours():
    hours = [h for h in range(24) if _fill_hour_uses_gemini(h, STOCK_LOW)]

    assert hours == [0, 2, 4, 8, 10, 12, 14, 16, 18, 20, 22]
    # 枠のリセット(夏時間なら16時)から翌朝までの最大回数。朝の雑学(最大3回)の分が残る
    runs = [h for h in hours if h >= 16 or h < 7]
    assert len(runs) * SAVING_MAX_ATTEMPTS + trivia.MAX_ATTEMPTS <= 20


def test_low_stock_is_filled_every_hour():
    hours = [h for h in range(24) if _fill_hour_uses_gemini(h, STOCK_LOW - 1)]

    assert hours == [h for h in range(24) if h not in (6, 7)]


def _fill_hour_uses_gemini(hour, count):
    with patch("cogs.quiz._count_waiting", side_effect=lambda p: count * (p == "stock-")):
        return bool(_fill_stock(0, [False], hour=hour)[1])


def test_filling_stops_after_a_failure_until_the_next_hour():
    assert _fill_stock(0, [True, False]) == (1, [STOCK_MODELS] * 2)


def test_gemini_is_not_used_while_user_quizzes_are_waiting():
    _add_user_quiz(1, _user_quiz("投稿"))
    assert _fill_stock(0, []) == (0, [])

    # 最後の投稿を出題したら、作り置きを再開する
    _claim(DAY)
    assert _fill_stock(0, [True, False]) == (1, [STOCK_MODELS] * 2)


def test_full_stock_costs_nothing():
    assert _fill_stock(STOCK_TARGET, []) == (STOCK_TARGET, [])


@pytest.mark.parametrize("hour", [6, 7])
def test_stock_is_not_filled_around_the_morning_post(hour):
    assert _fill_stock(0, [], hour=hour) == (0, [])


def test_stock_error_does_not_stop_the_loop():
    with patch("cogs.quiz._count_waiting", side_effect=sqlite3.OperationalError("locked")) as m:
        _fill_stock(0, [])

    m.assert_called_once()


@pytest.mark.parametrize(
    ("environment", "expected"),
    [("production", True), ("takohachi-pr-294", False), (None, False)],
)
def test_is_production(monkeypatch, environment, expected):
    if environment is None:
        monkeypatch.delenv("RAILWAY_ENVIRONMENT_NAME", raising=False)
    else:
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)

    assert is_production() is expected


def test_quizpost_can_be_used_repeatedly_without_mixing_answers():
    _save(_today())  # その日の通常のクイズが投稿済みでも使える
    channel = FakeChannel()

    async def scenario():
        command = QuizTest(_cog())
        for interaction_id in (1529875810931052584, 1529875810931052585):
            interaction = MagicMock(id=interaction_id, channel=channel)
            interaction.response.defer = AsyncMock()
            interaction.followup.send = AsyncMock()
            await QuizTest.quizpost.callback(command, interaction)
            interaction.followup.send.assert_awaited_once_with(
                "クイズを投稿しました。", ephemeral=True
            )

    with patch("cogs.quiz.create_quiz", new=AsyncMock(return_value=QUIZ)) as create:
        asyncio.run(scenario())

    assert create.await_count == channel.send.await_count == 2
    ids = [f"{_today()}-{i}" for i in (1529875810931052584, 1529875810931052585)]
    # 同じ人が両方に答えられ、それぞれ別の回答として記録される
    assert "正解です" in _press(1, quiz_date=ids[0]).kwargs["embed"].title
    assert "不正解" in _press(0, quiz_date=ids[1]).kwargs["embed"].title
    assert _press(0, quiz_date=ids[0]).args == ("本日のクイズにはもう回答済みです",)
    with quiz_db.connect() as conn:
        assert quiz_db.get_stats(conn, 42) == (1, 2)


def test_quizpost_uses_user_quizzes_first():
    quiz = _user_quiz("投稿")
    _add_user_quiz(1, quiz)
    channel = FakeChannel()
    interaction = MagicMock(id=1529875810931052584, channel=channel)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    with patch("cogs.quiz.create_quiz", new=AsyncMock()) as create:
        asyncio.run(QuizTest.quizpost.callback(QuizTest(_cog()), interaction))

    create.assert_not_awaited()
    assert "投稿" in channel.send.await_args.kwargs["embed"].description
    quiz_date = f"{_today()}-1529875810931052584"
    assert "正解です" in _press(quiz.correct, quiz_date=quiz_date).kwargs["embed"].title


def _failed_quizpost(error, history=()):
    """投稿された問題を /quizpost で出そうとして失敗させ、出題待ちに残った数を返す。"""
    _add_user_quiz(1, _user_quiz("投稿"))
    channel = FakeChannel(history=history, send_error=error)
    interaction = MagicMock(id=1529875810931052584, channel=channel)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    with pytest.raises(type(error)):
        asyncio.run(QuizTest.quizpost.callback(QuizTest(_cog()), interaction))
    with quiz_db.connect() as conn:
        return quiz_db.count_waiting(conn, quiz_db.USER_PREFIX)


def test_user_quiz_is_kept_when_quizpost_cannot_send_it():
    forbidden = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "no permission")

    assert _failed_quizpost(forbidden) == 1
    assert _claim(DAY) == ("投稿", True)


def test_user_quiz_is_kept_when_it_is_not_in_the_history():
    assert _failed_quizpost(RuntimeError("discord down")) == 1


def test_user_quiz_is_not_put_back_when_it_was_actually_posted():
    sent = _sent_message(f"{_today()}-1529875810931052584")

    assert _failed_quizpost(RuntimeError("timeout"), history=[sent]) == 0


def test_user_quiz_is_not_put_back_when_unsure():
    with patch.object(QuizCog, "_find_posted", side_effect=RuntimeError("no history")):
        assert _failed_quizpost(RuntimeError("timeout")) == 0


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ("production", {"quizadd", "quizstats", "quizranking", "quizvoid"}),
        ("takohachi-pr-294", {"quizadd", "quizstats", "quizranking", "quizvoid", "quizpost"}),
    ],
)
def test_cog_registers_commands_and_loop(monkeypatch, environment, expected):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)

    async def scenario():
        bot = discord.ext.commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await bot.load_extension("cogs.quiz")
        commands = bot.tree.get_commands(guild=discord.Object(id=1))
        assert {c.name for c in commands} == expected
        cog = bot.get_cog("Quiz")
        for loop in (cog.fill_stock, cog.catch_up, cog.reveal):
            assert loop.is_running() is (environment == "production")
        await bot.unload_extension("cogs.quiz")
        await bot.close()

    asyncio.run(scenario())


# --- 答え合わせ ---


def test_accuracy_of_the_day():
    _save()
    with quiz_db.connect() as conn:
        assert quiz_db.get_accuracy(conn, DAY) is None
    for user_id, choice in [(1, 1), (2, 1), (3, 0)]:
        _press(choice, user_id=user_id)

    with quiz_db.connect() as conn:
        assert quiz_db.get_accuracy(conn, DAY) == pytest.approx(2 / 3)


def _text(embeds):
    return "\n".join(embed.description for embed in embeds)


def test_reveal_shows_answer_explanation_and_only_the_rate():
    question, answer = build_reveal_embeds(QUIZ, 2 / 3)

    assert question.title == REVEAL_TITLE
    assert "### 一番高い山は？" in question.description
    assert "**2.** 富士山" in question.description
    assert answer.description.startswith("**正解:** 2. 富士山")
    assert "解説文" in answer.description
    assert answer.description.endswith("### 📊 正答率\n**67%**")


def test_reveal_without_answers():
    assert "回答した人はいませんでした" in _text(build_reveal_embeds(QUIZ, None))


def test_reveal_of_user_quiz_has_no_difficulty():
    quiz = make_user_quiz("問題", "正解", ["a", "b", "c"], "解説")

    assert "難易度" not in _text(build_reveal_embeds(quiz, 1))


REVEAL_AT = datetime(2026, 12, 2, 20, 0, tzinfo=JST)
REVEAL_DAY = REVEAL_AT.date().isoformat()


def _reveal_message(author_id=1):
    message = MagicMock(embeds=[discord.Embed(title=REVEAL_TITLE)])
    message.author.id = author_id
    return message


def _run_reveal(times=(REVEAL_AT,), posted_at=REVEAL_AT.replace(hour=7), history=(), **options):
    """答え合わせの処理を times の時刻に実行し、チャンネルを返す。"""
    if posted_at is not None:
        with quiz_db.connect() as conn:
            quiz_db.mark_posted(conn, REVEAL_DAY, discord.utils.time_snowflake(posted_at))
    channel = FakeChannel(history=history, **options)
    cog = _cog()
    cog.bot.get_channel.return_value = channel
    # cogs.quiz は、ほかのテストで読み込み直されることがあるので、関数が使う名前を差し替える。
    with patch.dict(QuizCog.reveal.coro.__globals__, now_jst=MagicMock(side_effect=times)):
        for _ in times:
            asyncio.run(QuizCog.reveal.coro(cog))
    return channel


def _revealed(channel):
    """答え合わせの投稿。ランキングの投稿は含まない。"""
    calls = channel.send.await_args_list
    return [call.kwargs["embeds"] for call in calls if "embeds" in call.kwargs]


def test_reveal_starts_at_eight_pm_after_the_quiz_is_deleted():
    assert REVEAL_TIMES[0] == datetime(2026, 1, 1, 20, tzinfo=JST).timetz()
    assert REVEAL_TIMES[0].replace(tzinfo=None) > (datetime(2026, 1, 1, 7) + QUIZ_LIFETIME).time()


def test_answer_is_revealed_once_with_the_rate():
    _save(REVEAL_DAY)
    _press(1, quiz_date=REVEAL_DAY)

    channel = _run_reveal([REVEAL_AT, REVEAL_AT + timedelta(minutes=10)])

    [embeds] = _revealed(channel)
    assert "**正解:** 2. 富士山" in _text(embeds)
    assert "**100%**" in _text(embeds)


def test_answer_waits_until_a_late_quiz_is_deleted():
    _save(REVEAL_DAY)
    posted_at = REVEAL_AT.replace(hour=9, minute=30)

    channel = _run_reveal([REVEAL_AT, REVEAL_AT.replace(hour=21)], posted_at=posted_at)
    assert len(_revealed(channel)) == 0

    channel = _run_reveal([REVEAL_AT.replace(hour=22)], posted_at=posted_at)
    assert len(_revealed(channel)) == 1


def test_voided_quiz_is_not_revealed():
    _save(REVEAL_DAY)
    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, REVEAL_DAY)

    assert _run_reveal().send.await_count == 0


def test_unposted_quiz_is_not_revealed():
    _save(REVEAL_DAY)

    assert _run_reveal(posted_at=None).send.await_count == 0


def test_no_quiz_no_reveal():
    assert _run_reveal(posted_at=None).send.await_count == 0


def test_answer_is_not_revealed_again_after_a_restart():
    _save(REVEAL_DAY)

    channel = _run_reveal(history=[_reveal_message(author_id=2), _reveal_message()])

    assert len(_revealed(channel)) == 0


def test_answer_by_another_bot_does_not_count():
    _save(REVEAL_DAY)

    assert len(_revealed(_run_reveal(history=[_reveal_message(author_id=2)]))) == 1


def test_failed_reveal_is_retried_later():
    _save(REVEAL_DAY)
    error = RuntimeError("discord down")
    channel = _run_reveal(
        [REVEAL_AT, REVEAL_AT + timedelta(minutes=10), REVEAL_AT + timedelta(hours=1)],
        send_error=[error, MagicMock(id=555)],
    )

    # 1回目は失敗、2回目は成功。成功したあとは出し直さない
    assert len(_revealed(channel)) == 2


def _number(day):
    with quiz_db.connect() as conn:
        return quiz_db.quiz_number(conn, day, "2026-12-02")


def test_quiz_numbers_count_only_daily_quizzes_from_the_first_day():
    for day in ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]:
        _save(day)
    # 投稿前に差し替えた問題、/quizpost の問題、出題待ちの問題は数えない
    for other in ["2026-12-03-void-9", "2026-12-03-555", "stock-1", "user-1"]:
        _save(other)

    assert [_number(d) for d in ["2026-12-02", "2026-12-03", "2026-12-04"]] == [1, 2, 3]


def test_numbered_titles():
    assert build_quiz_embed(QUIZ, 12).title == "🧠 今日のクイズ No.12"
    assert build_reveal_embeds(QUIZ, 1, 12)[0].title == f"{REVEAL_TITLE} No.12"


def test_reveal_has_the_same_number_as_the_quiz():
    _save("2026-12-02")
    _save("2026-12-03")
    day = datetime(2026, 12, 3, 20, tzinfo=JST)
    with quiz_db.connect() as conn:
        quiz_db.mark_posted(conn, "2026-12-03", discord.utils.time_snowflake(day.replace(hour=7)))
    channel = FakeChannel()
    cog = _cog()
    cog.bot.get_channel.return_value = channel
    with patch.dict(QuizCog.reveal.coro.__globals__, now_jst=MagicMock(return_value=day)):
        asyncio.run(QuizCog.reveal.coro(cog))

    [embeds] = _revealed(channel)
    assert embeds[0].title == f"{REVEAL_TITLE} No.2"


def test_numbered_answer_is_not_revealed_again_after_a_restart():
    _save(REVEAL_DAY)
    message = MagicMock(embeds=[discord.Embed(title=f"{REVEAL_TITLE} No.1")])
    message.author.id = 1

    assert _run_reveal(history=[message]).send.await_count == 0


# --- ランキング ---


def _answer(day, user_id, correct):
    with quiz_db.connect() as conn:
        quiz_db.record_answer(conn, day, user_id, QUIZ.correct if correct else 0)


def _ranking(last="2026-12-31"):
    with quiz_db.connect() as conn:
        return quiz_db.get_ranking(conn, "2026-12-01", last)


def test_ranking_puts_correct_answers_first_then_the_number_of_answers():
    days = [f"2026-12-0{i}" for i in range(1, 5)]
    for day in days:
        _save(day)
        with quiz_db.connect() as conn:
            quiz_db.mark_posted(conn, day, 1)
    # ユーザー: 正解の数, 不正解の数
    results = {1: (3, 0), 2: (3, 1), 3: (1, 0), 4: (0, 4), 5: (0, 2), 6: (0, 1)}
    for user_id, (right, wrong) in results.items():
        for i, day in enumerate(days[: right + wrong]):
            _answer(day, user_id, i < right)

    total, ranking = _ranking()

    assert total == 4
    # 正答率が高くても、回答が少なければ下になる。正解がなくても、答えた人が上になる。
    assert [(e.user_id, e.correct, e.answered) for e in ranking] == [
        (2, 3, 4), (1, 3, 3), (3, 1, 1), (4, 0, 4), (5, 0, 2), (6, 0, 1),
    ]  # fmt: skip
    assert [e.rank for e in ranking] == [1, 2, 3, 4, 5, 6]


def test_ranking_shows_the_top_ten():
    _save("2026-12-01")
    for user_id in range(1, 13):
        _answer("2026-12-01", user_id, True)

    assert len(_ranking()[1]) == 10


def test_same_results_share_a_rank():
    _save("2026-12-01")
    for user_id in (1, 2, 3):
        _answer("2026-12-01", user_id, user_id != 3)

    assert [e.rank for e in _ranking()[1]] == [1, 1, 3]


def test_ranking_counts_only_daily_quizzes_in_the_period():
    for day in ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-01-555", "stock-1"]:
        _save(day)
        _answer(day, 1, True)
    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, "2026-12-02")

    total, [entry] = _ranking(last="2026-12-02")

    # 集計対象外・期間外・/quizpost・作り置きの問題は数えない
    assert (total, entry.correct, entry.answered) == (1, 1, 1)


def test_ranking_embed_mentions_users():
    ranking = [
        quiz_db.RankEntry(1, 111, 3, 4),
        quiz_db.RankEntry(1, 222, 3, 4),
        quiz_db.RankEntry(3, 333, 0, 2),
        quiz_db.RankEntry(4, 444, 0, 1),
    ]

    embed = build_ranking_embed(5, ranking, datetime(2026, 12, 9).date())

    assert embed.title == RANKING_TITLE
    lines = embed.description.splitlines()
    assert lines[0] == "🥇 <@111>"
    assert lines[1] == "　正解 **3**問・回答 4/5問・正答率 75%"
    assert lines[2] == "🥇 <@222>"  # 同じ成績なら同じ順位
    assert lines[4] == "🥉 <@333>"
    assert lines[6] == "**4位** <@444>"
    assert embed.footer.text.startswith("12/9までの5問の成績")


def test_empty_ranking():
    embed = build_ranking_embed(0, [], datetime(2026, 12, 9).date())

    assert embed.description == "まだ回答がありません。"


def test_morning_quiz_has_no_ranking():
    _save(_today())
    channel = FakeChannel()

    _post_daily(_cog(), channel)

    assert "embeds" not in channel.send.await_args.kwargs


def test_answer_post_comes_with_the_ranking_until_today():
    _save(REVEAL_DAY)
    _press(1, user_id=9, quiz_date=REVEAL_DAY)

    answer, ranking = _run_reveal().send.await_args_list

    assert "embeds" in answer.kwargs
    [container] = ranking.kwargs["view"].children
    [text] = container.children
    assert text.content.startswith(f"## {RANKING_TITLE}\n")
    assert "<@9>" in text.content


def test_last_day_of_the_month_has_no_ranking():
    day = datetime(2026, 12, 31, 20, 0, tzinfo=JST)
    _save(day.date().isoformat())
    with quiz_db.connect() as conn:
        posted_at = discord.utils.time_snowflake(day.replace(hour=7))
        quiz_db.mark_posted(conn, day.date().isoformat(), posted_at)

    # 月間まとめ(cogs.quiz_monthly)が、代わりにその月のランキングを出す
    [call] = _run_reveal([day], posted_at=None).send.await_args_list

    assert "embeds" in call.kwargs


def test_failed_ranking_does_not_repeat_the_answer():
    _save(REVEAL_DAY)

    channel = _run_reveal(
        [REVEAL_AT, REVEAL_AT + timedelta(minutes=10)],
        send_error=[MagicMock(id=555), RuntimeError("down")],
    )

    assert channel.send.await_count == 2
    assert len(_revealed(channel)) == 1


def _run_quizranking(**globals_):
    interaction = MagicMock()
    interaction.response.is_done.return_value = False
    interaction.response.send_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    with patch.dict(QuizCog.quizranking.callback.__globals__, globals_):
        asyncio.run(QuizCog.quizranking.callback(_cog(), interaction))
    return interaction.response.send_message.await_args


def test_quizranking_shows_the_ranking_to_everyone():
    _save(_today())
    _answer(_today(), 10, True)

    sent = _run_quizranking()

    assert "<@10>" in str(sent.kwargs["view"].to_components())
    assert not sent.kwargs.get("ephemeral")


def test_quizranking_error_is_shown_only_to_the_user():
    sent = _run_quizranking(_load_ranking=MagicMock(side_effect=RuntimeError("db")))

    assert sent.kwargs["ephemeral"]
