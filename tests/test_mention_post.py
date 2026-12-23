import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from views.mention_post import (
    build_mention_view,
    embed_text,
    has_color,
    has_title,
    respond_mention_post,
    send_mention_post,
)

EMBED = discord.Embed(title="見出し", description="<@1>\n本文", color=discord.Color.gold())
EMBED.set_footer(text="注記")


def _check(sent, edited):
    """投稿では誰にも通知せず、あとの編集でだけメンションを許可する。"""
    assert sent.kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert sent.kwargs["silent"] is True
    assert edited.kwargs["allowed_mentions"].to_dict()["parse"] == ["users"]
    # 中身が変わらない編集では、Discordが相手の情報を付けない
    before, after = (call.kwargs["view"].to_components() for call in (sent, edited))
    assert before != after
    # 違うのは見えない文字だけなので、編集に失敗しても見た目は変わらない
    [first], [last] = before[0]["components"], after[0]["components"]
    assert first["content"] == last["content"] + "\u200b"
    assert before[0]["accent_color"] == after[0]["accent_color"]


def test_view_looks_like_the_embed():
    view = build_mention_view([EMBED])

    [container] = view.children
    [text] = container.children
    assert text.content == "## 見出し\n<@1>\n本文\n-# 注記"
    assert container.accent_color == discord.Color.gold()


def test_title_is_found_in_the_components():
    message = MagicMock(components=build_mention_view([EMBED]).children)

    assert has_title(message, "見出し")
    assert not has_title(message, "見出")
    assert not has_title(MagicMock(components=[]), "見出し")


@pytest.mark.parametrize("error", [None, RuntimeError("down")])
def test_mentions_are_allowed_only_by_the_edit(error):
    message = MagicMock(edit=AsyncMock(side_effect=error))
    channel = MagicMock(send=AsyncMock(return_value=message))

    # 編集に失敗しても、投稿はできているので成功として扱う
    assert asyncio.run(send_mention_post(channel, [EMBED])) is message
    _check(channel.send.await_args, message.edit.await_args)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("error", [None, RuntimeError("down")])
def test_response_mentions_are_allowed_only_by_the_edit(error, deferred):
    interaction = MagicMock(edit_original_response=AsyncMock(side_effect=error))
    interaction.response.is_done.return_value = deferred
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    used, unused = interaction.response.send_message, interaction.followup.send
    if deferred:
        used, unused = unused, used

    asyncio.run(respond_mention_post(interaction, [EMBED]))

    _check(used.await_args, interaction.edit_original_response.await_args)
    assert unused.await_count == 0


def test_timestamp_is_shown_in_the_note():
    embed = discord.Embed(description="本文", timestamp=datetime(2026, 12, 24, tzinfo=UTC))

    assert embed_text(embed) == "本文\n-# <t:1798070400:f>"


def test_post_is_found_by_the_color():
    message = MagicMock(components=build_mention_view([EMBED]).children)

    assert has_color(message, discord.Color.gold())
    assert not has_color(message, discord.Color.red())
