"""`/quizadd` で、クイズの問題を2つのフォームに入力してもらう画面。

答えがほかの人に見えないように、フォーム(モーダル)と、本人にだけ見えるメッセージを使う。
Discordのフォームは5項目までなので、1つ目で問題文、2つ目で4つの選択肢と解説を入力してもらう。
フォームを送信した直後に次のフォームは開けないため、間にボタンを1つはさむ。
"""

import logging
import time
from collections.abc import Awaitable, Callable
from typing import NamedTuple

import discord

from libs.quiz import (
    MAX_CHOICE_CHARS,
    MAX_EXPLANATION_CHARS,
    MAX_QUESTION_CHARS,
    Quiz,
    has_duplicates,
    make_user_quiz,
)
from views.quiz import escape_markdown

logger = logging.getLogger(__name__)

# 開いたフォームを送信できる秒数。送信されなかったフォームを、いつまでも残さないために決めている。
FORM_TIMEOUT_SECONDS = 60 * 60
# ボタンを表示してから、使えなくするまでの秒数。Discordでは、表示から15分を過ぎると
# 案内に書き換えられなくなるため、それより短くする。
BUTTON_TIMEOUT_SECONDS = 14 * 60

# Discordの埋め込みの説明文の上限
MAX_EMBED_CHARS = 4096

SHUFFLE_NOTE = (
    "🔀 4つの選択肢は、ランダムにシャッフルして出題されます。順番は気にしなくて大丈夫です。"
)

# 投稿を保存して、出題待ちの投稿の数(分からなければNone)を返す処理。
# 失敗したら、同じ投稿でもう一度呼ばれる(その前に内容を直していることもある)。
SaveQuiz = Callable[[Quiz], Awaitable[int | None]]


class Field(NamedTuple):
    key: str
    label: str
    max_chars: int
    style: discord.TextStyle = discord.TextStyle.short
    description: str | None = None


class Form(NamedTuple):
    title: str
    fields: list[Field]


WRONG_KEYS = ["wrong1", "wrong2", "wrong3"]

QUESTION_FORM = Form(
    "クイズの問題を投稿(1/2)",
    [Field("question", "問題文", MAX_QUESTION_CHARS, discord.TextStyle.paragraph)],
)
ANSWER_FORM = Form(
    "クイズの問題を投稿(2/2)",
    [
        Field("answer", "正解", MAX_CHOICE_CHARS, description=SHUFFLE_NOTE),
        *(Field(key, f"不正解{i}", MAX_CHOICE_CHARS) for i, key in enumerate(WRONG_KEYS, 1)),
        Field("explanation", "解説", MAX_EXPLANATION_CHARS, discord.TextStyle.paragraph),
    ],
)

# 問題文を直すボタン(ボタンの文字, 開くフォーム)
FIX_QUESTION = ("問題文を直す", QUESTION_FORM)


