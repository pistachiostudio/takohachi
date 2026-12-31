"""ユーザーのメンションを、どの端末でも名前で表示するための投稿。

埋め込みの中のメンションには相手の情報が付かないため、見る人の端末がその相手を知らないと、
名前ではなく「<@ID>」と表示される(Discordは直す予定がない。discord-api-docs#2126)。
Components V2 の投稿を、あとから編集してメンションを許可すると、相手の情報が付いて名前で
表示される。編集で許可したメンションは、相手に通知されない(最初から許可すると通知される)。
中身が同じままの編集では情報が付かないので、最初だけ末尾に見えない文字を付けておく。
"""

import logging
import re

import discord

logger = logging.getLogger(__name__)

# 1つの投稿に入れられる文字数(Components V2 の、文字の部品の合計)
MAX_TEXT = 4000

# 最初の投稿の末尾に付け、編集で外す文字(ゼロ幅スペース)
_INVISIBLE = "\u200b"

_NO_MENTIONS = discord.AllowedMentions.none()
_USER_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


def embed_text(embed: discord.Embed) -> str:
    """埋め込みの見出し・本文・フッター・日時を、1つの文章にまとめる。"""
    notes = [embed.footer.text or ""]
    if embed.timestamp:
        notes.append(discord.utils.format_dt(embed.timestamp, "f"))
    note = " • ".join(filter(None, notes))
    parts = [
        f"## {embed.title}" if embed.title else "",
        embed.description or "",
        f"-# {note}" if note else "",
    ]
    return "\n".join(part for part in parts if part)


def build_mention_view(embeds: list[discord.Embed], *, suffix: str = "") -> discord.ui.LayoutView:
    """埋め込みと同じ見た目の Components V2 の投稿を作る。"""
    view = discord.ui.LayoutView(timeout=None)
    for embed in embeds:
        text = discord.ui.TextDisplay(embed_text(embed) + suffix)
        view.add_item(discord.ui.Container(text, accent_color=embed.color))
    return view


def has_title(message: discord.Message, title: str) -> bool:
    """build_mention_view で作った投稿に、この見出しがあるか。"""
    return any(
        (getattr(item, "content", None) or "").split("\n")[0] == f"## {title}"
        for container in message.components
        for item in getattr(container, "children", [])
    )


def has_color(message: discord.Message, color: discord.Color) -> bool:
    """build_mention_view で作った投稿に、この色の枠があるか。"""
    return any(getattr(item, "accent_color", None) == color for item in message.components)


def _log_mentions(message: discord.Message, text: str) -> None:
    """メンションが「@不明なユーザー」と表示される原因を調べるためのログ。

    Discordが相手の情報を返したか(resolved)、相手がサーバーにいるか(member)、
    そのチャンネルを見られるか(can_view)を、相手ごとに残す。
    """
    resolved = {user.id for user in message.mentions}
    for user_id in dict.fromkeys(map(int, re.findall(r"<@!?(\d+)>", text))):
        member = message.guild.get_member(user_id) if message.guild else None
        can_view = member is not None and message.channel.permissions_for(member).view_channel
        logger.info(
            "Mention check: user=%s resolved=%s member=%s can_view=%s %s",
            user_id,
            user_id in resolved,
            member is not None,
            can_view,
            message.jump_url,
        )


def _try_log_mentions(message: discord.Message, text: str) -> None:
    try:
        _log_mentions(message, text)
    except Exception:
        # 調査用のログなので、失敗しても投稿には影響させない。
        logger.exception("Failed to check the mentions in message %s", message.id)


async def send_plain_mention_post(
    channel: discord.abc.Messageable, content: str, embed: discord.Embed
) -> discord.Message:
    """メンションを普通の本文に、残りを埋め込みに入れて、サイレントで投稿する。

    Components V2 の投稿では、相手の情報が付いていても、スマホのアプリで「@不明なユーザー」と
    表示されることがあった。普通の本文なら名前で表示されるかを確かめるために使う。
    プッシュ通知は出ないが、相手には通知のバッジが付く。
    """
    message = await channel.send(
        content, embed=embed, allowed_mentions=_USER_MENTIONS, silent=True
    )
    _try_log_mentions(message, content)
    return message


async def send_mention_post(
    channel: discord.abc.Messageable, embeds: list[discord.Embed]
) -> discord.Message:
    """通知なし(サイレント)で投稿し、メンションを名前で表示させる。"""
    view = build_mention_view(embeds, suffix=_INVISIBLE)
    message = await channel.send(view=view, allowed_mentions=_NO_MENTIONS, silent=True)
    try:
        edited = await message.edit(
            view=build_mention_view(embeds), allowed_mentions=_USER_MENTIONS
        )
    except Exception:
        # 投稿はできているので、失敗にはしない(一部の端末で名前がIDのままになるだけ)。
        logger.exception("Failed to resolve the mentions in message %s", message.id)
        return message
    _try_log_mentions(edited, "\n".join(map(embed_text, embeds)))
    return message


async def respond_mention_post(
    interaction: discord.Interaction, embeds: list[discord.Embed]
) -> None:
    """send_mention_post と同じことを、コマンドへの返信で行う(defer したあとでも使える)。"""
    view = build_mention_view(embeds, suffix=_INVISIBLE)
    if interaction.response.is_done():
        send = interaction.followup.send
    else:
        send = interaction.response.send_message
    await send(view=view, allowed_mentions=_NO_MENTIONS, silent=True)
    try:
        await interaction.edit_original_response(
            view=build_mention_view(embeds), allowed_mentions=_USER_MENTIONS
        )
    except Exception:
        logger.exception("Failed to resolve the mentions in the response")
