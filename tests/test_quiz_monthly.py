import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import discord
import httpx2
import pytest

from cogs import quiz_monthly as cog_module
from cogs.quiz import QUIZ_LIFETIME, REVEAL_TIMES
from cogs.quiz_monthly import COMMENT_TIMES, POST_TIMES, QuizMonthly, _load_summary
from libs import claude, quiz_db, quiz_monthly
from libs.gemini import PREFERRED_MODELS, STOCK_MODELS
from libs.quiz import GENRES, USER_QUIZ_LABEL, Quiz
from libs.quiz_monthly import FIELDS, MIN_ANSWERS, build_comment_prompt, field_of
from libs.utils import JST
from views.mention_post import MAX_TEXT, build_mention_view, embed_text
from views.quiz_monthly import build_monthly_embeds, monthly_title

MONTH = date(2027, 1, 1)
DAYS = [MONTH + timedelta(days=i) for i in range(12)]
NIGHT = datetime(2027, 1, 31, 19, 25, tzinfo=JST)
EVENING = datetime(2027, 1, 31, 20, 0, 30, tzinfo=JST)
MIDNIGHT = datetime(2027, 2, 1, 0, 0, tzinfo=JST)
# 正解は常に1番目(0)。ALICE は全問正解、BOB は最初の1問だけ間違い、CAROL は3問だけ回答
ALICE, BOB, CAROL = 111, 222, 333


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(quiz_db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def _add_quiz(day, genre="地理", answers=(), minutes=60):
    posted_at = datetime.combine(day, time(7), tzinfo=JST)
    answered_at = posted_at + timedelta(minutes=minutes)
    with quiz_db.connect() as conn:
        quiz = Quiz(genre, 5, f"問題{day.day}", ["正解", "罠", "い", "う"], 0, "解説", "m")
        quiz_db.save_quiz(conn, day.isoformat(), quiz)
        quiz_db.mark_posted(conn, day.isoformat(), discord.utils.time_snowflake(posted_at))
        for user_id, choice in answers:
            quiz_db.record_answer(conn, day.isoformat(), user_id, choice)
        with conn:
            conn.execute(
                "update quiz_answers set answered_at = ? where quiz_date = ?",
                (f"{answered_at.astimezone(UTC):%Y-%m-%d %H:%M:%S}", day.isoformat()),
            )


@pytest.fixture
def month():
    for i, day in enumerate(DAYS):
        answers = [(ALICE, 0), (BOB, 1 if i == 0 else 0)]
        if i < 3:
            answers.append((CAROL, 1))
        _add_quiz(day, answers=answers)


def _texts(embeds):
    return "\n".join(f"{embed.title}\n{embed.description}" for embed in embeds)


# --- 集計 ---


def test_every_genre_has_a_field():
    known = {genre for genres in FIELDS.values() for genre in genres}
    assert known <= {*GENRES, USER_QUIZ_LABEL}
    assert field_of("洋画(マニアック)") == "映画・ドラマ"
    assert field_of("世界史") == "文学・歴史・教養"


def test_summary_counts_only_the_month(month):
    _add_quiz(date(2026, 12, 31), answers=[(ALICE, 0)])
    _add_quiz(date(2027, 2, 1), answers=[(ALICE, 0)])

    summary = _load_summary(MONTH)

    assert (summary.total, summary.answers) == (12, 27)
    assert [(p.user_id, p.correct, p.answered) for p in summary.players] == [
        (ALICE, 12, 12),
        (BOB, 11, 12),
        (CAROL, 0, 3),
    ]
    assert [p.user_id for p in summary.regulars] == [ALICE, BOB]
    assert [entry.user_id for entry in summary.ranking] == [ALICE, BOB, CAROL]


def test_voided_quizzes_are_not_counted(month):
    with quiz_db.connect() as conn:
        quiz_db.void_quiz(conn, DAYS[0].isoformat())

    assert _load_summary(MONTH).total == 11


def test_no_answers_no_summary():
    _add_quiz(DAYS[0])

    assert _load_summary(MONTH) is None


def test_awards(month):
    awards = {award.title[2:]: award for award in _load_summary(MONTH).awards}

    assert awards["皆勤賞"].user_ids == [ALICE, BOB]
    assert awards["連続正解賞"].user_ids == [ALICE]
    assert "12問連続" in awards["連続正解賞"].detail
    assert awards["シンクロ賞"].user_ids == [ALICE, BOB]
    assert "12問中11問" in awards["シンクロ賞"].detail
    # 正解率25%以下の問題がないので、一匹狼賞はなし
    assert "一匹狼賞" not in awards


def test_lone_wolf_is_who_solved_the_hard_quizzes():
    for day in DAYS[:MIN_ANSWERS]:
        _add_quiz(day, answers=[(ALICE, 0), (1, 1), (2, 1), (3, 2)])

    summary = _load_summary(MONTH)

    [award] = [award for award in summary.awards if "一匹狼賞" in award.title]
    assert award.user_ids == [ALICE]
    assert summary.results[0].trap == (1, 2)


# --- 表示 ---


def test_embeds_show_numbers_and_comments(month):
    summary = _load_summary(MONTH)

    embeds = build_monthly_embeds(summary, {ALICE: "向かう*ところ*敵なし", BOB: "惜しい"}, "m")

    text = _texts(embeds)
    assert embeds[0].title == monthly_title(1)
    assert "出題 **12**問 ・ 参加 **3**人 ・ 回答 **27**回" in text
    assert "**1/1 地理** — 3人中1人正解" in text
    assert "3人中2人が選択" in text
    assert f"🥇 <@{ALICE}> 12問正解 / 12問回答" in text
    assert embeds[2].description == (
        f"<@{ALICE}>\n> 向かう\\*ところ\\*敵なし\n\n<@{BOB}>\n> 惜しい\n\nほかの参加者: <@{CAROL}>"
    )
    assert embeds[2].footer.text == "寸評は m が作成しています。"


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("claude-opus-5-6", "claude-opus-5.6"),
        ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
    ],
)
def test_comment_footer_shows_the_model(month, model, name):
    embeds = build_monthly_embeds(_load_summary(MONTH), {ALICE: "a"}, model)

    assert embeds[2].footer.text == f"寸評は {name} が作成しています。"


