import asyncio
import logging
import os
from datetime import date, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from libs import quiz_db
from libs.quiz import Quiz as QuizData
from libs.quiz import create_quiz
from libs.utils import now_jst
from settings import GUILD_ID
from views.quiz import QuizButton, build_quiz_embed, build_quiz_view, custom_id_prefix

logger = logging.getLogger(__name__)

CHANNEL_ID = 762575939623452682


def is_production() -> bool:
    """本番環境か。毎朝の自動出題は本番だけ、/quizpost は本番以外だけで使えるようにする。

    PR環境のBotも本番と同じチャンネルを使い、PREFIXも本番と同じなので、
    Railwayの環境名で見分ける。
    """
    return os.getenv("RAILWAY_ENVIRONMENT_NAME") == "production"


def _load(quiz_date: str) -> tuple[quiz_db.StoredQuiz | None, list[tuple[str, str]]]:
    with quiz_db.connect() as conn:
        return quiz_db.get_quiz(conn, quiz_date), quiz_db.recent_quizzes(conn)


def _save(quiz_date: str, quiz: QuizData) -> None:
    with quiz_db.connect() as conn:
        quiz_db.save_quiz(conn, quiz_date, quiz)


def _mark_posted(quiz_date: str, message_id: int) -> None:
    with quiz_db.connect() as conn:
        quiz_db.mark_posted(conn, quiz_date, message_id)


def _get_stats(user_id: int) -> tuple[int, int]:
    with quiz_db.connect() as conn:
        return quiz_db.get_stats(conn, user_id)


def _void(quiz_date: str) -> bool:
    with quiz_db.connect() as conn:
        return quiz_db.void_quiz(conn, quiz_date)


