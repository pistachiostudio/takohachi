import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.vl_rank_task import CHANNEL_ID, EMBED_COLOR, RankTasks
from libs.morning import MORNING_TIMES
from libs.utils import JST
from views.mention_post import build_mention_view

BOT_ID = 1
NOW = datetime(2026, 12, 2, 7, 0, tzinfo=JST)


def _message(color=EMBED_COLOR, author_id=BOT_ID):
    return MagicMock(author=MagicMock(id=author_id), embeds=[discord.Embed(color=color)])


def _run(times=(NOW,), history=(), history_error=None, post_error=None):
    """times の時刻に処理を実行し、ランクを投稿しようとした回数を返す。"""

    async def get_history(**kwargs):
        assert kwargs["after"] == NOW.replace(hour=0)
        if history_error:
            raise history_error
        for message in history:
            yield message

    cog = RankTasks.__new__(RankTasks)
    cog.bot = MagicMock()
    cog.bot.user.id = BOT_ID
    cog.bot.get_channel.return_value.history = get_history
    post = AsyncMock(side_effect=post_error)
    with (
        patch("cogs.vl_rank_task.now_jst", side_effect=times),
        patch.object(RankTasks, "_post_daily_ranking", new=post),
    ):
        for _ in times:
            asyncio.run(RankTasks.printer.coro(cog))
    cog.bot.get_channel.assert_called_with(CHANNEL_ID)
    return post.await_count


def test_ranking_starts_at_the_morning_times():
    assert RankTasks.printer.time == MORNING_TIMES


@pytest.mark.parametrize("post_error", [None, RuntimeError("discord down")])
def test_ranking_is_tried_only_once_a_day(post_error):
    times = [NOW + timedelta(minutes=m) for m in (0, 5, 10, 15)]

    assert _run(times, post_error=post_error) == 1


def test_ranking_is_posted_again_the_next_day():
    with patch("cogs.vl_rank_task.is_message_posted_today", new=AsyncMock(return_value=False)):
        assert _run([NOW, NOW + timedelta(days=1)]) == 2


def test_ranking_is_sent_late_if_the_bot_was_down_at_seven():
    assert _run([NOW + timedelta(minutes=15)]) == 1


def test_ranking_is_not_repeated_after_a_restart():
    assert _run(history=[_message(color=None), _message()]) == 0


@pytest.mark.parametrize(("color", "posted"), [(EMBED_COLOR, 0), (discord.Color.blue(), 1)])
def test_components_post_is_found_after_a_restart(color, posted):
    view = build_mention_view([discord.Embed(description="<@1>", color=color)])
    message = MagicMock(author=MagicMock(id=BOT_ID), embeds=[], components=view.children)

    assert _run(history=[message]) == posted


@pytest.mark.parametrize(
    "options",
    [
        {"history": [_message(author_id=2)]},  # テスト環境のBotの投稿
        {"history": [_message(color=discord.Color.blue())]},
        {"history_error": RuntimeError("discord down")},
    ],
)
def test_ranking_is_posted_when_it_is_not_found(options):
    assert _run(**options) == 1
