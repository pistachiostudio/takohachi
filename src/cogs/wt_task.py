import asyncio
import logging
import random
from datetime import date, datetime
from typing import TYPE_CHECKING

import discord
from discord.ext import commands, tasks

from libs.morning import MORNING_TIMES, is_posted_today
from libs.quiz import USER_QUIZ_DIFFICULTY
from libs.trivia import format_trivia_section, get_trivia
from libs.utils import get_stock_price, get_weather, get_what_today, now_jst

if TYPE_CHECKING:
    from cogs.quiz import Quiz

logger = logging.getLogger(__name__)

CHANNEL_ID = 762575939623452682
# 天気を出す地域。citycode一覧 "https://weather.tsukumijima.net/primary_area.xml"
WEATHER_CITY_CODES = ["130010", "060010"]  # 東京, 山形
GOOD_MORNINGS = ["おざし。", "おざす。", "お。", "おはようございます。"]
# (ticker_symbol, 表示名, 単位, アイコン)
MARKET_DATA = [
    ("USDJPY=X", "USD/JPY", "円", ":moneybag:"),
    ("^N225", "日経225", "円", ":flag_jp:"),
    ("^GSPC", "S&P500", "pt", ":flag_us:"),
    ("^IXIC", "NASDAQ", "pt", ":flag_us:"),
    ("3399.T", "丸千代山岡家", "円", ":ramen:"),
    ("9023.T", "東京地下鉄", "円", ":metro:"),
]


def morning_title(day: date) -> str:
    """朝の投稿の見出しのうち、あいさつの後ろの部分。投稿済みかの確認にも使う。"""
    return f"{day.month}月{day.day}日 朝の7時です。"


async def market_text() -> str:
    lines = []
    for ticker, name, unit, icon in MARKET_DATA:
        try:
            day_before_ratio, stock_today = await asyncio.to_thread(get_stock_price, ticker)
            lines.append(
                f"- {icon} **{name}:** {round(stock_today, 1):,}{unit} ({day_before_ratio})"
            )
        except Exception:
            logger.exception("Failed to get stock price for ticker: %s", ticker)
            lines.append(f"- {icon} **{name}:** データ取得失敗")
        # APIリクエスト制限回避のために遅延を入れる
        await asyncio.sleep(0.5)
    return "\n".join(lines) + "\n※()内は前日比。"


class WTTasks(commands.Cog):
    # 最後に朝の処理を始めた(または投稿済みと確認した)日。同じ日に2回は処理しない。
    _handled_date: date | None = None

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.printer.start()

    def cog_unload(self):
        self.printer.cancel()

    @tasks.loop(time=MORNING_TIMES)
    async def printer(self):
        today = now_jst()
        if self._handled_date == today.date():
            return

        # 朝の投稿より先に、クイズだけが投稿されないようにする(cogs.quiz の catch_up)。
        # 投稿済みかを確認している間も、クイズを待たせる。
        quiz_cog = self.bot.get_cog("Quiz")
        if quiz_cog is None:
            await self._post_once(today, None)
            return
        quiz_cog.morning_in_progress = True
        try:
            await self._post_once(today, quiz_cog)
        finally:
            quiz_cog.morning_in_progress = False

    async def _post_once(self, today: datetime, quiz_cog: "Quiz | None"):
        """今日の朝の投稿がまだなら投稿する。"""
        title = morning_title(today)
        is_posted = await is_posted_today(
            self.bot, CHANNEL_ID, today, lambda embed: (embed.title or "").endswith(title)
        )
        self._handled_date = today.date()
        if not is_posted:
            await self._post(today, quiz_cog)

    async def _post(self, today: datetime, quiz_cog: "Quiz | None"):
        """朝の投稿をして、続けてクイズを投稿する。"""
        channel = self.bot.get_channel(CHANNEL_ID)
        # 朝の投稿のあとすぐに出せるよう、クイズは先に作り置きから選んでおく。
        quiz_date = today.date().isoformat()
        quiz = await quiz_cog.get_daily_quiz(channel, quiz_date) if quiz_cog else None

        try:
            what_today = await asyncio.to_thread(get_what_today, today.month, today.day)
            weathers = [await asyncio.to_thread(get_weather, code) for code in WEATHER_CITY_CODES]
            # Geminiで雑学を生成し、Gemini Decisionで検証して取得。
            # 雑学でクイズの答えが分からないように、クイズの問題と正解も渡す。ただし、自由に
            # 書けるユーザーの投稿は、Geminiへの指示として扱われないように渡さない。
            quiz_text = None
            if quiz and quiz.difficulty != USER_QUIZ_DIFFICULTY:
                quiz_text = f"{quiz.question}(正解: {quiz.choices[quiz.correct]})"
            trivia_section = format_trivia_section(await get_trivia(quiz_text))

            embed = discord.Embed(
                color=discord.Color(0x00FF00),
                title=random.choice(GOOD_MORNINGS) + morning_title(today),
                description=(
                    f"### 💡 今日はなんの日？\n{what_today}\n\n"
                    f"### 📚 今日の雑学\n{trivia_section}\n\n"
                    f"### 💹 相場\n{await market_text()}\n\n"
                    f"### ⛅ 今日の天気\n" + "\n".join(weathers)
                ),
            )
            await channel.send(embed=embed)
        except Exception:
            # discord.HTTPExceptionなどtasks.loopの自動リトライ対象外の例外が
            # ここで発生するとループ自体が停止し、二度と朝の投稿が行われなく
            # なるため、ここで捕まえて次回ループを継続させる。
            logger.exception("Failed to post morning summary")

        # 必ず朝の投稿の送信が終わってから、間に別の処理をはさまずにクイズを送る。
        # 朝の投稿に失敗した日もクイズは出す。
        if quiz is not None:
            await quiz_cog.post_daily_quiz(channel, quiz_date, quiz)

    # デプロイ後Botが完全に起動してからタスクを回す
    @printer.before_loop
    async def before_printer(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(WTTasks(bot))
