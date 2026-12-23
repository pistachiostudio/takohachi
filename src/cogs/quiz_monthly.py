import asyncio
import logging
from datetime import date, datetime, time, timedelta

import discord
from discord.ext import commands, tasks

from cogs.quiz import FIRST_QUIZ_DATE, QUIZ_LIFETIME, REVEAL_TIMES, is_production
from cogs.wt_task import CHANNEL_ID
from libs import claude, quiz_db
from libs.gemini import PREFERRED_MODELS, STOCK_MODELS
from libs.morning import is_message_posted_today
from libs.quiz_monthly import Summary, summarize, write_comments
from libs.utils import JST, is_last_day_of_month, now_jst
from settings import GUILD_ID
from views.mention_post import has_title, send_mention_post
from views.quiz_monthly import build_monthly_embeds, monthly_title

logger = logging.getLogger(__name__)

# 寸評を作る時刻(月の最終日)。その日のクイズの投稿が消えて回答が締め切られる19:20ごろから、
# まとめを投稿する20時までに作る。作れたら、残りの時刻には何もしない。
COMMENT_TIMES = [time(19, minute, tzinfo=JST) for minute in (25, 35, 45, 55)]
# Claudeの失敗が一時的なものなら、この時刻まではClaudeだけで試し直す。過ぎたらGeminiも使う。
GEMINI_TIME = time(19, 35)
# この時刻からは、Geminiの軽量モデルも使う。
LAST_CHANCE_TIME = time(19, 45)
# まとめを投稿する時刻。月の最終日は、答え合わせ(REVEAL_TIMES)のすぐあとに出す。
# 出せなければ、翌日(1日)に再試行する。最終日の深夜に出したクイズも、1日の13時には締め切られる。
POST_TIMES = [
    *[at.replace(second=30) for at in REVEAL_TIMES],
    *[time(hour, tzinfo=JST) for hour in range(14)],
]


def _month_key(month: date) -> str:
    return f"{month:%Y-%m}"


def _load_summary(month: date) -> Summary | None:
    """month(その月の1日)の成績。回答がなければNone。"""
    next_month = (month + timedelta(days=31)).replace(day=1)
    first = max(month, FIRST_QUIZ_DATE).isoformat()
    last = (next_month - timedelta(days=1)).isoformat()
    with quiz_db.connect() as conn:
        quizzes, answers = quiz_db.get_period(conn, first, last)
        _, ranking = quiz_db.get_ranking(conn, first, last)
    return summarize(month, quizzes, answers, ranking)


def _is_closed(day: date, now: datetime) -> bool:
    """day のクイズの回答が締め切られたか。まとめに答えを載せてもよいかの確認に使う。"""
    with quiz_db.connect() as conn:
        stored = quiz_db.get_quiz(conn, day.isoformat())
    if stored is None or stored.message_id is None:
        return True
    return now >= discord.utils.snowflake_time(int(stored.message_id)) + QUIZ_LIFETIME


def _load_monthly(month: date) -> quiz_db.Monthly:
    with quiz_db.connect() as conn:
        return quiz_db.get_monthly(conn, _month_key(month))


def _save_comments(month: date, comments: dict[int, str], model: str) -> None:
    with quiz_db.connect() as conn:
        quiz_db.save_monthly_comments(conn, _month_key(month), comments, model)


def _mark_posted(month: date, message_id: int) -> None:
    with quiz_db.connect() as conn:
        quiz_db.mark_monthly_posted(conn, _month_key(month), message_id)


async def _write_comments(summary: Summary, now: time) -> tuple[dict[int, str], str] | None:
    """寸評をClaudeで書く。だめならGeminiで書く。あとの時刻に試し直すならNone。"""
    try:
        return await write_comments(summary)
    except Exception as e:
        logger.warning("Monthly quiz: Claude failed: %s: %s", type(e).__name__, e)
        # APIキーがない場合などは、待っても直らないので、すぐにGeminiを使う。
        if claude.is_temporary(e) and now < GEMINI_TIME:
            return None
    models = STOCK_MODELS if now >= LAST_CHANCE_TIME else PREFERRED_MODELS
    try:
        return await write_comments(summary, gemini_models=models)
    except Exception as e:
        logger.warning("Monthly quiz: Gemini failed: %s: %s", type(e).__name__, e)
        return None


