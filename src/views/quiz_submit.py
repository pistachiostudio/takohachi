"""`/quizadd` で、クイズの問題を順番に質問しながら入力してもらう画面。

答えがほかの人に見えないように、入力欄(モーダル)と、本人にだけ見えるメッセージを使う。
Discordでは入力欄を送信した直後に次の入力欄を開けないため、間にボタンをはさむ。
"""

import logging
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

logger = logging.getLogger(__name__)

# 操作がないときに終了するまでの秒数。Discordでは、最後の操作から15分を過ぎると
# 本人にだけ見えるメッセージを書き換えられなくなるため、それより短くする。
TIMEOUT_SECONDS = 14 * 60

# 投稿を保存して、出題待ちの投稿の数を返す処理。失敗したら、同じ投稿でもう一度呼ばれる。
SaveQuiz = Callable[[Quiz], Awaitable[int]]


class Step(NamedTuple):
    key: str
    name: str
    prompt: str
    labels: list[str]
    max_chars: int
    style: discord.TextStyle


STEPS = [
    Step(
        "question",
        "問題文",
        "まず問題文をください",
        ["問題文"],
        MAX_QUESTION_CHARS,
        discord.TextStyle.paragraph,
    ),
    Step(
        "answer",
        "正解",
        "次に正解をください",
        ["正解"],
        MAX_CHOICE_CHARS,
        discord.TextStyle.short,
    ),
    Step(
        "wrong_answers",
        "不正解",
        "不正解の選択肢を3つください",
        ["不正解1", "不正解2", "不正解3"],
        MAX_CHOICE_CHARS,
        discord.TextStyle.short,
    ),
    Step(
        "explanation",
        "解説",
        "最後に解説をください",
        ["解説"],
        MAX_EXPLANATION_CHARS,
        discord.TextStyle.paragraph,
    ),
]


