"""クイズの月間まとめの集計と、参加者ごとの寸評の生成。

数字はすべてここで計算し、AIには寸評の文章だけを書かせる(成績を間違えて書かれないように)。
"""

import json
import random
import statistics
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime
from itertools import combinations
from typing import NamedTuple

import discord

from libs import claude, gemini, quiz_db
from libs.quiz import USER_QUIZ_LABEL

# この数以上に答えた人だけを、寸評と(皆勤賞以外の)称号の対象にする。
MIN_ANSWERS = 10
# 正解率がこの値以下なら「難問」、この値以上なら「みんなが解けた問題」とみなす。
HARD_RATE = 0.25
EASY_RATE = 0.6
MAX_COMMENT_CHARS = 120

# 1か月ではほとんどのジャンルが1問ずつしか出ないので、傾向を見るために大きな分野にまとめる。
# ここにないジャンルは OTHER_FIELD に入れる。
OTHER_FIELD = "文学・歴史・教養"
FIELDS = {
    "理系": [
        "物理", "化学", "生物", "宇宙", "数学", "論理パズル", "動物", "植物", "人体・医学",
        "IT・プログラミング", "発明・テクノロジー", "乗り物",
    ],
    "映画・ドラマ": ["邦画", "洋画", "テレビドラマ", "特撮"],
    "漫画・アニメ・ゲーム": ["漫画", "アニメ", "ゲーム"],
    "音楽": ["邦楽", "洋楽", "クラシック音楽"],
    "暮らし・スポーツ": ["スポーツ", "料理・食文化", "一般常識"],
    "メンバーの投稿": [USER_QUIZ_LABEL],
}  # fmt: skip

COMMENT_PROMPT = """\
ゲーム仲間が集まるDiscordサーバーで、毎朝1問の4択クイズを出しています。\
1か月のまとめに載せる、参加者ごとの寸評を日本語で書いてください。
成績表を見た友だちが、本人に気軽に声をかけるような、普通の言葉のコメントにします。

<書き方>
- 1人1文か2文、合わせて20〜50文字。ゲーム仲間とのチャットのような、少しくだけた話し言葉で\
書きます。「〜ですね」「〜でした」ばかりにせず、「〜してる」「〜なのに」「〜だった」なども使います。
- 先生の講評のように評価しません。「すごい」「さすが」「意外」などの感想の言葉は、\
全員分を合わせてそれぞれ1回までにして、事実だけで伝わるように書きます。
- その人のデータで目立つことを1つか2つ選び、何がすごいか、何が意外かをそのまま伝えます。\
面白さは言い回しではなく、難問は当てたのにみんなが解けた問題を間違えた、といった事実で出します。
- 例え話・比喩・決めゼリフ・キャッチコピー・体言止めは使いません。\
評論や実況、小説のような気取った言い方や、大げさな言い方もしません。
- データの項目名をそのまま並べず、自然な言葉に言い換えます(例: 「みんなが解けたのに間違えた問題」\
→「みんなが正解した哲学は外す」)。
- 全員を同じ文の形にしません。目立つことが似ている人には、別の点を選びます。
- 成績が振るわない人にも、正解できた分野や毎日の参加など、良かったところに触れます。\
けなしたり、残念がったり、上から励ましたりはしません。
- 渡したデータから言えることだけを書きます。職業・性格・趣味などの事実は作りません。\
回答が2問以下の分野は、得意・苦手と言い切りません。
- 成績の数字は別に表示するので、文章には数字を書きません。IDや本人への呼びかけも書きません。
</書き方>

全体の正解率は{accuracy:.0%}、出題から回答までの時間の中央値は{minutes}分です。
<データ>
{players}
</データ>
"""

COMMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "comments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "comment": {"type": "string"}},
                "required": ["id", "comment"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["comments"],
    "additionalProperties": False,
}


class QuizResult(NamedTuple):
    day: date
    genre: str
    question: str
    choices: list[str]
    correct: int
    answered: int  # 回答した人数
    correct_count: int  # 正解した人数
    trap: tuple[int, int] | None  # 一番選ばれた間違いの (選択肢, 人数)

    @property
    def rate(self) -> float:
        return self.correct_count / self.answered


class Player(NamedTuple):
    user_id: int
    correct: int
    answered: int
    streak: int  # 回答した問題での、最長の連続正解
    minutes: float | None  # 出題から回答までの分(中央値)
    fields: dict[str, tuple[int, int]]  # 分野ごとの (正解, 回答)
    hard_genres: list[str]  # 正解した難問のジャンル
    missed_easy_genres: list[str]  # みんなが解けたのに間違えた問題のジャンル


