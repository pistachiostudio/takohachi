import asyncio
import logging
import re
from datetime import date

import discord

from libs import quiz_db
from libs.quiz import IQ_LEVELS, USER_QUIZ_DIFFICULTY, Quiz

logger = logging.getLogger(__name__)


# Discordで書式になる記号。URLはリンクが壊れないようにそのまま残す。
# discord.utils.escape_markdown は、行頭の空白のあとに「-」があると「\」が表示されて
# しまうため使わない。
_MARKDOWN = re.compile(
    r"(?P<url>https?://\S+)|(?P<symbol>[\\*_~|`\[])|^(?P<indent>[ \t]*)(?P<mark>[#>+-])",
    re.MULTILINE,
)


def escape_markdown(text: str) -> str:
    """「__init__」などの記号が消えないように、書いたとおりに表示される形にする。"""

    def replace(match: re.Match[str]) -> str:
        if match["url"]:
            return match["url"]
        if match["symbol"]:
            return "\\" + match["symbol"]
        return match["indent"] + "\\" + match["mark"]

    return _MARKDOWN.sub(replace, text)


QUIZ_TITLE = "🧠 今日のクイズ"
# 答え合わせの投稿の見出し。再起動後に、投稿済みかを履歴で確認するのにも使う。
REVEAL_TITLE = "📝 今日のクイズの答え合わせ"
# ユーザーが /quizadd で投稿した問題に付ける目印。誰が投稿したかは出さない。
USER_QUIZ_MARK = "📮 **メンバーから投稿された問題です**"


def _numbered(title: str, number: int | None) -> str:
    """見出しにクイズの番号(1日目から数えた通し番号)を付ける。番号が分からなければ付けない。"""
    return title if number is None else f"{title} No.{number}"


def custom_id_prefix(quiz_date: str) -> str:
    return f"quiz:{quiz_date}:"


def _quiz_text(quiz: Quiz) -> str:
    """ジャンル・難易度・問題文・選択肢。クイズと答え合わせの投稿で使う。"""
    # 見出しは1行ごとなので、改行した問題文ではすべての行に付ける。
    question = "\n".join(
        f"### {line}" for line in escape_markdown(quiz.question).splitlines() if line.strip()
    )
    choices = "\n".join(
        f"**{i}.** {escape_markdown(choice)}" for i, choice in enumerate(quiz.choices, 1)
    )
    # ユーザーが投稿した問題には、ジャンルと難易度がない。投稿者は出さない(匿名にする)。
    if quiz.difficulty == USER_QUIZ_DIFFICULTY:
        header = f"{USER_QUIZ_MARK}\n"
    else:
        header = f"**ジャンル:** {quiz.genre}\n"
        iq = IQ_LEVELS[quiz.difficulty]
        header += f"**難易度:** {quiz.difficulty}/10(IQ{iq}レベル)\n"
    return f"{header}\n{question}\n{choices}"


def build_quiz_embed(quiz: Quiz, number: int | None = None) -> discord.Embed:
    footer = "回答は1人1回だけ。結果は自分にだけ表示されます。"
    if quiz.difficulty != USER_QUIZ_DIFFICULTY:
        footer += f"\n※IQはお遊びの目安です。(Powered by {quiz.model})"
    footer += "\n💡 /quizadd でオリジナルの問題を追加できるよ！"
    embed = discord.Embed(
        color=discord.Color.blue(),
        title=_numbered(QUIZ_TITLE, number),
        description=_quiz_text(quiz),
    )
    embed.set_footer(text=footer)
    return embed


def build_reveal_embeds(
    quiz: Quiz, accuracy: float | None, number: int | None = None
) -> list[discord.Embed]:
    """その日のクイズの答え合わせ。accuracy は正答率(0〜1)で、誰も答えていなければNone。

    問題と答えを1つにまとめると、長い問題では文字数の上限(4096文字)を超えるので、分けて送る。
    """
    question = discord.Embed(
        color=discord.Color.blue(),
        title=_numbered(REVEAL_TITLE, number),
        description=_quiz_text(quiz),
    )
    rate = "回答した人はいませんでした。" if accuracy is None else f"**{accuracy:.0%}**"
    answer = discord.Embed(
        color=discord.Color.green(),
        description=(
            f"**正解:** {quiz.correct + 1}. {escape_markdown(quiz.choices[quiz.correct])}\n"
            f"### 📖 解説\n{escape_markdown(quiz.explanation)}\n"
            f"### 📊 正答率\n{rate}"
        ),
    )
    answer.set_footer(text="💡 /quizstats で自分の正答率を確認できるよ！")
    return [question, answer]