class QuizSubmission:
    """1人分の入力の途中経過。"""

    def __init__(self, save: SaveQuiz):
        self.save = save
        # 受け付けた内容 {Step.key: 入力欄ごとの値}
        self.values: dict[str, list[str]] = {}
        # 最後に入力された内容。受け付けられなかったときも、次の入力欄に残しておく。
        self.inputs: dict[str, list[str]] = {}
        # 投稿した・やめた・投稿の保存中なら、それ以上は操作を受け付けない。
        self.closed = False
        self.view: SubmissionView | None = None

    def next_step(self) -> Step | None:
        """まだ入力していない最初の項目を返す。すべて入力済みならNone。"""
        return next((step for step in STEPS if step.key not in self.values), None)

    def accept(self, step: Step, inputs: list[str]) -> str | None:
        """入力を受け付ける。受け付けられなければ、その理由を返す。

        内容が正しいかは確認しない。空欄と、正解が決まらなくなる選択肢の重複だけを確認する。
        """
        inputs = [text.strip() for text in inputs]
        self.inputs[step.key] = inputs
        if not all(inputs):
            return "空欄があります。すべて入力してください。"
        values = self.values | {step.key: inputs}
        if has_duplicates([*values.get("answer", []), *values.get("wrong_answers", [])]):
            return "同じ選択肢があります。4つとも違う内容にしてください。"
        self.values = values
        return None

    def build_quiz(self) -> Quiz:
        return make_user_quiz(
            self.values["question"][0],
            self.values["answer"][0],
            self.values["wrong_answers"],
            self.values["explanation"][0],
        )

    def build_embed(self) -> discord.Embed:
        """ここまでに入力した内容を表示する。"""
        lines = []
        for step in STEPS:
            if step.key in self.values:
                lines.append(f"**{step.name}:** {' / '.join(self.values[step.key])}")
        return discord.Embed(color=discord.Color.blue(), description="\n".join(lines) or None)

    async def start(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(StepModal(self, STEPS[0]))

    async def show(self, interaction: discord.Interaction, error: str | None = None) -> None:
        """次の質問(すべて入力済みなら確認画面)を表示する。"""
        step = self.next_step()
        if step:
            content = f"**{step.prompt}**({STEPS.index(step) + 1}/{len(STEPS)})"
        else:
            content = "**この内容で投稿しますか？**\n正解の位置(1〜4)は、ランダムに決まります。"
        if error:
            content = f":warning: {error}\n\n{content}"

        if self.view:
            self.view.stop()
        self.view = SubmissionView(self, interaction)
        message = {"content": content, "embed": self.build_embed(), "view": self.view}
        if not self.values:
            message["embed"] = None
        if interaction.message is None:
            # コマンドから開いた最初の入力欄には、書き換えるメッセージがまだない。
            if message["embed"] is None:
                del message["embed"]
            await interaction.response.send_message(**message, ephemeral=True)
        else:
            await interaction.response.edit_message(**message)

    async def submit(self, interaction: discord.Interaction) -> None:
        """入力された問題を保存する。失敗しても、入力した内容は残す。"""
        # 保存中にもう一度押されても、二重に投稿しない。
        self.closed = True
        await interaction.response.defer()
        try:
            count = await self.save(self.build_quiz())
        except Exception:
            logger.exception("Failed to save the submitted quiz")
            self.closed = False
            await interaction.edit_original_response(
                content=(
                    ":warning: 保存できませんでした。入力した内容は残っているので、"
                    "少し待ってからもう一度「投稿する」を押してください。"
                )
            )
            return
        self.view.stop()
        await interaction.edit_original_response(
            content=(
                "✅ **問題を投稿しました！**\n"
                f"投稿された問題は、古い順に1日1問ずつ出題します。(出題待ち: {count}問)"
            ),
            view=None,
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.closed = True
        self.view.stop()
        await interaction.response.edit_message(
            content="投稿をやめました。", embed=None, view=None
        )

    async def reject_if_closed(self, interaction: discord.Interaction) -> bool:
        """すでに終わっている場合は、そう伝えてTrueを返す。"""
        if self.closed:
            await interaction.response.send_message(
                "この投稿の入力は終わっています。新しく投稿するには `/quizadd` を使ってください。",
                ephemeral=True,
            )
        return self.closed


class StepModal(discord.ui.Modal):
    """1つの質問の入力欄。"""

    def __init__(self, submission: QuizSubmission, step: Step):
        super().__init__(title=step.prompt, timeout=TIMEOUT_SECONDS)
        self.submission = submission
        self.step = step
        previous = submission.inputs.get(step.key, [None] * len(step.labels))
        self.fields = [
            discord.ui.TextInput(
                style=step.style, max_length=step.max_chars, default=value or None
            )
            for value in previous
        ]
        for label, field in zip(step.labels, self.fields, strict=True):
            self.add_item(discord.ui.Label(text=label, component=field))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if await self.submission.reject_if_closed(interaction):
            return
        error = self.submission.accept(self.step, [field.value for field in self.fields])
        await self.submission.show(interaction, error)


class SubmissionView(discord.ui.View):
    """次の入力欄を開くボタン。すべて入力済みなら、投稿と修正のボタン。"""

    def __init__(self, submission: QuizSubmission, interaction: discord.Interaction):
        super().__init__(timeout=TIMEOUT_SECONDS)
        self.submission = submission
        self.interaction = interaction

        step = submission.next_step()
        if step:
            self._add_button("入力する", discord.ButtonStyle.primary, self._open(step))
        else:
            self._add_button("投稿する", discord.ButtonStyle.success, submission.submit)
        # 入力済みの項目は、途中でも確認画面でも直せる。
        for done in STEPS:
            if done.key in submission.values:
                self._add_button(
                    f"{done.name}を直す", discord.ButtonStyle.secondary, self._open(done), row=1
                )
        self._add_button("やめる", discord.ButtonStyle.danger, submission.cancel)

    def _add_button(self, label, style, callback, row=0):
        button = discord.ui.Button(label=label, style=style, row=row)
        button.callback = callback
        self.add_item(button)

    def _open(self, step: Step):
        async def callback(interaction: discord.Interaction):
            await interaction.response.send_modal(StepModal(self.submission, step))

        return callback

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return not await self.submission.reject_if_closed(interaction)

    async def on_timeout(self) -> None:
        # 保存中や終了後の表示は書き換えない。
        if self.submission.closed:
            return
        self.submission.closed = True
        try:
            await self.interaction.edit_original_response(
                content="時間切れになりました。もう一度 `/quizadd` からやり直してください。",
                view=None,
            )
        except discord.HTTPException:
            logger.info("Could not update the expired quiz submission")