def test_no_comments_no_comment_embed(month):
    assert len(build_monthly_embeds(_load_summary(MONTH), {}, None)) == 2


def test_embeds_fit_in_one_message_with_many_players():
    users = [10**18 + i for i in range(100)]
    for day in DAYS:
        with quiz_db.connect() as conn:
            quiz = Quiz("地理", 5, "問" * 500, ["選" * 150] * 4, 0, "解", "m")
            quiz_db.save_quiz(conn, day.isoformat(), quiz)
            for user in users:
                quiz_db.record_answer(conn, day.isoformat(), user, 1)

    embeds = build_monthly_embeds(_load_summary(MONTH), dict.fromkeys(users, "あ" * 120), "m")

    assert len(embeds) == 3
    assert sum(len(embed_text(embed)) for embed in embeds) <= MAX_TEXT


# --- 寸評 ---


def test_prompt_has_no_user_ids(month):
    summary = _load_summary(MONTH)

    prompt = build_comment_prompt(summary, summary.regulars)

    assert not any(str(user_id) in prompt for user_id in (ALICE, BOB, CAROL))
    assert '"id": "P2"' in prompt
    assert "中央値は60分" in prompt


def _write(monkeypatch, comments):
    async def generate(prompt, parse, *, json_schema):
        return parse(json.dumps({"comments": comments})), "claude"

    monkeypatch.setattr(claude, "generate", generate)
    monkeypatch.setattr(quiz_monthly.random, "sample", lambda items, _: list(items)[::-1])
    return asyncio.run(quiz_monthly.write_comments(_load_summary(MONTH)))


def test_comments_go_back_to_the_right_users(month, monkeypatch):
    comments, model = _write(
        monkeypatch, [{"id": "P1", "comment": "ボブ\nです"}, {"id": "P2", "comment": "アリス"}]
    )

    assert comments == {ALICE: "アリス", BOB: "ボブ です"}
    assert model == "claude"