class QuizMonthly(commands.Cog):
    """月の最終日の20時に、その月のクイズのまとめを投稿する(本番だけ)。"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # 投稿した(または、しないと決めた)月。DBへの記録に失敗しても、二重に投稿しない。
        self._done: set[date] = set()

    async def cog_load(self):
        if is_production():
            self.prepare_comments.start()
            self.post_summary.start()

    async def cog_unload(self):
        self.prepare_comments.cancel()
        self.post_summary.cancel()

    @tasks.loop(time=COMMENT_TIMES)
    async def prepare_comments(self):
        """月の最終日に、その月の寸評を作って保存する(再起動しても作り直さずに済むように)。"""
        # 予定の時刻のわずかに前に呼ばれても、その時刻の処理と判定できるようにする。
        now = now_jst() + timedelta(seconds=30)
        if not is_last_day_of_month(now.date()):
            return
        month = now.date().replace(day=1)
        try:
            if (await asyncio.to_thread(_load_monthly, month)).comments:
                return
            summary = await asyncio.to_thread(_load_summary, month)
            if summary is None or not summary.regulars:
                return
            result = await _write_comments(summary, now.time())
            if result is None:
                return
            await asyncio.to_thread(_save_comments, month, *result)
            logger.info("Monthly quiz: %s wrote %d comments", result[1], len(result[0]))
        except Exception:
            # ここで捕まえないとループが止まる。次の時刻に再試行する。
            logger.exception("Failed to prepare the monthly quiz comments")

    @tasks.loop(time=POST_TIMES)
    async def post_summary(self):
        """答え合わせのあとに、その月のまとめを投稿する。寸評がなくても、数字だけで投稿する。"""
        # 0時ちょうどのわずかに前に呼ばれても、1日と判定できるようにする。
        now = now_jst() + timedelta(seconds=30)
        last_day = now.date() - timedelta(days=1) if now.day == 1 else now.date()
        if not is_last_day_of_month(last_day):
            return
        month = last_day.replace(day=1)
        if month in self._done:
            return
        try:
            if now.date() == last_day:
                # 答え合わせより先に出さない。まだなら、次の時刻に試し直す。
                if not self.bot.get_cog("Quiz").is_revealed(last_day):
                    return
            elif not await asyncio.to_thread(_is_closed, last_day, now):
                return
            monthly = await asyncio.to_thread(_load_monthly, month)
            summary = await asyncio.to_thread(_load_summary, month)
            if monthly.message_id or summary is None:
                self._done.add(month)
                return
            channel = self.bot.get_channel(CHANNEL_ID) or await self.bot.fetch_channel(CHANNEL_ID)
            # エラーになっても実際には投稿できていた場合や、記録の前に再起動した場合に備える。
            title = monthly_title(month.month)
            if await is_message_posted_today(
                self.bot,
                CHANNEL_ID,
                datetime.combine(last_day, REVEAL_TIMES[0]),
                lambda message: has_title(message, title),
                since=REVEAL_TIMES[0].replace(tzinfo=None),
            ):
                self._done.add(month)
                return
            message = await send_mention_post(
                channel, build_monthly_embeds(summary, monthly.comments, monthly.model)
            )
            self._done.add(month)
            logger.info("Monthly quiz summary (%s) was posted", _month_key(month))
            await asyncio.to_thread(_mark_posted, month, message.id)
        except Exception:
            # ここで捕まえないとループが止まる。未投稿なら、次の時刻に再試行する。
            logger.exception("Failed to post the monthly quiz summary")

    @prepare_comments.before_loop
    @post_summary.before_loop
    async def before_loops(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(QuizMonthly(bot), guilds=[discord.Object(id=GUILD_ID)])