class Award(NamedTuple):
    title: str
    user_ids: list[int]
    detail: str


class Summary(NamedTuple):
    month: date  # その月の1日
    total: int  # 出題した問題の数
    results: list[QuizResult]  # 回答のあった問題(正解率の低い順)
    players: list[Player]  # 成績の良い順
    ranking: list[quiz_db.RankEntry]
    awards: list[Award]

    @property
    def answers(self) -> int:
        return sum(player.answered for player in self.players)

    @property
    def accuracy(self) -> float:
        return sum(player.correct for player in self.players) / self.answers

    @property
    def regulars(self) -> list[Player]:
        return [player for player in self.players if player.answered >= MIN_ANSWERS]


def field_of(genre: str) -> str:
    genre = genre.removesuffix("(マニアック)")
    return next((name for name, genres in FIELDS.items() if genre in genres), OTHER_FIELD)


def _minutes(answer: quiz_db.AnswerRecord, message_id: str | None) -> float | None:
    if message_id is None:
        return None
    answered_at = datetime.fromisoformat(answer.answered_at).replace(tzinfo=UTC)
    posted_at = discord.utils.snowflake_time(int(message_id))
    return max((answered_at - posted_at).total_seconds() / 60, 0)


def _longest_streak(answers: list[quiz_db.AnswerRecord]) -> int:
    longest = current = 0
    for answer in answers:
        current = current + 1 if answer.is_correct else 0
        longest = max(longest, current)
    return longest


def _result(record: quiz_db.QuizRecord, answers: list[quiz_db.AnswerRecord]) -> QuizResult:
    wrong = Counter(answer.choice for answer in answers if not answer.is_correct)
    return QuizResult(
        date.fromisoformat(record.quiz_date),
        record.genre,
        record.question,
        record.choices,
        record.correct,
        len(answers),
        sum(answer.is_correct for answer in answers),
        wrong.most_common(1)[0] if wrong else None,
    )


def _player(
    user_id: int,
    answers: list[quiz_db.AnswerRecord],
    results: dict[str, QuizResult],
    message_ids: dict[str, str | None],
) -> Player:
    fields: dict[str, tuple[int, int]] = {}
    hard, missed_easy, minutes = [], [], []
    for answer in answers:
        result = results[answer.quiz_date]
        field = field_of(result.genre)
        correct, count = fields.get(field, (0, 0))
        fields[field] = (correct + answer.is_correct, count + 1)
        if answer.is_correct and result.rate <= HARD_RATE:
            hard.append(result.genre)
        if not answer.is_correct and result.rate >= EASY_RATE:
            missed_easy.append(result.genre)
        minute = _minutes(answer, message_ids[answer.quiz_date])
        if minute is not None:
            minutes.append(minute)
    return Player(
        user_id,
        sum(answer.is_correct for answer in answers),
        len(answers),
        _longest_streak(answers),
        statistics.median(minutes) if minutes else None,
        fields,
        hard,
        missed_easy,
    )


def _similar_pair(
    players: list[Player], by_user: dict[int, list[quiz_db.AnswerRecord]]
) -> Award | None:
    """同じ選択肢を選んだ割合が一番高い2人。両方が答えた問題が少ない組は比べない。"""
    choices = {
        player.user_id: {answer.quiz_date: answer.choice for answer in by_user[player.user_id]}
        for player in players
    }
    best = None
    for a, b in combinations(choices, 2):
        common = choices[a].keys() & choices[b].keys()
        if len(common) < MIN_ANSWERS:
            continue
        same = sum(choices[a][day] == choices[b][day] for day in common)
        candidate = (same / len(common), same, len(common), [a, b])
        if best is None or candidate[:2] > best[:2]:
            best = candidate
    if best is None or not best[1]:
        return None
    return Award("👯 シンクロ賞", best[3], f"2人とも答えた{best[2]}問中{best[1]}問で同じ選択肢")