@pytest.mark.parametrize(
    "comments",
    [
        [{"id": "P1", "comment": "一人だけ"}],
        [{"id": "P1", "comment": "a"}, {"id": "P2", "comment": " "}],
        [{"id": "P1", "comment": "a"}, {"id": "P2", "comment": "長" * 121}],
    ],
)
def test_broken_comments_are_rejected(month, monkeypatch, comments):
    with pytest.raises(ValueError, match="寸評"):
        _write(monkeypatch, comments)


# --- Claude ---


def _claude(monkeypatch, stop_reason="end_turn"):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    message = SimpleNamespace(
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        content=[
            SimpleNamespace(type="thinking", thinking="..."),
            SimpleNamespace(type="text", text="{}"),
        ],
    )
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.messages.create = AsyncMock(return_value=message)
    monkeypatch.setattr(claude.anthropic, "AsyncAnthropic", MagicMock(return_value=client))
    return asyncio.run(claude.generate("p", json.loads, json_schema={}))


def test_claude_reads_only_the_text(monkeypatch):
    assert _claude(monkeypatch) == ({}, claude.CLAUDE_MODEL)


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "schema_enforcement_failed"])
def test_unfinished_claude_output_is_an_error(monkeypatch, reason):
    with pytest.raises(ValueError, match=reason):
        _claude(monkeypatch, reason)


def _status_error(status):
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://example.com"))
    return anthropic.APIStatusError("error", response=response, body=None)


def test_which_claude_errors_are_temporary():
    assert all(claude.is_temporary(_status_error(status)) for status in (429, 500, 529))
    assert claude.is_temporary(ValueError("broken"))
    assert not any(claude.is_temporary(_status_error(status)) for status in (400, 401, 403))
    with pytest.raises(claude.NotConfiguredError) as error:
        asyncio.run(claude.generate("p", json.loads, json_schema={}))
    assert not claude.is_temporary(error.value)


# --- 寸評の準備 ---


def _prepare(times, *results):
    """times の時刻に寸評を作る処理を実行し、write_comments に渡したモデルのリストを返す。"""
    write = AsyncMock(side_effect=results)
    cog = QuizMonthly(MagicMock())
    clock = MagicMock(side_effect=times)
    with patch.object(cog_module, "write_comments", write):
        with patch.object(cog_module, "now_jst", clock):
            for _ in times:
                asyncio.run(QuizMonthly.prepare_comments.coro(cog))
    return [call.kwargs.get("gemini_models") for call in write.await_args_list]


def _saved():
    with quiz_db.connect() as conn:
        return quiz_db.get_monthly(conn, "2027-01")


OK = ({ALICE: "a", BOB: "b"}, "model")
BUSY = _status_error(529)


def test_comments_are_written_once_by_claude(month):
    assert _prepare([NIGHT, NIGHT + timedelta(minutes=10)], OK) == [None]
    assert _saved() == quiz_db.Monthly({ALICE: "a", BOB: "b"}, "model", None)


def test_comments_are_written_only_on_the_last_day(month):
    assert _prepare([NIGHT - timedelta(days=1), MIDNIGHT]) == []


def test_busy_claude_is_retried_before_using_gemini(month):
    # 予定の時刻のわずかに前に呼ばれても、その時刻の処理をする
    times = [NIGHT, NIGHT.replace(minute=34, second=59)]

    assert _prepare(times, BUSY, BUSY, OK) == [None, None, PREFERRED_MODELS]
    assert _saved().model == "model"


def test_gemini_is_used_at_once_when_claude_is_not_available(month):
    assert _prepare([NIGHT], claude.NotConfiguredError(), OK) == [None, PREFERRED_MODELS]


def test_light_model_is_used_at_the_last_chance(month):
    last = NIGHT.replace(minute=45)

    assert _prepare([last], BUSY, RuntimeError()) == [None, STOCK_MODELS]
    assert _saved().comments == {}


def test_schedule():
    # 寸評は、朝7時のクイズが締め切られてから、まとめを投稿するまでに作る
    closed = (datetime(2027, 1, 31, 7, 3, tzinfo=JST) + QUIZ_LIFETIME).timetz()
    assert closed < COMMENT_TIMES[0]
    assert COMMENT_TIMES[-1] < POST_TIMES[0]
    # まとめは、答え合わせの30秒後に出す
    assert REVEAL_TIMES[0] == time(20, tzinfo=JST)
    assert POST_TIMES[0] == time(20, 0, 30, tzinfo=JST)


