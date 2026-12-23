"""クイズの問題と回答を保存するDB(SQLite)の処理。"""

import json
import sqlite3
from contextlib import closing
from typing import NamedTuple

from libs.quiz import USER_QUIZ_LABEL, Quiz

DB_PATH = "/data/takohachi.db"

# 出題待ちの問題は、quiz_date に出題日の代わりに次の文字で始まるIDを入れて保存し、
# 出題するときに出題日へ書き換える(出題前なので、ボタンや回答には影響しない)。
# IDの小さい順に出題するので、後ろには古い順に並ぶ値(日時やDiscordのID)を付ける。
USER_PREFIX = "user-"  # ユーザーが投稿した問題(/quizadd)
STOCK_PREFIX = "stock-"  # Geminiで作り置きした問題

# 1日1問・1人1回は、どちらもDBの主キーで保証する(同時に処理されても重複しない)。
SCHEMA = """
create table if not exists quizzes (
    quiz_date text primary key,
    genre text not null,
    difficulty integer not null,
    question text not null,
    choices text not null,
    correct integer not null,
    explanation text not null,
    model text not null,
    message_id text,
    voided integer not null default 0
);
create table if not exists quiz_answers (
    quiz_date text not null,
    user_id text not null,
    choice integer not null,
    is_correct integer not null,
    answered_at text not null default current_timestamp,
    primary key (quiz_date, user_id)
);
-- 月間まとめ(cogs.quiz_monthly)。month は 2026-12 の形。寸評は投稿の前に作って保存しておく。
create table if not exists quiz_monthly (
    month text primary key,
    comments text,
    model text,
    message_id text
);
-- 問題ごとの成績。回答から毎回計算するので、元のデータとずれない。
-- まだ誰も答えていない問題の accuracy(正答率。0〜1)は null になる。
create view if not exists quiz_results as
select
    q.quiz_date,
    q.genre,
    q.difficulty,
    q.question,
    json_extract(q.choices, '$[' || q.correct || ']') as correct_answer,
    q.explanation,
    count(a.user_id) as answer_count,
    coalesce(sum(a.is_correct), 0) as correct_count,
    avg(a.is_correct) as accuracy,
    q.voided
from quizzes q
left join quiz_answers a on a.quiz_date = q.quiz_date
group by q.quiz_date
-- 作っただけで投稿しなかった問題は除く。投稿の記録に失敗しても、回答があれば投稿済みと分かる。
having q.message_id is not null or count(a.user_id) > 0;
"""


class StoredQuiz(NamedTuple):
    quiz: Quiz
    message_id: str | None  # 投稿が完了するまではNone
    voided: bool


class AnswerResult(NamedTuple):
    stored: StoredQuiz
    is_new: bool  # 今回の回答を記録したか。すでに回答済みならFalse


def connect() -> closing[sqlite3.Connection]:
    """DBに接続する。テーブルがなければ作る。with文を抜けると接続を閉じる。"""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript(SCHEMA)
    except Exception:
        conn.close()
        raise
    return closing(conn)


def get_quiz(conn: sqlite3.Connection, quiz_date: str) -> StoredQuiz | None:
    row = conn.execute(
        "select genre, difficulty, question, choices, correct, explanation, model, "
        "message_id, voided from quizzes where quiz_date = ?",
        (quiz_date,),
    ).fetchone()
    if row is None:
        return None
    genre, difficulty, question, choices, correct, explanation, model, message_id, voided = row
    quiz = Quiz(genre, difficulty, question, json.loads(choices), correct, explanation, model)
    return StoredQuiz(quiz, message_id, bool(voided))


def save_quiz(conn: sqlite3.Connection, quiz_date: str, quiz: Quiz) -> None:
    """問題を保存する。同じ quiz_date の問題がすでにある場合は例外(sqlite3.IntegrityError)。"""
    with conn:
        _insert_quiz(conn, quiz_date, quiz)


