import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.quiz import CATCH_UP_TIME
from cogs.wt_task import WTTasks
from libs.morning import MORNING_TIMES
from libs.quiz import Quiz, make_user_quiz
from libs.trivia import Trivia
from libs.utils import JST

QUIZ = Quiz("地理", 8, "一番高い山は？", ["北岳", "富士山", "槍ヶ岳", "穂高岳"], 1, "解説文", "m")


BOT_ID = 1
NOW = datetime(2026, 12, 2, 7, 0, tzinfo=JST)


def _message(title="おざす。12月2日 朝の7時です。", author_id=BOT_ID):
    return MagicMock(author=MagicMock(id=author_id), embeds=[MagicMock(title=title)])


def _run(
    quiz=QUIZ,
    has_quiz_cog=True,
    morning_error=None,
    weather_error=None,
    history=(),
    history_error=None,
    times=(NOW,),
):
    """times の時刻に朝の処理を実行し、起きたことを順番どおりに記録して返す。"""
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

    async def get_history(**kwargs):
        assert kwargs["after"] == NOW.replace(hour=0)
        quiz_cog.in_progress_during_check = quiz_cog.morning_in_progress
        if history_error:
            raise history_error
        for message in history:
            yield message

    channel = MagicMock(send=record("morning", error=morning_error), history=get_history)
    quiz_cog = MagicMock(
        get_daily_quiz=record("load quiz", quiz),
        post_daily_quiz=record("quiz"),
    )
    quiz_cog.morning_in_progress = False
    cog = WTTasks.__new__(WTTasks)
    cog.bot = MagicMock()
    cog.bot.user.id = BOT_ID
    cog.bot.get_channel.return_value = channel
    cog.bot.get_cog.return_value = quiz_cog if has_quiz_cog else None
    get_trivia = record("trivia", Trivia("雑学", "m"))

    with (
        patch("cogs.wt_task.now_jst", side_effect=times),
        patch("cogs.wt_task.get_what_today", return_value="記念日"),
        patch("cogs.wt_task.get_weather", return_value="晴れ", side_effect=weather_error),
        patch("cogs.wt_task.get_trivia", new=get_trivia),
        patch("cogs.wt_task.market_text", new=record("market", "相場")),
    ):
        for _ in times:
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

    assert quiz_cog.in_progress_during_check is True
    assert quiz_cog.in_progress_during_post is True
    assert quiz_cog.morning_in_progress is False


def test_morning_post_starts_at_seven_and_before_the_quiz_catch_up():
    assert WTTasks.printer.time == MORNING_TIMES
    assert MORNING_TIMES[0] == NOW.timetz()
    assert max(MORNING_TIMES).replace(tzinfo=None) < CATCH_UP_TIME


@pytest.mark.parametrize("options", [{}, {"morning_error": RuntimeError("discord down")}])
def test_morning_post_is_tried_only_once_a_day(options):
    times = [NOW + timedelta(minutes=m) for m in (0, 5, 10, 15)]

    events, *_ = _run(times=times, **options)

    assert events.count("morning") == 1
    assert events.count("quiz") == 1


def test_morning_post_is_sent_late_if_the_bot_was_down_at_seven():
    events, *_ = _run(times=[NOW + timedelta(minutes=5)])

    assert events[-2:] == ["morning", "quiz"]


def test_morning_post_is_not_repeated_after_a_restart():
    # 履歴に今日の朝の投稿があれば、何もしない(クイズが未投稿なら catch_up が投稿する)
    events, _, quiz_cog, _ = _run(history=[_message(title=None), _message()])

    assert events == []
    assert quiz_cog.morning_in_progress is False


@pytest.mark.parametrize(
    "options",
    [
        {"history": [_message(author_id=2)]},  # テスト環境のBotの投稿
        {"history": [_message(title="🧠 今日のクイズ")]},
        {"history_error": RuntimeError("discord down")},
    ],
)
def test_morning_post_is_sent_when_it_is_not_found(options):
    events, *_ = _run(**options)

    assert events[-2:] == ["morning", "quiz"]
