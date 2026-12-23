"""クイズの月間まとめの埋め込み。"""

import re

import discord

from libs.quiz_monthly import QuizResult, Summary
from views.mention_post import MAX_TEXT, embed_text
from views.quiz import RANK_MEDALS, escape_markdown

MAX_HARD_QUIZZES = 3
MAX_QUESTION_CHARS = 100
MAX_CHOICE_CHARS = 60
# 参加者が増えても1つの投稿(MAX_TEXT)に収まるように、並べる人数を制限する。
MAX_AWARD_MENTIONS = 10
MAX_REST_MENTIONS = 20
# 寸評の欄のうち、寸評そのもの以外(見出し・「ほかの参加者」・フッター)に残しておく文字数
COMMENTS_RESERVE = 600


def monthly_title(month: int) -> str:
    """まとめの見出し。再起動後に、投稿済みかを履歴で確認するのにも使う。"""
    return f"📝 {month}月の試験まとめ"


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return escape_markdown(text if len(text) <= limit else text[: limit - 1] + "…")


def _mentions(user_ids: list[int], limit: int) -> str:
    shown = " ".join(f"<@{user_id}>" for user_id in user_ids[:limit])
    rest = len(user_ids) - limit
    return f"{shown} ほか{rest}人" if rest > 0 else shown


def _model_name(model: str) -> str:
    """モデルのIDの末尾の「5-6」を「5.6」にする(GeminiのIDはもともと「.」なので変わらない)。"""
    return re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", model)


def _heading(result: QuizResult) -> str:
    return f"**{result.day.month}/{result.day.day} {escape_markdown(result.genre)}**"


def _choice(result: QuizResult, index: int) -> str:
    return _short(result.choices[index], MAX_CHOICE_CHARS)


def _overview(summary: Summary) -> discord.Embed:
    lines = [
        (
            f"出題 **{summary.total}**問 ・ 参加 **{len(summary.players)}**人 ・ "
            f"回答 **{summary.answers}**回"
        ),
        f"みんなの正解率 **{summary.accuracy:.0%}**",
        "### 💀 今月の難問",
    ]
    for result in summary.results[:MAX_HARD_QUIZZES]:
        lines += [
            f"{_heading(result)} — {result.answered}人中{result.correct_count}人正解",
            f"> {_short(result.question, MAX_QUESTION_CHARS)}",
            f"> 答え: {_choice(result, result.correct)}",
        ]
    # 2人以上が同じ間違いを選んだ問題のうち、その割合が一番高いもの
    traps = [result for result in summary.results if result.trap and result.trap[1] >= 2]
    if traps:
        result = max(traps, key=lambda r: (r.trap[1] / r.answered, r.trap[1]))
        choice, count = result.trap
        lines += [
            "### 🪤 みんなが引っかかった選択肢",
            f"{_heading(result)} — {result.answered}人中{count}人が選択",
            f"> {_short(result.question, MAX_QUESTION_CHARS)}",
            f"> ❌ {_choice(result, choice)}",
            f"> ⭕ {_choice(result, result.correct)}",
        ]
    return discord.Embed(
        color=discord.Color.blurple(),
        title=monthly_title(summary.month.month),
        description="\n".join(lines),
    )


def _ranking(summary: Summary) -> discord.Embed:
    lines = [
        f"{RANK_MEDALS.get(entry.rank, f'**{entry.rank}位**')} <@{entry.user_id}> "
        f"{entry.correct}問正解 / {entry.answered}問回答"
        for entry in summary.ranking
    ]
    if summary.awards:
        lines.append("### 🎖️ 今月の副賞")
    for award in summary.awards:
        lines += [
            f"**{award.title}** {_mentions(award.user_ids, MAX_AWARD_MENTIONS)}",
            f"　{award.detail}",
        ]
    return discord.Embed(
        color=discord.Color.gold(),
        title=f"🏆 {summary.month.month}月のカルチャー人間ランキング",
        description="\n".join(lines),
    )


def _comments(
    summary: Summary, comments: dict[int, str], model: str, limit: int
) -> discord.Embed | None:
    """寸評の欄。寸評は合計 limit 文字まで載せる。1人も載せられなければNone。"""
    lines, rest, length = [], [], 0
    for player in summary.players:
        comment = comments.get(player.user_id)
        # 引用にすると、折り返した行も頭がそろう(1行だけが引用になるので、改行は空白にする)。
        text = escape_markdown(" ".join((comment or "").split()))
        line = f"<@{player.user_id}>\n> {text}"
        if not comment or length + len(line) > limit:
            rest.append(player.user_id)
            continue
        length += len(line) + 2
        lines.append(line)
    if not lines:
        return None
    if rest:
        lines.append(f"ほかの参加者: {_mentions(rest, MAX_REST_MENTIONS)}")
    embed = discord.Embed(
        color=discord.Color.green(), title="💬 寸評", description="\n\n".join(lines)
    )
    embed.set_footer(text=f"寸評は {_model_name(model)} が作成しています。")
    return embed


def build_monthly_embeds(
    summary: Summary, comments: dict[int, str], model: str | None
) -> list[discord.Embed]:
    """月間まとめの埋め込み。寸評がなければ、寸評の埋め込みは付けない。

    ユーザーをメンションで表示するので、views.mention_post で投稿する。
    """
    embeds = [_overview(summary), _ranking(summary)]
    limit = MAX_TEXT - COMMENTS_RESERVE - sum(len(embed_text(embed)) for embed in embeds)
    if embed := _comments(summary, comments, model or "AI", limit):
        embeds.append(embed)
    return embeds