def save_user_quiz(conn: sqlite3.Connection, quiz_id: str, quiz: Quiz) -> None:
    """投稿された問題を保存する。同じIDの問題が出題待ちなら、新しい内容に置き換える。"""
    with conn:
        conn.execute("delete from quizzes where quiz_date = ?", (quiz_id,))
        _insert_quiz(conn, quiz_id, quiz)


def _insert_quiz(conn: sqlite3.Connection, quiz_date: str, quiz: Quiz) -> None:
    conn.execute(
        "insert into quizzes (quiz_date, genre, difficulty, question, choices, correct, "
        "explanation, model) values (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            quiz_date,
            quiz.genre,
            quiz.difficulty,
            quiz.question,
            json.dumps(quiz.choices, ensure_ascii=False),
            quiz.correct,
            quiz.explanation,
            quiz.model,
        ),
    )


def count_waiting(conn: sqlite3.Connection, prefix: str) -> int:
    """IDが prefix(USER_PREFIX か STOCK_PREFIX)で始まる、出題待ちの問題の数を返す。"""
    return conn.execute(
        "select count(*) from quizzes where quiz_date like ?", (prefix + "%",)
    ).fetchone()[0]


def has_answers(conn: sqlite3.Connection, quiz_date: str) -> bool:
    """回答した人がいるか。いれば、投稿の記録がなくても投稿済みだと分かる。"""
    return bool(
        conn.execute(
            "select exists(select 1 from quiz_answers where quiz_date = ?)", (quiz_date,)
        ).fetchone()[0]
    )


def _rename(conn: sqlite3.Connection, old_id: str, new_id: str) -> None:
    conn.execute("update quizzes set quiz_date = ? where quiz_date = ?", (new_id, old_id))


def _take_oldest(conn: sqlite3.Connection, quiz_date: str, prefix: str) -> str | None:
    """出題待ちで一番古い問題を quiz_date の問題にし、元のIDを返す。なければNone。"""
    waiting_id = conn.execute(
        "select min(quiz_date) from quizzes where quiz_date like ?", (prefix + "%",)
    ).fetchone()[0]
    if waiting_id is not None:
        _rename(conn, waiting_id, quiz_date)
    return waiting_id


def claim_user_quiz(conn: sqlite3.Connection, quiz_date: str) -> tuple[Quiz, str] | None:
    """投稿された問題のうち一番古いものを quiz_date の問題にする。

    (問題, 出題待ちのときのID) を返す。投稿がなければNone。
    """
    with conn:
        conn.execute("begin immediate")
        waiting_id = _take_oldest(conn, quiz_date, USER_PREFIX)
        if waiting_id is None:
            return None
        return get_quiz(conn, quiz_date).quiz, waiting_id


def release_quiz(conn: sqlite3.Connection, quiz_date: str, waiting_id: str) -> None:
    """投稿できなかった問題を、出題待ちに戻す。"""
    with conn:
        _rename(conn, quiz_date, waiting_id)


def claim_daily_quiz(
    conn: sqlite3.Connection, quiz_date: str, fallbacks: list[Quiz]
) -> tuple[StoredQuiz, bool]:
    """quiz_date に出す問題を必ず1つ決め、(問題, 今回決めたか) を返す。

    すでに決まっていればそれを返し、なければユーザーが投稿した問題、Geminiの作り置きの順に、
    それぞれ古いものから使う。どちらもなければ、予備の問題(fallbacks)から、まだ出していない
    もの、または一番前に出したものを使う。
    """
    with conn:
        # 確認してから書き換えるまでの間に、ほかの処理が同じ問題を使わないようにする。
        conn.execute("begin immediate")
        stored = get_quiz(conn, quiz_date)
        # 回答があれば投稿済みなので、差し替えない(ボタンが別の問題につながってしまう)。
        if stored and (stored.message_id or not stored.voided or has_answers(conn, quiz_date)):
            return stored, False
        if stored:
            # 投稿前に対象外にした問題は、記録を残したまま別の問題に差し替える。
            conn.execute(
                "update quizzes set quiz_date = quiz_date || '-void-' || rowid "
                "where quiz_date = ?",
                (quiz_date,),
            )

        if not any(
            _take_oldest(conn, quiz_date, prefix) for prefix in (USER_PREFIX, STOCK_PREFIX)
        ):
            last_used = dict(
                conn.execute("select question, max(quiz_date) from quizzes group by question")
            )
            quiz = min(fallbacks, key=lambda q: last_used.get(q.question, ""))
            _insert_quiz(conn, quiz_date, quiz)
        return get_quiz(conn, quiz_date), True


