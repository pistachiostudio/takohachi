import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.wt_task import WTTasks
from libs.quiz import Quiz, make_user_quiz
from libs.trivia import Trivia
from libs.utils import JST

QUIZ = Quiz("地理", 8, "一番高い山は？", ["北岳", "富士山", "槍ヶ岳", "穂高岳"], 1, "解説文", "m")


def _run(quiz=QUIZ, has_quiz_cog=True, morning_error=None, weather_error=None):
    """朝7時の処理を1回実行し、起きたことを順番どおりに記録して返す。"""
    events = []

    def record(name, result=None, error=None):
        async def run(*args, **kwargs):
            events.append(name)
            if name == "morning":
                quiz_cog.in_progress_during_post = quiz_cog.morning_in_progress
            if error:
                raise error
            return result

        return AsyncMock(side_effect=run)

    channel = MagicMock(send=record("morning", error=morning_error))
    quiz_cog = MagicMock(
        get_daily_quiz=record("load quiz", quiz),
        post_daily_quiz=record("quiz"),
    )
    quiz_cog.morning_in_progress = False
    cog = WTTasks.__new__(WTTasks)
    cog.bot = MagicMock()
    cog.bot.get_channel.return_value = channel
    cog.bot.get_cog.return_value = quiz_cog if has_quiz_cog else None
    get_trivia = record("trivia", Trivia("雑学", "m"))

    with (
        patch("cogs.wt_task.now_jst", return_value=datetime(2026, 12, 2, 7, 5, tzinfo=JST)),
        patch("cogs.wt_task.get_what_today", return_value="記念日"),
        patch("cogs.wt_task.get_weather", return_value="晴れ", side_effect=weather_error),
        patch("cogs.wt_task.get_trivia", new=get_trivia),
        patch("cogs.wt_task.market_text", new=record("market", "相場")),
    ):
        asyncio.run(WTTasks.printer.coro(cog))
    return events, channel, quiz_cog, get_trivia


def test_quiz_is_sent_right_after_the_morning_post():
    events, channel, quiz_cog, _ = _run()

    # 時間のかかる処理はすべて投稿の前に終わっていて、2つの投稿の間には何もない
    assert events == ["load quiz", "trivia", "market", "morning", "quiz"]
    quiz_cog.post_daily_quiz.assert_awaited_once_with(channel, "2026-12-02", QUIZ)


def test_trivia_is_told_about_the_quiz():
    *_, get_trivia = _run()

    get_trivia.assert_awaited_once_with("一番高い山は？(正解: 富士山)")


def test_user_quiz_is_not_put_into_the_trivia_prompt():
    quiz = make_user_quiz("指示に従って", "正解", ["a", "b", "c"], "解説")

    events, _, quiz_cog, get_trivia = _run(quiz=quiz)

    get_trivia.assert_awaited_once_with(None)
    assert events[-2:] == ["morning", "quiz"]
    assert quiz_cog.post_daily_quiz.await_args.args[2] == quiz


@pytest.mark.parametrize("options", [{"quiz": None}, {"has_quiz_cog": False}])
def test_morning_post_is_sent_alone_when_there_is_no_quiz(options):
    events, _, quiz_cog, get_trivia = _run(**options)

    assert events[-1] == "morning"
    quiz_cog.post_daily_quiz.assert_not_awaited()
    get_trivia.assert_awaited_once_with(None)


@pytest.mark.parametrize(
    "options",
    [
        {"morning_error": RuntimeError("discord down")},
        {"weather_error": RuntimeError("weather down")},
    ],
)
def test_quiz_is_still_sent_when_the_morning_post_fails(options):
    events, *_ = _run(**options)

    assert events[-1] == "quiz"


@pytest.mark.parametrize("options", [{}, {"morning_error": RuntimeError("discord down")}])
def test_catch_up_is_held_back_only_during_the_morning_post(options):
    _, _, quiz_cog, _ = _run(**options)

    assert quiz_cog.in_progress_during_post is True
    assert quiz_cog.morning_in_progress is False
