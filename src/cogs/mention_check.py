"""「@不明なユーザー」の原因を調べるための、一時的な確認。原因が分かったら削除する。

起動したときに1回だけ、投稿済みのランク通知を読み取り、Discordが返すデータに
メンションした相手の情報(mentions)が入っているかをログに残す。投稿や編集はしない。
"""

import json
import logging
import re

from discord.ext import commands

logger = logging.getLogger(__name__)

CHANNEL_ID = 924924594706583562  # 茂林塾


class MentionCheck(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._done = False

    @commands.Cog.listener()
    async def on_ready(self):
        if self._done:
            return
        self._done = True
        try:
            await self._check()
        except Exception:
            logger.exception("Mention read: failed")

    async def _check(self):
        channel = self.bot.get_channel(CHANNEL_ID)
        messages = await self.bot.http.logs_from(CHANNEL_ID, limit=100)
        logger.info("Mention read: %d messages", len(messages))
        for data in messages:
            text = json.dumps([data.get("components"), data["embeds"]], ensure_ascii=False)
            if "Daily matches" not in text:
                continue
            resolved = {int(user["id"]) for user in data["mentions"]}
            name = re.search(r"Name: `(.*?)`", text)
            for user_id in dict.fromkeys(map(int, re.findall(r"<@!?(\d+)>", text))):
                member = channel.guild.get_member(user_id) if channel else None
                logger.info(
                    "Mention read: message=%s name=%s user=%s resolved=%s member=%s "
                    "can_view=%s flags=%s edited=%s",
                    data["id"],
                    name and name[1],
                    user_id,
                    user_id in resolved,
                    member is not None,
                    member is not None and channel.permissions_for(member).view_channel,
                    data.get("flags"),
                    data["edited_timestamp"],
                )


async def setup(bot: commands.Bot):
    await bot.add_cog(MentionCheck(bot))
