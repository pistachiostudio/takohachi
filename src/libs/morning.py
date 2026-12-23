"""毎朝の投稿(cogs.wt_task と cogs.vl_rank_task)の時刻と、投稿済みかどうかの確認。"""

import logging
from collections.abc import Callable
from datetime import datetime, time

import discord
from discord.ext import commands

from libs.utils import JST

logger = logging.getLogger(__name__)

# 毎朝の投稿を始める時刻。普段は最初の時刻に投稿する。残りは、その時刻にBotが止まっていた場合の
# 備えで、投稿済みなら何もしない。クイズだけが朝の投稿より先に出ないように、cogs.quiz の
# CATCH_UP_TIME より前にする。
# tasks.loop に秒数ではなく時刻を指定するのは、起動した時刻によって投稿の時刻が変わったり、
# 投稿した直後の再起動で二重に投稿したりしないようにするため。
MORNING_TIMES = [time(7, minute, tzinfo=JST) for minute in (0, 5, 10, 15)]


async def is_posted_today(
    bot: commands.Bot,
    channel_id: int,
    today: datetime,
    is_target: Callable[[discord.Embed], bool],
    *,
    since: time = time(0),
) -> bool:
    """再起動の前に、is_target に当てはまる埋め込みを今日投稿していないかを、履歴で確認する。

    今日の since(日本時間)以降の投稿だけを調べる。
    """
    return await is_message_posted_today(
        bot,
        channel_id,
        today,
        lambda message: any(map(is_target, message.embeds)),
        since=since,
    )


async def is_message_posted_today(
    bot: commands.Bot,
    channel_id: int,
    today: datetime,
    is_target: Callable[[discord.Message], bool],
    *,
    since: time = time(0),
) -> bool:
    """is_posted_today と同じ確認を、埋め込みではなくメッセージで判定する。"""
    try:
        channel = bot.get_channel(channel_id)
        after = datetime.combine(today.date(), since, tzinfo=JST)
        async for message in channel.history(limit=200, after=after, oldest_first=False):
            if message.author.id == bot.user.id and is_target(message):
                return True
    except Exception:
        # 確認できないだけで投稿が出なくならないように、未投稿とみなす。
        logger.exception("Failed to look for today's post in channel %s", channel_id)
    return False
