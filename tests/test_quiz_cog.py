import asyncio
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.quiz import Quiz as QuizCog
from cogs.quiz import is_auto_post_enabled
from libs import quiz_db
from libs.quiz import (
    MAX_CHOICE_CHARS,
    MAX_EXPLANATION_CHARS,
    MAX_QUESTION_CHARS,
    Quiz,
)
from libs.utils import now_jst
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

        assert (first.choice, first.is_new) == (0, True)
        assert (second.choice, second.is_new) == (0, False)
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
    result = quiz_db.AnswerResult(quiz_db.StoredQuiz(quiz, None, True), 0, False)

    assert len(build_quiz_embed(quiz).description) <= 4096
    assert len(build_result_embed(result).description) <= 4096


def test_result_embed_mentions_voided_quiz():
    result = quiz_db.AnswerResult(quiz_db.StoredQuiz(QUIZ, "1", True), 1, True)

    assert "集計対象外" in build_result_embed(result).description


def _press(choice, user_id=42):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = MagicMock(id=user_id)
    interaction.response = MagicMock(defer=AsyncMock())
    interaction.followup = MagicMock(send=AsyncMock())

    async def scenario():
        # 再起動後と同じく、custom_idだけからボタンを復元して押す
        custom_id = build_quiz_view(DAY).children[choice].custom_id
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


def test_second_press_shows_the_first_answer():
    _save()
    _press(0)

    embed = _press(1).kwargs["embed"]

    assert "不正解" in embed.title
    assert "回答済み" in embed.description
    assert "**あなたの回答:** 1. 北岳" in embed.description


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


def _post(*channels, create=None):
    """channels へ同時に投稿しようとする。"""
    create = create or AsyncMock(return_value=QUIZ)

    async def scenario():
        cog = _cog()
        return await asyncio.gather(
            *(cog.post_quiz(channel) for channel in channels), return_exceptions=True
        )

    with patch("cogs.quiz.create_quiz", new=create):
        return asyncio.run(scenario()), create


def test_simultaneous_posts_result_in_one_quiz():
    channel = FakeChannel()

    results, create = _post(channel, channel)

    assert results == ["今日のクイズを投稿しました。", "今日のクイズは投稿済みです。"]
    create.assert_awaited_once()
    channel.send.assert_awaited_once()
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()).message_id == "555"


def test_nothing_is_posted_when_quiz_cannot_be_created():
    channel = FakeChannel()

    _post(channel, create=AsyncMock(return_value=None))

    channel.send.assert_not_awaited()
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()) is None


def test_failed_send_reuses_the_saved_quiz():
    results, _ = _post(FakeChannel(send_error=RuntimeError("discord down")))
    assert isinstance(results[0], RuntimeError)

    channel = FakeChannel()
    results, create = _post(channel)

    assert results == ["今日のクイズを投稿しました。"]
    create.assert_not_awaited()
    channel.send.assert_awaited_once()


def test_already_sent_quiz_is_not_sent_again():
    # 投稿には成功したが、記録する前に落ちた場合
    _save(_today())
    button = MagicMock(custom_id=f"quiz:{_today()}:0")
    sent = MagicMock(id=777, components=[MagicMock(children=[button])])
    sent.author.id = 1
    channel = FakeChannel(history=[sent])

    _post(channel)

    channel.send.assert_not_awaited()
    with quiz_db.connect() as conn:
        assert quiz_db.get_quiz(conn, _today()).message_id == "777"


@pytest.mark.parametrize(
    ("environment", "expected"),
    [("production", True), ("takohachi-pr-294", False), (None, False)],
)
def test_auto_post_runs_only_in_production(monkeypatch, environment, expected):
    if environment is None:
        monkeypatch.delenv("RAILWAY_ENVIRONMENT_NAME", raising=False)
    else:
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)

    assert is_auto_post_enabled() is expected


def test_morning_post_triggers_quiz_with_todays_trivia(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")
    create = AsyncMock(return_value=QUIZ)

    async def scenario():
        cog = _cog()
        cog.bot.get_channel.return_value = FakeChannel()
        await cog.on_morning_post_finished("今日の雑学")

    with patch("cogs.quiz.create_quiz", new=create):
        asyncio.run(scenario())

    create.assert_awaited_once_with([], "今日の雑学")


def test_quiz_failure_does_not_escape_the_listener(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", "production")

    async def scenario():
        cog = _cog()
        cog.bot.get_channel.return_value = None
        await cog.on_morning_post_finished(None)

    with patch("cogs.quiz.create_quiz", new=AsyncMock(return_value=QUIZ)):
        asyncio.run(scenario())


def test_cog_registers_commands_buttons_and_listener(monkeypatch):
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_NAME", raising=False)

    async def scenario():
        bot = discord.ext.commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await bot.load_extension("cogs.quiz")
        commands = bot.tree.get_commands(guild=discord.Object(id=1))
        assert {c.name for c in commands} == {"quizstats", "quizpost", "quizvoid"}
        assert "on_morning_post_finished" in bot.extra_events
        assert not bot.get_cog("Quiz").retry_post.is_running()
        await bot.unload_extension("cogs.quiz")
        await bot.close()

    asyncio.run(scenario())
