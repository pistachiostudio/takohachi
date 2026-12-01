import asyncio
import logging
import os
from collections.abc import Sequence
from datetime import date, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from libs import quiz_db
from libs.gemini import PREFERRED_MODELS
from libs.quiz import Quiz as QuizData
from libs.quiz import create_quiz
from libs.utils import now_jst
from settings import GUILD_ID
from views.quiz import QuizButton, build_quiz_embed, build_quiz_view, custom_id_prefix

logger = logging.getLogger(__name__)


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
        # クイズを1問ずつ順番に作るためのロック(似た問題を避けるため、直前の問題も参照する)
        self._lock = asyncio.Lock()

    async def cog_load(self):
        # 再起動前に投稿したクイズのボタンも使えるようにする。
        self.bot.add_dynamic_items(QuizButton)
        if is_production():
            self.prepare_daily_quiz.start()

    async def cog_unload(self):
        self.prepare_daily_quiz.cancel()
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

    async def prepare_quiz(
        self, quiz_date: str, *, models: Sequence[str] | None = None, timeout: float = 60
    ) -> QuizData | None:
        """quiz_date のクイズを作って保存する(投稿はしない)。用意できなければNoneを返す。

        すでに保存されていれば、新しく作らずにそれを返す。
        quiz_date は出題日。/quizpost では、何度でも出題できるように後ろに番号が付く。
        models と timeout は create_quiz を参照。
        """
        async with self._lock:
            stored, recent = await asyncio.to_thread(_load, quiz_date)
            if stored:
                return stored.quiz
            quiz = await create_quiz(recent, models=models, timeout=timeout)
            if quiz is not None:
                await asyncio.to_thread(_save, quiz_date, quiz)
            return quiz

    async def send_quiz(
        self, channel: discord.abc.Messageable, quiz_date: str, quiz: QuizData
    ) -> None:
        """prepare_quiz で用意したクイズを投稿し、投稿済みとして記録する。"""
        message = await channel.send(
            embed=build_quiz_embed(quiz), view=build_quiz_view(quiz_date)
        )
        await asyncio.to_thread(_mark_posted, quiz_date, message.id)

    async def get_daily_quiz(
        self, channel: discord.abc.Messageable, quiz_date: str
    ) -> QuizData | None:
        """朝の投稿(cogs.wt_task)に続けて出すクイズを返す。出せるものがなければNoneを返す。

        朝の投稿を止めたり遅らせたりしないよう、ここではクイズを作らず、例外も出さない。
        """
        if not is_production():
            return None
        try:
            stored, _ = await asyncio.to_thread(_load, quiz_date)
            if stored is None:
                logger.warning("Daily quiz is not ready; skipping today's quiz")
                return None
            # 投稿前に /quizvoid で対象外にした問題も出さない。
            if stored.message_id or stored.voided:
                return None
            # 投稿の直後に落ちて記録できていない場合は、もう一度投稿せずに記録だけ直す。
            message = await self._find_posted(channel, quiz_date)
            if message is not None:
                await asyncio.to_thread(_mark_posted, quiz_date, message.id)
                return None
            return stored.quiz
        except Exception:
            logger.exception("Failed to get daily quiz")
            return None

    @tasks.loop(hours=1)
    async def prepare_daily_quiz(self):
        """次に出すクイズを前もって作っておく。できていなければ1時間ごとに再挑戦する。

        8時以降は翌日分、0〜5時台は当日分を作る。6〜7時台は朝の投稿と重ならないように作らない。
        時間に余裕があるので、日中は軽量モデルを使わず、1モデルあたりの待ち時間も長くする。
        日付が変わっても用意できていなければ、軽量モデルも使う。
        """
        now = now_jst()
        if now.hour in (6, 7):
            return
        is_today = now.hour < 6
        quiz_date = (now.date() + timedelta(days=0 if is_today else 1)).isoformat()
        try:
            quiz = await self.prepare_quiz(
                quiz_date, models=None if is_today else PREFERRED_MODELS, timeout=180
            )
            logger.info("Daily quiz (%s): %s", quiz_date, "ready" if quiz else "not ready")
        except Exception:
            # ここで捕まえないとループが止まり、以降の再挑戦がされなくなる。
            logger.exception("Failed to prepare daily quiz")

    @prepare_daily_quiz.before_loop
    async def before_prepare_daily_quiz(self):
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
        quiz = await self.quiz.prepare_quiz(quiz_date)
        if quiz is None:
            result = ":warning: クイズを用意できませんでした。詳しくはログを確認してください。"
        else:
            await self.quiz.send_quiz(interaction.channel, quiz_date, quiz)
            result = "クイズを投稿しました。"
        await interaction.followup.send(result, ephemeral=True)


async def setup(bot: commands.Bot):
    guild = discord.Object(id=GUILD_ID)
    quiz = Quiz(bot)
    await bot.add_cog(quiz, guilds=[guild])
    if not is_production():
        await bot.add_cog(QuizTest(quiz), guilds=[guild])
