import asyncio
import logging
import os
import sqlite3
from collections.abc import Sequence
from datetime import date, time, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.autodelete import CHANNEL_TTLS
from cogs.wt_task import CHANNEL_ID
from libs import quiz_db
from libs.fallback_quizzes import get_fallback_quizzes
from libs.gemini import PREFERRED_MODELS, STOCK_MODELS
from libs.morning import is_posted_today
from libs.quiz import Quiz as QuizData
from libs.quiz import create_quiz
from libs.utils import JST, is_last_day_of_month, now_jst
from settings import GUILD_ID
from views.mention_post import respond_mention_post, send_mention_post
from views.quiz import (
    REVEAL_TITLE,
    QuizButton,
    build_quiz_embed,
    build_quiz_view,
    build_ranking_embed,
    build_reveal_embeds,
    custom_id_prefix,
)
from views.quiz_submit import QuizSubmission

logger = logging.getLogger(__name__)

# 作り置きしておく問題の数。GeminiやWikipediaが使えない日が続いても、この日数分は出題できる。
STOCK_TARGET = 20
# 作り置きがこの数より少なければ、軽量モデルも使い、この数になるまで続けて作る。
STOCK_LOW = 3
# 作り置きが STOCK_LOW 問以上あれば、この時間ごと(0時から数える)にだけ補充する。
# 上位モデルの無料枠(モデルごとに1日20回。日本時間の17時、夏時間は16時にリセット)を、
# 翌朝の雑学にも残すため。起動時刻から数えないので、再起動しても補充する時間帯は変わらない
# (補充する時間帯に再起動すると、その分は増える)。
STOCK_INTERVAL_HOURS = 2

# クイズの出題を始める日。この日より前には自動で出題しない。
FIRST_QUIZ_DATE = date(2026, 12, 2)
# この時刻以降にその日のクイズが未投稿なら、朝の投稿を待たずに投稿する。
CATCH_UP_TIME = time(7, 20)
# 朝の処理が終わらない場合も、この時刻を過ぎたら待たずに投稿する。
CATCH_UP_FORCE_TIME = time(8, 0)

# その日のクイズの答え合わせを投稿する時刻。最初の時刻に投稿できなければ、残りの時刻に再試行する。
REVEAL_TIMES = [time(hour, minute, tzinfo=JST) for hour in range(20, 24) for minute in (0, 10)]
# クイズの投稿が消えて回答できなくなるまでの時間。答え合わせは、これより後に投稿する。
# autodelete は10分ごとに動くので、その分の余裕を見る。
QUIZ_LIFETIME = timedelta(seconds=CHANNEL_TTLS[CHANNEL_ID], minutes=20)

# 失敗したときに、次に試すまでの秒数(この数だけ再試行する)
CLAIM_RETRY_DELAYS = [1, 2]
SEND_RETRY_DELAYS = [5, 10, 15]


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


def _claim(quiz_date: str) -> tuple[quiz_db.StoredQuiz, bool]:
    with quiz_db.connect() as conn:
        return quiz_db.claim_daily_quiz(conn, quiz_date, get_fallback_quizzes())


def _load_daily(quiz_date: str) -> tuple[quiz_db.StoredQuiz | None, bool]:
    """その日の問題(まだ決まっていなければNone)と、回答した人がいるかを返す。"""
    with quiz_db.connect() as conn:
        return quiz_db.get_quiz(conn, quiz_date), quiz_db.has_answers(conn, quiz_date)


def _claim_user_quiz(quiz_date: str) -> tuple[QuizData, str] | None:
    with quiz_db.connect() as conn:
        return quiz_db.claim_user_quiz(conn, quiz_date)


def _release(quiz_date: str, waiting_id: str) -> None:
    with quiz_db.connect() as conn:
        quiz_db.release_quiz(conn, quiz_date, waiting_id)


def _add_user_quiz(submission_id: int, quiz: QuizData) -> int | None:
    """投稿された問題を保存し、出題待ちの投稿の数を返す。

    同じ投稿をやり直した場合は、二重に登録せず、新しい内容に置き換える。
    保存できていれば、数を調べられなくても失敗にはせず、Noneを返す。
    """
    with quiz_db.connect() as conn:
        quiz_db.save_user_quiz(conn, f"{quiz_db.USER_PREFIX}{submission_id}", quiz)
        try:
            return quiz_db.count_waiting(conn, quiz_db.USER_PREFIX)
        except sqlite3.Error:
            logger.exception("Failed to count the waiting user quizzes")
            return None