def _awards(
    total: int, players: list[Player], by_user: dict[int, list[quiz_db.AnswerRecord]]
) -> list[Award]:
    regulars = [player for player in players if player.answered >= MIN_ANSWERS]
    awards = []
    if everyday := [player.user_id for player in regulars if player.answered == total]:
        awards.append(Award("📆 皆勤賞", everyday, f"{total}問すべてに回答"))
    if timed := [player for player in regulars if player.minutes is not None]:
        fastest = min(timed, key=lambda player: player.minutes)
        detail = f"出題から約{fastest.minutes:.0f}分で回答(中央値)"
        awards.append(Award("⚡ 早押し賞", [fastest.user_id], detail))
    if hard := max((len(player.hard_genres) for player in regulars), default=0):
        winners = [player.user_id for player in regulars if len(player.hard_genres) == hard]
        detail = f"正解率{HARD_RATE:.0%}以下の難問を{hard}問正解"
        awards.append(Award("🐺 一匹狼賞", winners, detail))
    if (streak := max((player.streak for player in regulars), default=0)) >= 2:
        winners = [player.user_id for player in regulars if player.streak == streak]
        awards.append(Award("🔥 連続正解賞", winners, f"回答した問題で{streak}問連続正解"))
    if pair := _similar_pair(regulars, by_user):
        awards.append(pair)
    return awards


def summarize(
    month: date,
    quizzes: list[quiz_db.QuizRecord],
    answers: list[quiz_db.AnswerRecord],
    ranking: list[quiz_db.RankEntry],
) -> Summary | None:
    """1か月の成績をまとめる。回答が1つもなければNone。answers は出題日順に並んでいること。"""
    if not answers:
        return None
    by_quiz: dict[str, list[quiz_db.AnswerRecord]] = {}
    by_user: dict[int, list[quiz_db.AnswerRecord]] = {}
    for answer in answers:
        by_quiz.setdefault(answer.quiz_date, []).append(answer)
        by_user.setdefault(answer.user_id, []).append(answer)
    results = {
        record.quiz_date: _result(record, by_quiz[record.quiz_date])
        for record in quizzes
        if record.quiz_date in by_quiz
    }
    message_ids = {record.quiz_date: record.message_id for record in quizzes}
    players = [
        _player(user_id, user_answers, results, message_ids)
        for user_id, user_answers in by_user.items()
    ]
    players.sort(key=lambda player: (-player.correct, -player.answered, player.user_id))
    return Summary(
        month,
        len(quizzes),
        sorted(results.values(), key=lambda result: (result.rate, -result.answered, result.day)),
        players,
        ranking,
        _awards(len(quizzes), players, by_user),
    )


def _player_id(index: int) -> str:
    return f"P{index + 1}"


def build_comment_prompt(summary: Summary, players: Sequence[Player]) -> str:
    """寸評を頼む文章。名前やDiscordのIDは渡さず、並び順で付けた番号だけを渡す。"""
    data = [
        {
            "id": _player_id(i),
            "正解": player.correct,
            "回答": player.answered,
            "分野ごとの正解/回答": {
                field: f"{correct}/{count}" for field, (correct, count) in player.fields.items()
            },
            "正解した難問のジャンル": player.hard_genres,
            "みんなが解けたのに間違えた問題のジャンル": player.missed_easy_genres,
            "最長の連続正解": player.streak,
            "出題から回答までの分(中央値)": player.minutes and round(player.minutes),
        }
        for i, player in enumerate(players)
    ]
    minutes = [player.minutes for player in players if player.minutes is not None]
    return COMMENT_PROMPT.format(
        accuracy=summary.accuracy,
        minutes=round(statistics.median(minutes)) if minutes else "不明",
        players=json.dumps(data, ensure_ascii=False, indent=1),
    )


def _comment_parser(players: Sequence[Player]):
    def parse(text: str) -> dict[int, str]:
        # 途中に改行があると表示が崩れるので、1行にする。
        comments = {
            item["id"]: " ".join(item["comment"].split()) for item in json.loads(text)["comments"]
        }
        expected = {_player_id(i): player.user_id for i, player in enumerate(players)}
        if comments.keys() != expected.keys():
            raise ValueError("寸評の対象者が合っていません")
        if not all(0 < len(comment) <= MAX_COMMENT_CHARS for comment in comments.values()):
            raise ValueError("寸評が空か、長すぎます")
        return {user_id: comments[key] for key, user_id in expected.items()}

    return parse


async def write_comments(
    summary: Summary, *, gemini_models: Sequence[str] | None = None
) -> tuple[dict[int, str], str]:
    """寸評を書き、({ユーザーID: 寸評}, モデル名) を返す。失敗したら例外を出す。

    gemini_models を渡せばGeminiで、渡さなければClaudeで書く。
    """
    # 成績順のままだと、順位を意識した書き方になりやすいので混ぜる。
    players = random.sample(summary.regulars, len(summary.regulars))
    prompt = build_comment_prompt(summary, players)
    parse = _comment_parser(players)
    if gemini_models is None:
        return await claude.generate(prompt, parse, json_schema=COMMENT_SCHEMA)
    return await gemini.generate(prompt, parse, json_schema=COMMENT_SCHEMA, models=gemini_models)
