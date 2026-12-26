import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

from cogs.mention_check import MentionCheck


def _message(text, mentions):
    return {
        "id": "9",
        "embeds": [],
        "components": [{"type": 17, "components": [{"type": 10, "content": text}]}],
        "mentions": [{"id": user_id} for user_id in mentions],
        "edited_timestamp": None,
    }


def test_mentions_of_the_rank_posts_are_logged_once(caplog):
    bot = MagicMock()
    bot.http.logs_from = AsyncMock(
        return_value=[
            _message("<@1> <@2>\n- Name: `a#1`\n- Daily matches: 1W/0L", ["1"]),
            _message("<@3> ほかの投稿", []),
        ]
    )
    cog = MentionCheck(bot)

    async def ready_twice():
        await cog.on_ready()
        await cog.on_ready()

    with caplog.at_level(logging.INFO, logger="cogs.mention_check"):
        asyncio.run(ready_twice())

    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 3
    assert "user=1 resolved=True" in lines[1]
    assert "user=2 resolved=False" in lines[2]