def _count_waiting(prefix: str) -> int:
    with quiz_db.connect() as conn:
        return quiz_db.count_waiting(conn, prefix)


def _get_stats(user_id: int) -> tuple[int, int]:
    with quiz_db.connect() as conn:
        return quiz_db.get_stats(conn, user_id)


def _quiz_number(quiz_date: str) -> int:
    with quiz_db.connect() as conn:
        return quiz_db.quiz_number(conn, quiz_date, FIRST_QUIZ_DATE.isoformat())


def _load_reveal(quiz_date: str) -> tuple[quiz_db.StoredQuiz | None, float | None, int]:
    """その日の問題と、正答率(誰も答えていなければNone)、クイズの番号を返す。"""
    with quiz_db.connect() as conn:
        return (
            quiz_db.get_quiz(conn, quiz_date),
            quiz_db.get_accuracy(conn, quiz_date),
            quiz_db.quiz_number(conn, quiz_date, FIRST_QUIZ_DATE.isoformat()),
        )


def _load_ranking(last_date: date) -> tuple[int, list[quiz_db.RankEntry]]:
    with quiz_db.connect() as conn:
        return quiz_db.get_ranking(conn, FIRST_QUIZ_DATE.isoformat(), last_date.isoformat())


async def ranking_embeds(last_date: date) -> list[discord.Embed]:
    """last_date までのランキングの埋め込み。作れなければ空のリスト(クイズの投稿は止めない)。"""
    try:
        total, ranking = await asyncio.to_thread(_load_ranking, last_date)
    except Exception:
        logger.exception("Failed to load the quiz ranking")
        return []
    return [build_ranking_embed(total, ranking, last_date)]


def _void(quiz_date: str) -> bool:
    with quiz_db.connect() as conn:
        return quiz_db.void_quiz(conn, quiz_date)


