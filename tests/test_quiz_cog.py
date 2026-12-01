import asyncio
import sqlite3
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.quiz import Quiz as QuizCog
from cogs.quiz import QuizTest, is_production
from libs import quiz_db
from libs.gemini import PREFERRED_MODELS
from libs.quiz import (
    MAX_CHOICE_CHARS,
    MAX_EXPLANATION_CHARS,
    MAX_QUESTION_CHARS,
    Quiz,
)
from libs.utils import JST, now_jst
from views.quiz import QuizButton, build_quiz_embed, build_quiz_view, build_result_embed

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


def _get_daily_quiz(channel):
    return asyncio.run(_cog().get_daily_quiz(channel, _today()))


def test_prepare_creates_only_one_quiz_and_does_not_post_it():
    results, create = _prepare(times=2)

    assert results == [QUIZ, QUIZ]
    create.assert_awaited_once_with([], models=None, timeout=60)
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()).message_id is None


def test_prepare_can_be_retried_after_failure():
    results, _ = _prepare(create=AsyncMock(return_value=None))
    assert results == [None]

    results, _ = _prepare()
    assert results == [QUIZ]


def test_prepared_quiz_is_returned_until_it_is_posted(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    channel = FakeChannel()
    assert _get_daily_quiz(channel) is None

    _save(_today())
    assert _get_daily_quiz(channel) == QUIZ

    asyncio.run(_cog().send_quiz(channel, _today(), QUIZ))
    assert _get_daily_quiz(channel) is None
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()).message_id == "555"


def test_daily_quiz_is_not_used_outside_production(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "takohachi-pr-294")
    _save(_today())

    assert _get_daily_quiz(FakeChannel()) is None


def test_already_sent_quiz_is_not_sent_again(monkeypatch):
    # 投稿には成功したが、記録する前に落ちた場合
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    _save(_today())
    button = MagicMock(custom_id=f"quiz:{_today()}:0")
    sent = MagicMock(id=777, components=[MagicMock(children=[button])])
    sent.author.id = 1

    assert _get_daily_quiz(FakeChannel(history=[sent])) is None
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()).message_id == "777"


def test_daily_quiz_error_does_not_stop_the_morning_post(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    with patch("cogs.quiz._load", side_effect=sqlite3.OperationalError("locked")):
        assert _get_daily_quiz(FakeChannel()) is None


@pytest.mark.parametrize(
    ("hour", "quiz_date", "models"),
    [
        # 朝の投稿が終わったら、翌日分を上位のモデルだけで作る
        (8, "2026-12-03", PREFERRED_MODELS),
        (23, "2026-12-03", PREFERRED_MODELS),
        # 当日になっても用意できていなければ、すべてのモデルを使う
        (0, "2026-12-02", None),
        (5, "2026-12-02", None),
    ],
)
def test_next_quiz_is_prepared_in_advance(hour, quiz_date, models):
    cog = _cog()
    cog.prepare_quiz = AsyncMock(return_value=QUIZ)

    with patch("cogs.quiz.now_jst", return_value=datetime(2026, 12, 2, hour, 59, tzinfo=JST)):
        asyncio.run(QuizCog.prepare_daily_quiz.coro(cog))

    cog.prepare_quiz.assert_awaited_once_with(quiz_date, models=models, timeout=180)


@pytest.mark.parametrize("hour", [6, 7])
def test_quiz_is_not_prepared_around_the_morning_post(hour):
    cog = _cog()
    cog.prepare_quiz = AsyncMock(return_value=QUIZ)

    with patch("cogs.quiz.now_jst", return_value=datetime(2026, 12, 2, hour, 0, tzinfo=JST)):
        asyncio.run(QuizCog.prepare_daily_quiz.coro(cog))

    cog.prepare_quiz.assert_not_awaited()


def test_voided_quiz_is_not_posted(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    _save(_today())
    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, _today())

    assert _get_daily_quiz(FakeChannel()) is None


def test_prepare_error_does_not_stop_the_loop():
    cog = _cog()
    cog.prepare_quiz = AsyncMock(side_effect=RuntimeError("db down"))

    with patch("cogs.quiz.now_jst", return_value=datetime(2026, 12, 2, 5, 0, tzinfo=JST)):
        asyncio.run(QuizCog.prepare_daily_quiz.coro(cog))

    cog.prepare_quiz.assert_awaited_once()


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


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ("production", {"quizstats", "quizvoid"}),
        ("takohachi-pr-294", {"quizstats", "quizvoid", "quizpost"}),
    ],
)
def test_cog_registers_commands_and_loop(monkeypatch, environment, expected):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)

    async def scenario():
        bot = discord.ext.commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await bot.load_extension("cogs.quiz")
        commands = bot.tree.get_commands(guild=discord.Object(id=1))
        assert {c.name for c in commands} == expected
        is_running = bot.get_cog("Quiz").prepare_daily_quiz.is_running()
        assert is_running is (environment == "production")
        await bot.unload_extension("cogs.quiz")
        await bot.close()

    asyncio.run(scenario())