class QuizSubmission:
    """1回の `/quizadd` での投稿。"""

    def __init__(self, save: SaveQuiz):
        self.save = save
        # これまでに入力された内容 {Field.key: 内容}。直すときに、フォームに残しておく。
        self.inputs: dict[str, str] = {}
        # 投稿済みか、保存中なら、それ以上は操作を受け付けない(二重に投稿しない)。
        self.closed = False
        self.view: SubmissionView | None = None

    def find_error(self, form: Form) -> str | None:
        """入力済みのフォームに問題があれば、利用者に見せる理由を返す。

        内容が正しいかは確認しない。空欄と、正解が決まらなくなる選択肢の重複だけを確認する。
        """
        if not all(self.inputs.get(field.key) for field in form.fields):
            return "空欄があります。すべて入力してください。"
        if form is ANSWER_FORM and has_duplicates(
            [self.inputs[key] for key in ("answer", *WRONG_KEYS)]
        ):
            return "同じ選択肢があります。4つとも違う内容にしてください。"
        return None

    def build_quiz(self) -> Quiz:
        return make_user_quiz(
            self.inputs["question"],
            self.inputs["answer"],
            [self.inputs[key] for key in WRONG_KEYS],
            self.inputs["explanation"],
        )

    def build_preview(self) -> discord.Embed:
        """これまでに入力された内容を表示する。"""
        lines = [
            f"**{field.label}:** {escape_markdown(self.inputs[field.key])}"
            for form in (QUESTION_FORM, ANSWER_FORM)
            for field in form.fields
            if self.inputs.get(field.key)
        ]
        description = "\n".join(lines)
        # 記号が多いとエスケープで長くなる。確認用の表示だけを省略し、投稿内容は変えない。
        if len(description) > MAX_EMBED_CHARS:
            description = description[: MAX_EMBED_CHARS - 1] + "…"
        return discord.Embed(color=discord.Color.blue(), description=description or None)

    async def open(self, interaction: discord.Interaction, form: Form) -> None:
        await interaction.response.send_modal(SubmissionModal(self, form))

    async def start(self, interaction: discord.Interaction) -> None:
        await self.open(interaction, QUESTION_FORM)

    async def receive(self, interaction: discord.Interaction, inputs: dict[str, str]) -> None:
        """フォームの内容を受け取る。すべてそろったら保存し、まだなら次に進むボタンを出す。"""
        self.inputs |= {key: text.strip() for key, text in inputs.items()}
        has_answer = "answer" in self.inputs
        question_error = self.find_error(QUESTION_FORM)
        answer_error = self.find_error(ANSWER_FORM) if has_answer else None
        is_ready = has_answer and not (question_error or answer_error)
        # ここまでに待つ処理をはさまないので、同時に送信されても保存は1回だけになる。
        self.closed = is_ready

        # 3秒以内に応答しないと失敗になるため、保存する前に受付だけ返しておく。
        if interaction.message is None:
            # コマンドから開いたフォームには、書き換えるメッセージがまだない。
            await interaction.response.defer(ephemeral=True, thinking=True)
        else:
            await interaction.response.defer()

        if question_error:
            await self._show(interaction, f":warning: {question_error}", [FIX_QUESTION])
        elif not is_ready:
            # 1つ目のフォームだけで終わったと思われやすいので、まだ途中だとはっきり伝える。
            label = "選択肢と解説を直す" if answer_error else "選択肢と解説を入力する"
            warning = f":warning: {answer_error}\n" if answer_error else ""
            await self._show(
                interaction,
                f"{warning}**✏️ まだ投稿は完了していません！(1/2)**\n"
                f"下の「{label}」を押して、フォームを送信すると投稿が完了します。\n"
                f"{SHUFFLE_NOTE}",
                [(label, ANSWER_FORM), FIX_QUESTION],
            )
        else:
            await self._save(interaction)

    async def _save(self, interaction: discord.Interaction) -> None:
        try:
            count = await self.save(self.build_quiz())
        except Exception:
            logger.exception("Failed to save the submitted quiz")
            self.closed = False
            await self._show(
                interaction,
                ":warning: 保存できませんでした。入力した内容は残っているので、"
                "少し待ってから「もう一度投稿する」を押してください。",
                [("もう一度投稿する", None), FIX_QUESTION, ("選択肢と解説を直す", ANSWER_FORM)],
            )
            return

        if self.view:
            self.view.stop()
        waiting = "" if count is None else f"(出題待ち: {count}問)"
        await interaction.edit_original_response(
            content=(
                "✅ **問題を投稿しました！**\n"
                "選択肢はランダムにシャッフルして、古い投稿から順に1日1問ずつ出題します。"
                f"{waiting}"
            ),
            embed=self.build_preview(),
            view=None,
        )

    async def _show(
        self,
        interaction: discord.Interaction,
        content: str,
        buttons: list[tuple[str, Form | None]],
    ) -> None:
        """入力した内容と、次に進むためのボタンを表示する。"""
        if self.view:
            self.view.stop()
        self.view = SubmissionView(self, interaction, buttons)
        await interaction.edit_original_response(
            content=content, embed=self.build_preview(), view=self.view
        )

    async def reject_if_closed(self, interaction: discord.Interaction) -> bool:
        """すでに投稿済みか保存中の場合は、そう伝えてTrueを返す。"""
        if self.closed:
            await interaction.response.send_message(
                "この問題は投稿済みか、保存しているところです。"
                "別の問題を投稿するには `/quizadd` を使ってください。",
                ephemeral=True,
            )
        return self.closed


class SubmissionModal(discord.ui.Modal):
    """Form の項目を入力するフォーム。前に入力した内容があれば、残しておく。"""

    def __init__(self, submission: QuizSubmission, form: Form):
        super().__init__(title=form.title, timeout=FORM_TIMEOUT_SECONDS)
        self.submission = submission
        self.inputs: dict[str, discord.ui.TextInput] = {}
        for field in form.fields:
            text_input = discord.ui.TextInput(
                style=field.style,
                max_length=field.max_chars,
                default=submission.inputs.get(field.key) or None,
            )
            self.inputs[field.key] = text_input
            self.add_item(
                discord.ui.Label(
                    text=field.label, description=field.description, component=text_input
                )
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if await self.submission.reject_if_closed(interaction):
            return
        inputs = {key: text_input.value for key, text_input in self.inputs.items()}
        await self.submission.receive(interaction, inputs)


class SubmissionView(discord.ui.View):
    """フォームを開くボタン。buttons は (ボタンの文字, 開くフォーム) で、先頭を目立たせる。

    フォームがNoneのボタンは、入力済みの内容でもう一度投稿する。
    """

    def __init__(
        self,
        submission: QuizSubmission,
        interaction: discord.Interaction,
        buttons: list[tuple[str, Form | None]],
    ):
        super().__init__(timeout=BUTTON_TIMEOUT_SECONDS)
        self.submission = submission
        self.interaction = interaction
        self.deadline = time.monotonic() + BUTTON_TIMEOUT_SECONDS
        style = discord.ButtonStyle.primary
        for label, form in buttons:
            button = discord.ui.Button(label=label, style=style)
            button.callback = self._make_callback(form)
            self.add_item(button)
            style = discord.ButtonStyle.secondary

    def _make_callback(self, form: Form | None):
        async def callback(interaction: discord.Interaction):
            if form is None:
                await self.submission.receive(interaction, {})
            else:
                await self.submission.open(interaction, form)

        return callback

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # 通常は、ボタンを押すと制限時間が延びる。画面を書き換えられる期限(表示から15分)は
        # 延びないので、残り時間を設定し直して、制限時間も延びないようにする。
        self.timeout = max(self.deadline - time.monotonic(), 1)
        return not await self.submission.reject_if_closed(interaction)

    async def on_timeout(self) -> None:
        # 保存中や投稿後の表示は書き換えない。
        if self.submission.closed:
            return
        # 入力中の内容が失われないように、開いているフォームからは続けられるようにしておく。
        try:
            await self.interaction.edit_original_response(
                content=(
                    "時間切れになりました。フォームを開いている場合は、そのまま送信すれば"
                    "続けられます。閉じた場合は、もう一度 `/quizadd` からやり直してください。"
                ),
                view=None,
            )
        except discord.HTTPException:
            logger.info("Could not update the expired quiz submission")
