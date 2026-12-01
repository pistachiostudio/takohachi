import asyncio
import logging
import re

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


def custom_id_prefix(quiz_date: str) -> str:
    return f"quiz:{quiz_date}:"


def build_quiz_embed(quiz: Quiz) -> discord.Embed:
    # 見出しは1行ごとなので、改行した問題文ではすべての行に付ける。
    question = "\n".join(
        f"### {line}" for line in escape_markdown(quiz.question).splitlines() if line.strip()
    )
    choices = "\n".join(
        f"**{i}.** {escape_markdown(choice)}" for i, choice in enumerate(quiz.choices, 1)
    )
    header = f"**ジャンル:** {quiz.genre}\n"
    footer = "回答は1人1回だけ。結果は自分にだけ表示されます。"
    # ユーザーが投稿した問題には、難易度がない。
    if quiz.difficulty != USER_QUIZ_DIFFICULTY:
        iq = IQ_LEVELS[quiz.difficulty]
        header += f"**難易度:** {quiz.difficulty}/10(IQ{iq}レベル)\n"
        footer += f"\n※IQはお遊びの目安です。(Powered by {quiz.model})"
    footer += "\n💡 /quizadd でオリジナルの問題を追加できるよ！"
    embed = discord.Embed(
        color=discord.Color.blue(),
        title="🧠 今日のクイズ",
        description=f"{header}\n{question}\n{choices}",
    )
    embed.set_footer(text=footer)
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