class Quiz(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # 朝の投稿後の出題と再挑戦が重なっても、1問だけ投稿するためのロック
        self._lock = asyncio.Lock()
        # 今日の雑学の (日付, 本文)。同じ話題の出題を避けるために使う。
        self._trivia: tuple[str, str] | None = None

    async def cog_load(self):
        # 再起動前に投稿したクイズのボタンも使えるようにする。
        self.bot.add_dynamic_items(QuizButton)
        if is_production():
            self.retry_post.start()

    async def cog_unload(self):
        self.retry_post.cancel()
        self.bot.remove_dynamic_items(QuizButton)

    async def _find_posted(
        self, channel: discord.abc.Messageable, quiz_date: str
    ) -> discord.Message | None:
        """投稿の直後に落ちるなどして記録できなかった、その日のクイズの投稿を探す。"""
        prefix = custom_id_prefix(quiz_date)
        after = now_jst() - timedelta(days=1)
        async for message in channel.history(limit=200, after=after, oldest_first=False):
            if message.author.id != self.bot.user.id:
                continue
            for row in message.components:
                for item in getattr(row, "children", []):
                    if (getattr(item, "custom_id", None) or "").startswith(prefix):
                        return message
        return None

    async def post_quiz(self, channel: discord.abc.Messageable, quiz_date: str) -> str:
        """quiz_date のクイズをまだ投稿していなければ投稿し、結果を説明する文を返す。

        quiz_date は出題日。/quizpost では、何度でも出題できるように後ろに番号が付く。
        """
        async with self._lock:
            stored, recent = await asyncio.to_thread(_load, quiz_date)
            if stored and stored.message_id:
                return "クイズは投稿済みです。"

            if stored:
                # 前回、問題の保存後に失敗している。実は投稿できていた場合は、記録だけ直す。
                quiz = stored.quiz
                message = await self._find_posted(channel, quiz_date)
            else:
                trivia = None
                if self._trivia and self._trivia[0] == quiz_date:
                    trivia = self._trivia[1]
                quiz = await create_quiz(recent, trivia)
                if quiz is None:
                    return (
                        ":warning: クイズを用意できませんでした。詳しくはログを確認してください。"
                    )
                # ボタンがすぐ押されても答え合わせできるように、投稿より先に保存する。
                await asyncio.to_thread(_save, quiz_date, quiz)
                message = None

            if message is None:
                message = await channel.send(
                    embed=build_quiz_embed(quiz), view=build_quiz_view(quiz_date)
                )
            await asyncio.to_thread(_mark_posted, quiz_date, message.id)
            return "クイズを投稿しました。"

    async def _auto_post(self):
        try:
            result = await self.post_quiz(
                self.bot.get_channel(CHANNEL_ID), now_jst().date().isoformat()
            )
            logger.info("Daily quiz: %s", result)
        except Exception:
            # ここで捕まえないとretry_postのループが止まり、以降の再挑戦がされなくなる。
            logger.exception("Failed to post daily quiz")

    @commands.Cog.listener()
    async def on_morning_post_finished(self, trivia_text: str | None):
        """朝の投稿(cogs.wt_task)が終わったら、続けてクイズを出す。"""
        if not is_production():
            return
        if trivia_text:
            self._trivia = (now_jst().date().isoformat(), trivia_text)
        await self._auto_post()

    @tasks.loop(seconds=600.0)
    async def retry_post(self):
        """朝の投稿に続けて出せなかった場合に、7時台のうちは10分ごとに再挑戦する。"""
        now = now_jst()
        # 7:00〜7:09は朝の投稿を待つ。先にクイズが出ないようにするため。
        if now.hour == 7 and now.minute >= 10:
            await self._auto_post()

    @retry_post.before_loop
    async def before_retry_post(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="quizstats", description="自分のクイズの正答率を表示します。")
    async def quizstats(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        correct, total = await asyncio.to_thread(_get_stats, interaction.user.id)
        if total:
            description = f"**正答率: {correct / total:.1%}**\n{total}問中 {correct}問正解"
        else:
            description = "集計対象の回答がまだありません。"
        await interaction.followup.send(
            embed=discord.Embed(
                title="🧠 クイズの成績", description=description, color=discord.Color.blue()
            ),
            ephemeral=True,
        )

    # --- ここからは管理者のみのコマンド(権限の考え方は cogs.currency と同じ) ---

    @app_commands.command(
        name="quizvoid", description="[admin]出題ミスのあったクイズを集計対象外にします。"
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(quiz_date="出題日(例: 2026-12-01)。入力しない場合は今日。")
    async def quizvoid(self, interaction: discord.Interaction, quiz_date: str | None = None):
        await interaction.response.defer(ephemeral=True)
        try:
            day = date.fromisoformat(quiz_date) if quiz_date else now_jst().date()
        except ValueError:
            await interaction.followup.send(
                ":warning: 日付は 2026-12-01 の形で入力してください。", ephemeral=True
            )
            return

        if await asyncio.to_thread(_void, day.isoformat()):
            message = f"{day.isoformat()} のクイズを集計対象外にしました。"
        else:
            message = f":warning: {day.isoformat()} のクイズはありません。"
        await interaction.followup.send(message, ephemeral=True)


class QuizTest(commands.Cog):
    """動作確認用のコマンド。本番では読み込まない。"""

    def __init__(self, quiz: Quiz):
        self.quiz = quiz

    @app_commands.command(
        name="quizpost",
        description="[admin][テスト用]新しいクイズをこのチャンネルに投稿します。何度でも使えます。",
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def quizpost(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        # 実行ごとに違うIDを付けて別の問題として保存し、前のクイズのボタンや回答と混ざらないようにする。
        quiz_date = f"{now_jst().date().isoformat()}-{interaction.id}"
        result = await self.quiz.post_quiz(interaction.channel, quiz_date)
        await interaction.followup.send(result, ephemeral=True)


async def setup(bot: commands.Bot):
    guild = discord.Object(id=GUILD_ID)
    quiz = Quiz(bot)
    await bot.add_cog(quiz, guilds=[guild])
    if not is_production():
        await bot.add_cog(QuizTest(quiz), guilds=[guild])