def mark_posted(conn: sqlite3.Connection, quiz_date: str, message_id: int) -> None:
    with conn:
        conn.execute(
            "update quizzes set message_id = ? where quiz_date = ?", (str(message_id), quiz_date)
        )


def recent_quizzes(conn: sqlite3.Connection, limit: int = 30) -> list[tuple[str, str]]:
    """最近の問題の (ジャンル, 問題文) を新しい順に返す。

    Geminiへの指示に入れるので、自由に書けるユーザーの投稿は含めない。
    """
    return conn.execute(
        "select genre, question from quizzes where genre != ? order by quiz_date desc limit ?",
        (USER_QUIZ_LABEL, limit),
    ).fetchall()


def record_answer(
    conn: sqlite3.Connection, quiz_date: str, user_id: int, choice: int
) -> AnswerResult | None:
    """回答を記録する。回答済みなら何も変えない。問題がなければNone。"""
    stored = get_quiz(conn, quiz_date)
    if stored is None:
        return None
    with conn:
        cur = conn.execute(
            "insert into quiz_answers (quiz_date, user_id, choice, is_correct) "
            "values (?, ?, ?, ?) on conflict do nothing",
            (quiz_date, str(user_id), choice, int(choice == stored.quiz.correct)),
        )
    return AnswerResult(stored, bool(cur.rowcount))


def get_stats(conn: sqlite3.Connection, user_id: int) -> tuple[int, int]:
    """(正解数, 回答数) を返す。未回答の日と、集計対象外にした問題は含めない。"""
    return conn.execute(
        "select coalesce(sum(a.is_correct), 0), count(*) from quiz_answers a "
        "join quizzes q on q.quiz_date = a.quiz_date where a.user_id = ? and q.voided = 0",
        (str(user_id),),
    ).fetchone()


class RankEntry(NamedTuple):
    rank: int  # 順位(同じ成績なら同じ順位)
    user_id: int
    correct: int  # 正解数
    answered: int  # 回答数


# 出題日の形(2026-12-01)のIDの、集計対象の問題。first_date から last_date まで。
_DAILY_QUIZ = (
    "q.quiz_date between ? and ? and q.voided = 0 "
    "and q.quiz_date glob '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"
)


def get_ranking(
    conn: sqlite3.Connection, first_date: str, last_date: str, limit: int = 10
) -> tuple[int, list[RankEntry]]:
    """(出題した問題の数, 上位 limit 人) を返す。

    正解数が多い順に並べ、同じなら回答数が多い順にする(正答率は使わない)。
    少ししか答えていない人が、正答率だけで上に来ないようにするため。
    作り置きや /quizpost の問題、集計対象外にした問題は数えない。
    """
    total = conn.execute(
        f"select count(*) from quizzes q where {_DAILY_QUIZ} and (q.message_id is not null "
        "or exists (select 1 from quiz_answers a where a.quiz_date = q.quiz_date))",
        (first_date, last_date),
    ).fetchone()[0]
    rows = conn.execute(
        "select a.user_id, sum(a.is_correct) as correct, count(*) as answered "
        f"from quiz_answers a join quizzes q on q.quiz_date = a.quiz_date where {_DAILY_QUIZ} "
        "group by a.user_id order by correct desc, answered desc, a.user_id",
        (first_date, last_date),
    ).fetchall()
    ranking: list[RankEntry] = []
    for i, (user_id, correct, answered) in enumerate(rows[:limit]):
        previous = ranking[-1] if ranking else None
        same = previous and (previous.correct, previous.answered) == (correct, answered)
        rank = previous.rank if same else i + 1
        ranking.append(RankEntry(rank, int(user_id), correct, answered))
    return total, ranking


