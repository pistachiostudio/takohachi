import asyncio
import logging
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
    send_plain_mention_post,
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


def test_mentions_are_logged_after_the_edit(caplog):
    # 1: 情報が返り、サーバーにいる / 2: 情報が返らず、サーバーにいるがチャンネルを見られない /
    # 3: 情報が返らず、サーバーにいない
    members = {1: MagicMock(can_view=True), 2: MagicMock(can_view=False)}
    edited = MagicMock(mentions=[MagicMock(id=1)], jump_url="https://discord.test/1")
    edited.guild.get_member.side_effect = members.get
    edited.channel.permissions_for.side_effect = lambda member: MagicMock(
        view_channel=member.can_view
    )
    message = MagicMock(edit=AsyncMock(return_value=edited))
    channel = MagicMock(send=AsyncMock(return_value=message))
    embed = discord.Embed(description="<@1> <@2> <@3> <@1>")

    with caplog.at_level(logging.INFO, logger="views.mention_post"):
        asyncio.run(send_mention_post(channel, [embed]))

    assert [record.getMessage() for record in caplog.records] == [
        "Mention check: user=1 resolved=True member=True can_view=True https://discord.test/1",
        "Mention check: user=2 resolved=False member=True can_view=False https://discord.test/1",
        "Mention check: user=3 resolved=False member=False can_view=False https://discord.test/1",
    ]


def test_plain_post_puts_the_mention_in_the_content():
    message = MagicMock(edit=AsyncMock())
    channel = MagicMock(send=AsyncMock(return_value=message))

    assert asyncio.run(send_plain_mention_post(channel, "<@1>", EMBED)) is message

    assert channel.send.await_args.args == ("<@1>",)
    sent = channel.send.await_args.kwargs
    assert sent["embed"] is EMBED
    assert "view" not in sent
    assert sent["allowed_mentions"].to_dict()["parse"] == ["users"]
    assert sent["silent"] is True
    assert message.edit.await_count == 0


def test_failure_of_the_log_does_not_affect_the_post():
    edited = MagicMock(mentions=None)
    message = MagicMock(edit=AsyncMock(return_value=edited))
    channel = MagicMock(send=AsyncMock(return_value=message))

    assert asyncio.run(send_mention_post(channel, [EMBED])) is message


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