# --- 投稿 ---


def _post(times=(EVENING,), send=None, history=(), revealed=(True,)):
    async def _history(**_):
        for message in history:
            yield message

    channel = MagicMock(history=_history)
    channel.send = AsyncMock(side_effect=send or [MagicMock(id=555)])
    bot = MagicMock()
    bot.get_channel.return_value = channel
    bot.get_cog.return_value.is_revealed.side_effect = [*revealed, *[True] * len(times)]
    cog = QuizMonthly(bot)
    with patch.object(cog_module, "now_jst", MagicMock(side_effect=times)):
        for _ in times:
            asyncio.run(QuizMonthly.post_summary.coro(cog))
    return bot, channel


def test_summary_is_posted_once_with_saved_comments(month):
    _prepare([NIGHT], OK)

    _, channel = _post([EVENING, EVENING + timedelta(minutes=10), MIDNIGHT])

    [call] = channel.send.await_args_list
    assert len(call.kwargs["view"].children) == 3
    assert _saved().message_id == "555"
    # 再起動後も、記録があれば投稿しない
    assert _post()[1].send.await_count == 0
    # 投稿の記録で寸評が消えない
    assert _saved().comments == {ALICE: "a", BOB: "b"}


def test_summary_is_posted_without_comments(month):
    [call] = _post()[1].send.await_args_list

    assert len(call.kwargs["view"].children) == 2


def test_summary_is_posted_when_called_slightly_early(month):
    assert _post([MIDNIGHT - timedelta(milliseconds=5)])[1].send.await_count == 1


def test_summary_is_not_posted_on_other_days(month):
    times = [EVENING - timedelta(days=1), MIDNIGHT + timedelta(days=1)]

    assert _post(times)[1].send.await_count == 0


def test_summary_waits_for_the_answer_of_the_day(month):
    times = [EVENING, EVENING + timedelta(minutes=10)]

    assert _post(times[:1], revealed=[False])[1].send.await_count == 0
    assert _post(times, revealed=[False, True])[1].send.await_count == 1


@pytest.mark.parametrize(("posted_at", "count"), [(7, 1), (13, 0)])
def test_missed_summary_is_posted_the_next_day_after_the_quiz_is_closed(month, posted_at, count):
    """最終日のクイズがまだ回答できるなら、答えを載せたまとめは出さない。"""
    _add_quiz(EVENING.date(), answers=[(ALICE, 0)])
    with quiz_db.connect() as conn:
        message_id = discord.utils.time_snowflake(EVENING.replace(hour=posted_at))
        quiz_db.mark_posted(conn, EVENING.date().isoformat(), message_id)

    assert _post([MIDNIGHT])[1].send.await_count == count


def test_failed_post_is_retried(month):
    times = [EVENING, MIDNIGHT]

    _, channel = _post(times, send=[RuntimeError("down"), MagicMock(id=555)])

    assert channel.send.await_count == 2
    assert _saved().message_id == "555"


def test_unrecorded_post_is_found_in_the_history(month):
    view = build_mention_view([discord.Embed(title=monthly_title(1), description="a")])
    message = MagicMock(components=view.children)
    bot = MagicMock()
    message.author.id = bot.user.id

    async def history(after, **_):
        assert after == EVENING.replace(second=0)
        yield message

    bot.get_channel.return_value = MagicMock(history=history, send=AsyncMock())
    with patch.object(cog_module, "now_jst", MagicMock(return_value=MIDNIGHT)):
        asyncio.run(QuizMonthly.post_summary.coro(QuizMonthly(bot)))

    assert bot.get_channel.return_value.send.await_count == 0


def test_no_quiz_no_post():
    assert _post()[1].send.await_count == 0


@pytest.mark.parametrize(("environment", "running"), [("production", True), ("pr-1", False)])
def test_loops_run_only_in_production(monkeypatch, environment, running):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_NAME", environment)

    async def load():
        cog = QuizMonthly(MagicMock(wait_until_ready=AsyncMock()))
        await cog.cog_load()
        states = cog.prepare_comments.is_running(), cog.post_summary.is_running()
        await cog.cog_unload()
        return states

    assert asyncio.run(load()) == (running, running)