RANKING_TITLE = "🏆 オールタイムカルチャー人間ランキング"
RANK_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def build_ranking_embed(
    total: int, ranking: list[quiz_db.RankEntry], last_date: date
) -> discord.Embed:
    """クイズのランキング。ユーザーをメンションで表示するので、views.mention_post で投稿する。

    total は last_date までに出題した問題の数。
    """
    lines = [
        f"{RANK_MEDALS.get(entry.rank, f'**{entry.rank}位**')} <@{entry.user_id}>\n"
        f"　正解 **{entry.correct}**問・回答 {entry.answered}/{total}問・"
        f"正答率 {entry.correct / entry.answered:.0%}"
        for entry in ranking
    ]
    embed = discord.Embed(
        color=discord.Color.gold(),
        title=RANKING_TITLE,
        description="\n".join(lines) or "まだ回答がありません。",
    )
    embed.set_footer(
        text=f"{last_date.month}/{last_date.day}までの{total}問の成績。"
        "正解数が多い順(同じなら回答数が多い順)"
    )
    return embed


def build_result_embed(stored: quiz_db.StoredQuiz, choice: int) -> discord.Embed:
    quiz = stored.quiz
    is_correct = choice == quiz.correct
    lines = [
        f"**あなたの回答:** {choice + 1}. {escape_markdown(quiz.choices[choice])}",
        f"**正解:** {quiz.correct + 1}. {escape_markdown(quiz.choices[quiz.correct])}",
        f"### 📖 解説\n{escape_markdown(quiz.explanation)}",
    ]
    if stored.voided:
        lines.append("\n※この問題は集計対象外のため、成績には含まれません。")
    return discord.Embed(
        color=discord.Color.green() if is_correct else discord.Color.red(),
        title="⭕ 正解です！" if is_correct else "❌ 不正解です…",
        description="\n".join(lines),
    )


def _record_answer(quiz_date: str, user_id: int, choice: int) -> quiz_db.AnswerResult | None:
    with quiz_db.connect() as conn:
        return quiz_db.record_answer(conn, quiz_date, user_id, choice)


class QuizButton(
    discord.ui.DynamicItem[discord.ui.Button],
    # 日付の後ろの番号は、テスト用の /quizpost で出した問題にだけ付く。
    template=re.compile(r"quiz:(?P<date>\d{4}-\d{2}-\d{2}(?:-\d+)?):(?P<choice>[0-3])"),
):
    """クイズの回答ボタン。

    問題の日付と選択肢を custom_id に入れておくことで、Botの再起動後も使える。
    """

    def __init__(self, quiz_date: str, choice: int):
        super().__init__(
            discord.ui.Button(
                label=str(choice + 1),
                style=discord.ButtonStyle.primary,
                custom_id=f"{custom_id_prefix(quiz_date)}{choice}",
            )
        )
        self.quiz_date = quiz_date
        self.choice = choice

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /
    ):
        return cls(match["date"], int(match["choice"]))

    async def callback(self, interaction: discord.Interaction):
        # 3秒以内に応答しないと失敗になるため、DBに書き込む前に受付だけ返しておく。
        # thinking=True にしないと、元の投稿への応答になり、本人だけの返信にならない。
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await asyncio.to_thread(
                _record_answer, self.quiz_date, interaction.user.id, self.choice
            )
        except Exception:
            # 保存できたか分からないので、正解は見せない。
            logger.exception("Failed to record quiz answer")
            await interaction.followup.send(
                ":warning: 回答を記録できませんでした。少し待ってからもう一度押してください。",
                ephemeral=True,
            )
            return

        if result is None:
            await interaction.followup.send(
                ":warning: この問題のデータが見つかりませんでした。", ephemeral=True
            )
            return
        if not result.is_new:
            # 正誤や解説も出すと、今押したボタンの結果に見えてしまうため、この一文だけにする。
            await interaction.followup.send("本日のクイズにはもう回答済みです", ephemeral=True)
            return
        await interaction.followup.send(
            embed=build_result_embed(result.stored, self.choice), ephemeral=True
        )


def build_quiz_view(quiz_date: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for choice in range(4):
        view.add_item(QuizButton(quiz_date, choice))
    return view
