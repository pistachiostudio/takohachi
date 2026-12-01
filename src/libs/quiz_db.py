"""クイズの問題と回答を保存するDB(SQLite)の処理。"""

import json
import sqlite3
from contextlib import closing
from typing import NamedTuple

from libs.quiz import Quiz

DB_PATH = "/data/takohachi.db"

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
    """その日の問題を保存する。すでにある場合は例外(sqlite3.IntegrityError)になる。"""
    with conn:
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


def mark_posted(conn: sqlite3.Connection, quiz_date: str, message_id: int) -> None:
    with conn:
        conn.execute(
            "update quizzes set message_id = ? where quiz_date = ?", (str(message_id), quiz_date)
        )


def recent_quizzes(conn: sqlite3.Connection, limit: int = 30) -> list[tuple[str, str]]:
    """最近の問題の (ジャンル, 問題文) を新しい順に返す。"""
    return conn.execute(
        "select genre, question from quizzes order by quiz_date desc limit ?", (limit,)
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


def void_quiz(conn: sqlite3.Connection, quiz_date: str) -> bool:
    """問題を集計対象外にする。その日の問題がなければFalse。"""
    with conn:
        cur = conn.execute("update quizzes set voided = 1 where quiz_date = ?", (quiz_date,))
    return bool(cur.rowcount)