class QuizRecord(NamedTuple):
    quiz_date: str
    genre: str
    question: str
    choices: list[str]
    correct: int
    message_id: str | None


class AnswerRecord(NamedTuple):
    quiz_date: str
    user_id: int
    choice: int
    is_correct: bool
    answered_at: str  # UTC


def get_period(
    conn: sqlite3.Connection, first_date: str, last_date: str
) -> tuple[list[QuizRecord], list[AnswerRecord]]:
    """期間内に出題した問題と、その回答を、どちらも出題日順に返す。対象は get_ranking と同じ。"""
    quizzes = conn.execute(
        "select q.quiz_date, q.genre, q.question, q.choices, q.correct, q.message_id "
        f"from quizzes q where {_DAILY_QUIZ} and (q.message_id is not null "
        "or exists (select 1 from quiz_answers a where a.quiz_date = q.quiz_date)) "
        "order by q.quiz_date",
        (first_date, last_date),
    ).fetchall()
    answers = conn.execute(
        "select a.quiz_date, a.user_id, a.choice, a.is_correct, a.answered_at "
        f"from quiz_answers a join quizzes q on q.quiz_date = a.quiz_date where {_DAILY_QUIZ} "
        "order by a.quiz_date, a.user_id",
        (first_date, last_date),
    ).fetchall()
    return (
        [QuizRecord(d, g, q, json.loads(c), i, m) for d, g, q, c, i, m in quizzes],
        [AnswerRecord(d, int(u), c, bool(ok), at) for d, u, c, ok, at in answers],
    )


class Monthly(NamedTuple):
    comments: dict[int, str]  # ユーザーごとの寸評。まだなければ空
    model: str | None  # 寸評を書いたモデル
    message_id: str | None  # 投稿が完了するまではNone


def get_monthly(conn: sqlite3.Connection, month: str) -> Monthly:
    row = conn.execute(
        "select comments, model, message_id from quiz_monthly where month = ?", (month,)
    ).fetchone()
    if row is None:
        return Monthly({}, None, None)
    comments = {int(user_id): text for user_id, text in json.loads(row[0] or "{}").items()}
    return Monthly(comments, row[1], row[2])


def save_monthly_comments(
    conn: sqlite3.Connection, month: str, comments: dict[int, str], model: str
) -> None:
    with conn:
        conn.execute(
            "insert into quiz_monthly (month, comments, model) values (?, ?, ?) "
            "on conflict (month) do update set comments = excluded.comments, "
            "model = excluded.model",
            (month, json.dumps(comments, ensure_ascii=False), model),
        )


def mark_monthly_posted(conn: sqlite3.Connection, month: str, message_id: int) -> None:
    with conn:
        conn.execute(
            "insert into quiz_monthly (month, message_id) values (?, ?) "
            "on conflict (month) do update set message_id = excluded.message_id",
            (month, str(message_id)),
        )


def quiz_number(conn: sqlite3.Connection, quiz_date: str, first_date: str) -> int:
    """quiz_date のクイズが、first_date から数えて何問目かを返す(1から始まる通し番号)。

    出題日の形(2026-12-01)のIDの問題だけを数える。作り置きやみんなの投稿、/quizpost の問題、
    投稿前に差し替えた問題は、IDの形が違うので数えない。
    """
    return conn.execute(
        "select count(*) from quizzes where quiz_date between ? and ? "
        "and quiz_date glob '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'",
        (first_date, quiz_date),
    ).fetchone()[0]


def get_accuracy(conn: sqlite3.Connection, quiz_date: str) -> float | None:
    """その日の問題の正答率(0〜1)を返す。誰も答えていなければNone。"""
    return conn.execute(
        "select avg(is_correct) from quiz_answers where quiz_date = ?", (quiz_date,)
    ).fetchone()[0]


def void_quiz(conn: sqlite3.Connection, quiz_date: str) -> bool:
    """問題を集計対象外にする。その日の問題がなければFalse。"""
    with conn:
        cur = conn.execute("update quizzes set voided = 1 where quiz_date = ?", (quiz_date,))
    return bool(cur.rowcount)