class Quiz(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # クイズを1問ずつ順番に作るためのロック(似た問題を避けるため、直前の問題も参照する)
        self._lock = asyncio.Lock()
        # 朝の投稿と catch_up が重なっても、二重に投稿しないためのロック
        self._post_lock = asyncio.Lock()
        # 投稿済みのクイズ {quiz_date: メッセージID}。DBへの記録に失敗しても、二重に投稿しない。
        self._sent: dict[str, int] = {}
        # 朝の処理(cogs.wt_task)の実行中か。catch_up が朝の投稿を追い越さないようにする。
        self.morning_in_progress = False
        # 答え合わせを投稿した(または、しないと決めた)出題日
        self._revealed: set[str] = set()

    async def cog_load(self):
        # 再起動前に投稿したクイズのボタンも使えるようにする。
        self.bot.add_dynamic_items(QuizButton)
        # 環境名を読み違えるとクイズがまったく出なくなるため、起動直後に確認できるようにする。
        logger.info(
            "Quiz auto-post: %s (RAILWAY_ENVIRONMENT_NAME=%s)",
            "enabled" if is_production() else "disabled",
            os.getenv("RAILWAY_ENVIRONMENT_NAME"),
        )
        if is_production():
            self.fill_stock.start()
            self.catch_up.start()
            self.reveal.start()

    async def cog_unload(self):
        self.fill_stock.cancel()
        self.catch_up.cancel()
        self.reveal.cancel()
        self.bot.remove_dynamic_items(QuizButton)

    def is_revealed(self, day: date) -> bool:
        """day の答え合わせが済んだか(投稿しないと決めた日も含む)。"""
        return day.isoformat() in self._revealed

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
        self,
        quiz_date: str,
        *,
        models: Sequence[str] | None = None,
        timeout: float = 60,
        save_quota: bool = False,
    ) -> QuizData | None:
        """quiz_date のクイズを作って保存する(投稿はしない)。用意できなければNoneを返す。

        すでに保存されていれば、新しく作らずにそれを返す。
        quiz_date は、作り置きでは「stock-」で始まるID、/quizpost では出題日に番号を付けたID。
        models と timeout、save_quota は create_quiz を参照。
        """
        async with self._lock:
            stored, recent = await asyncio.to_thread(_load, quiz_date)
            if stored:
                return stored.quiz
            quiz = await create_quiz(
                recent, models=models, timeout=timeout, save_quota=save_quota
            )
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

    async def _is_posted(self, channel: discord.abc.Messageable, quiz_date: str) -> bool:
        """記録に失敗していても、実際に投稿済みかを確認する。投稿済みなら記録も直す。"""
        message_id = self._sent.get(quiz_date)
        if message_id is None:
            try:
                message = await self._find_posted(channel, quiz_date)
            except Exception:
                # 確認できないだけでクイズが出なくならないように、未投稿とみなす。
                logger.exception("Failed to look for the posted quiz")
                return False
            if message is None:
                return False
            message_id = message.id
        self._sent[quiz_date] = message_id
        try:
            await asyncio.to_thread(_mark_posted, quiz_date, message_id)
        except Exception:
            logger.exception("Failed to record the posted quiz")
        return True

    async def get_daily_quiz(
        self, channel: discord.abc.Messageable, quiz_date: str
    ) -> QuizData | None:
        """その日に出すクイズを返す。投稿済みの場合だけNoneを返す(本番以外では常にNone)。

        作り置きや予備の問題から選ぶだけなので、GeminiやWikipediaが使えなくても必ず返せる。
        例外は出さない。DBが使えず用意できない場合もNoneを返すが、あとで catch_up が再試行する。
        """
        if not is_production():
            return None
        for delay in [*CLAIM_RETRY_DELAYS, None]:
            try:
                # 投稿済みなのに記録できていないことがある。対象外にした問題を差し替えると、
                # 投稿済みのボタンが別の問題につながるので、問題を選ぶ前に確認する。
                stored, answered = await asyncio.to_thread(_load_daily, quiz_date)
                if stored and (
                    stored.message_id or answered or await self._is_posted(channel, quiz_date)
                ):
                    return None
                stored, is_new = await asyncio.to_thread(_claim, quiz_date)
            except Exception:
                logger.exception("Failed to get daily quiz")
                if delay is not None:
                    await asyncio.sleep(delay)
                continue
            # 確認している間に投稿された場合(対象外のまま差し替えられないのは、回答がある場合)
            if stored.message_id or stored.voided:
                return None
            if is_new:
                logger.info("Daily quiz (%s): chose %s", quiz_date, stored.quiz.model)
            return stored.quiz
        return None

    async def post_daily_quiz(
        self, channel: discord.abc.Messageable, quiz_date: str, quiz: QuizData
    ) -> None:
        """get_daily_quiz で選んだクイズを投稿する。失敗したら、少し待って再試行する。

        例外は出さない。すべて失敗しても、あとで catch_up が再試行する。
        """
        async with self._post_lock:
            if quiz_date in self._sent:
                return
            try:
                number = await asyncio.to_thread(_quiz_number, quiz_date)
            except Exception:
                # 番号が分からなくても、クイズは出す。
                logger.exception("Failed to count the quizzes")
                number = None
            for delay in [*SEND_RETRY_DELAYS, None]:
                try:
                    message = await channel.send(
                        embed=build_quiz_embed(quiz, number), view=build_quiz_view(quiz_date)
                    )
                except Exception:
                    logger.exception("Failed to post daily quiz")
                    if delay is None:
                        return
                    await asyncio.sleep(delay)
                    # エラーになっても、実際には投稿できていることがある。
                    if await self._is_posted(channel, quiz_date):
                        return
                    continue

                logger.info("Daily quiz (%s) was posted", quiz_date)
                self._sent[quiz_date] = message.id
                try:
                    await asyncio.to_thread(_mark_posted, quiz_date, message.id)
                except Exception:
                    # 投稿は成功しているので送り直さない。記録は catch_up が直す。
                    logger.exception("Failed to record the posted quiz")
                return

    @tasks.loop(minutes=10)
    async def catch_up(self):
        """その日のクイズが未投稿なら投稿する(送信の失敗や、7時にBotが止まっていた場合の備え)。

        普段は朝の投稿に続けて出すので、ここでは投稿済みと確認するだけになる。
        """
        now = now_jst()
        if now.date() < FIRST_QUIZ_DATE or now.time() < CATCH_UP_TIME:
            return
        if self.morning_in_progress and now.time() < CATCH_UP_FORCE_TIME:
            return
        try:
            quiz_date = now.date().isoformat()
            channel = self.bot.get_channel(CHANNEL_ID) or await self.bot.fetch_channel(CHANNEL_ID)
            quiz = await self.get_daily_quiz(channel, quiz_date)
            if quiz is not None:
                logger.warning("Daily quiz (%s) was not posted yet; posting it now", quiz_date)
                await self.post_daily_quiz(channel, quiz_date, quiz)
        except Exception:
            # ここで捕まえないとループが止まり、以降の再試行がされなくなる。
            logger.exception("Failed to catch up on the daily quiz")

    @tasks.loop(hours=1)
    async def fill_stock(self):
        """作り置きが STOCK_TARGET 問になるまで問題を作る(1時間ごとに確認する)。

        余裕があるうちは、STOCK_INTERVAL_HOURS 時間ごとに、上位モデルだけで利用回数を節約しながら
        1問ずつ作る。少なくなったら、1時間ごとに軽量モデルも使って続けて作る。
        朝の投稿で雑学を作る時間と重ならないように、6〜7時台は始めない。
        ユーザーが投稿した問題が残っている間は、Geminiでは作らない。
        """
        hour = now_jst().hour
        if hour in (6, 7):
            return
        try:
            while (
                count := await asyncio.to_thread(_count_waiting, quiz_db.STOCK_PREFIX)
            ) < STOCK_TARGET:
                is_low = count < STOCK_LOW
                if not is_low and hour % STOCK_INTERVAL_HOURS:
                    return
                user_count = await asyncio.to_thread(_count_waiting, quiz_db.USER_PREFIX)
                if user_count:
                    logger.info("Quiz stock: paused (%d user quizzes waiting)", user_count)
                    return
                stock_id = f"{quiz_db.STOCK_PREFIX}{now_jst():%Y%m%d%H%M%S%f}"
                quiz = await self.prepare_quiz(
                    stock_id,
                    models=STOCK_MODELS if is_low else PREFERRED_MODELS,
                    timeout=180,
                    save_quota=not is_low,
                )
                result = "added 1 quiz" if quiz else "failed to add a quiz"
                logger.info("Quiz stock: %s (before: %d/%d)", result, count, STOCK_TARGET)
                if quiz is None or count + 1 >= STOCK_LOW:
                    return
        except Exception:
            # ここで捕まえないとループが止まり、以降の再挑戦がされなくなる。
            logger.exception("Failed to fill the quiz stock")

    @tasks.loop(time=REVEAL_TIMES)
    async def reveal(self):
        """その日のクイズの問題・正解・解説・正答率を投稿する(答え合わせ)。

        クイズの投稿が消えて回答できなくなってから出す。クイズが遅れて投稿された日は、
        消えるまで待つ。その日のうちに消えなければ出さない。
        """
        now = now_jst()
        quiz_date = now.date().isoformat()
        if quiz_date in self._revealed:
            return
        try:
            stored, accuracy, number = await asyncio.to_thread(_load_reveal, quiz_date)
            if stored is None or stored.voided:
                # 出題しなかった日と、集計対象外にした問題は出さない。
                self._revealed.add(quiz_date)
                return
            # 投稿の記録がなければ、未投稿か、投稿した時刻が分からないので出さない。
            # (記録は catch_up が直す。クイズの投稿は消えているので、履歴からは探せない)
            message_id = stored.message_id or self._sent.get(quiz_date)
            if message_id is None:
                return
            if now < discord.utils.snowflake_time(int(message_id)) + QUIZ_LIFETIME:
                return
            channel = self.bot.get_channel(CHANNEL_ID) or await self.bot.fetch_channel(CHANNEL_ID)
            # 再起動の前に投稿していないかを確認する。
            if await is_posted_today(
                self.bot,
                CHANNEL_ID,
                now,
                lambda embed: (embed.title or "").startswith(REVEAL_TITLE),
                since=REVEAL_TIMES[0],
            ):
                self._revealed.add(quiz_date)
                return
            await channel.send(embeds=build_reveal_embeds(stored.quiz, accuracy, number))
            self._revealed.add(quiz_date)
            logger.info("Quiz answer (%s) was posted", quiz_date)
            # その日の回答も締め切ったので、続けて今日までの成績のランキングを出す。
            # 投稿の形式が違い、一緒には送れない。失敗しても、答え合わせは出し直さない。
            # 月の最終日は、代わりに cogs.quiz_monthly がその月のランキングを出す。
            if is_last_day_of_month(now.date()):
                return
            if embeds := await ranking_embeds(now.date()):
                await send_mention_post(channel, embeds)
        except Exception:
            # ここで捕まえないとループが止まる。次の時刻に再試行する。
            logger.exception("Failed to post the quiz answer")

    @catch_up.before_loop
    @fill_stock.before_loop
    @reveal.before_loop
    async def before_loops(self):
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="quizadd",
        description="クイズの問題を投稿します。2つのフォームに入力するだけで作れます。",
    )
    async def quizadd(self, interaction: discord.Interaction):
        # コマンドのIDを使うので、保存をやり直しても同じ投稿だと分かる。
        async def save(quiz: QuizData) -> int | None:
            return await asyncio.to_thread(_add_user_quiz, interaction.id, quiz)

        await QuizSubmission(save).start(interaction)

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

    @app_commands.command(
        name="quizranking",
        description="オールタイムカルチャー人間ランキング(クイズの通算正解数の上位10人)を表示します。",
    )
    async def quizranking(self, interaction: discord.Interaction):
        # DBを読むだけですぐ終わるので、受付(defer)はせずに返す。
        # 読み込めなかったときは、本人にだけ伝える。
        embeds = await ranking_embeds(now_jst().date())
        if not embeds:
            await interaction.response.send_message(
                ":warning: ランキングを読み込めませんでした。少し待ってからもう一度試してください。",
                ephemeral=True,
            )
            return
        await respond_mention_post(interaction, embeds)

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

    async def _send(
        self,
        channel: discord.abc.Messageable,
        quiz_date: str,
        quiz: QuizData,
        waiting_id: str | None,
    ) -> None:
        """クイズを投稿する。失敗したら、みんなの投稿(waiting_id がある問題)は出題待ちに戻す。"""
        try:
            await self.quiz.send_quiz(channel, quiz_date, quiz)
        except Exception as e:
            if waiting_id and await self._was_not_posted(channel, quiz_date, e):
                await asyncio.to_thread(_release, quiz_date, waiting_id)
            raise

    async def _was_not_posted(
        self, channel: discord.abc.Messageable, quiz_date: str, error: Exception
    ) -> bool:
        """投稿できていないと確実に分かる場合だけTrueを返す。

        投稿できていた問題を出題待ちに戻すと、そのボタンが使えなくなるため。
        """
        if isinstance(error, (discord.Forbidden, discord.NotFound)):
            return True
        try:
            return await self.quiz._find_posted(channel, quiz_date) is None
        except Exception:
            logger.exception("Failed to look for the posted quiz")
            return False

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
        # 本番と同じく、ユーザーが投稿した問題を優先する。
        claimed = await asyncio.to_thread(_claim_user_quiz, quiz_date)
        if claimed:
            quiz, waiting_id = claimed
        else:
            quiz, waiting_id = await self.quiz.prepare_quiz(quiz_date), None
        if quiz is None:
            result = (
                ":warning: 今回は問題を用意できませんでした。(確認で不合格になったか、Geminiの"
                "利用上限・混雑、Wikipediaの障害などが原因です。詳しくはログを確認してください)\n"
                "本番では、みんなの投稿・作り置き・予備の問題から出すので、休みにはなりません。"
            )
        else:
            await self._send(interaction.channel, quiz_date, quiz, waiting_id)
            result = "クイズを投稿しました。"
        await interaction.followup.send(result, ephemeral=True)


async def setup(bot: commands.Bot):
    guild = discord.Object(id=GUILD_ID)
    quiz = Quiz(bot)
    await bot.add_cog(quiz, guilds=[guild])
    if not is_production():
        await bot.add_cog(QuizTest(quiz), guilds=[guild])
