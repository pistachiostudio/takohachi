"""毎朝の4択クイズを、Geminiで生成し、Gemini DecisionとWikipediaで検証して返すモジュール。"""

import json
import logging
import math
import random
from collections.abc import Sequence
from typing import NamedTuple

from libs import fact_check, gemini, gemini_decision
from libs.http_client import APIError

logger = logging.getLogger(__name__)

# 検証に通らなかった場合に問題を作り直す最大回数(初回を含む)
MAX_ATTEMPTS = 3
# 利用回数を節約するとき(create_quiz の save_quota)の最大回数
SAVING_MAX_ATTEMPTS = 2
# noulの確率(yesである確率)がこの値以上なら「問題あり」として却下する。
REJECT_THRESHOLD = 0.3
# 正解を伏せて判定モデルに解かせ、別の選択肢をこの確率以上で選んだら却下する。
# 「正解を当てられたか」で判定すると、難しい問題ばかり落ちてしまうため、
# 自信を持って別の答えを選んだ場合だけを、出題ミスの疑いとして扱う。
DISAGREE_THRESHOLD = 0.7
# 計算や推理で答えを出すため、記事では確認できないジャンル。代わりに、正解を伏せて解かせ、
# 判定モデルがこの確率以上で正解を選んだ問題だけを使う。
UNSOURCED_GENRES = {"数学", "論理パズル"}
SOLVE_THRESHOLD = 0.7

# Discordの埋め込み(説明文は4,096文字まで)に余裕を持って収まる長さ
MAX_QUESTION_CHARS = 500
MAX_CHOICE_CHARS = 150
MAX_EXPLANATION_CHARS = 1000
MAX_SEARCH_TERMS = 4

# 最近この数の問題で使ったジャンルは、できるだけ選ばない。
RECENT_GENRES = 10
# 音楽・映画・アニメ・漫画に絞った、マニア向けの問題のジャンル(MANIA_RULES の指示を加える)
MANIA_GENRES = [
    "洋楽(マニアック)", "邦楽(マニアック)", "洋画(マニアック)", "邦画(マニアック)",
    "アニメ(マニアック)", "漫画(マニアック)",
]  # fmt: skip
# 映画・音楽・文芸・アニメなどのサブカルチャー系のジャンル
SUBCULTURE_GENRES = [
    "文学", "ミステリー・SF小説", "絵本・児童文学", "邦画", "洋画", "テレビドラマ", "特撮",
    "アニメ", "漫画", "ゲーム", "邦楽", "洋楽", "クラシック音楽",
]  # fmt: skip
OTHER_GENRES = [
    "日本史", "世界史", "地理", "物理", "化学", "生物", "宇宙", "数学", "論理パズル",
    "日本語・漢字", "英語", "ことわざ・慣用句", "哲学", "美術", "スポーツ", "料理・食文化",
    "動物", "植物", "人体・医学", "心理学", "経済", "法律・政治", "IT・プログラミング",
    "発明・テクノロジー", "建築", "乗り物", "神話・宗教", "世界の文化", "一般常識",
]  # fmt: skip
GENRES = [*MANIA_GENRES, *SUBCULTURE_GENRES, *OTHER_GENRES]
GENRE_GROUPS = {"mania": MANIA_GENRES, "subculture": SUBCULTURE_GENRES, "other": OTHER_GENRES}
# グループごとの割合の目安。検証の通りやすさが違っても近づくように、最近の割合に合わせて
# 選ぶ確率を変える。どれかが通らないときに作成が止まらないように、確率には下限がある
# (目安にこの値を掛けたもの)。
GROUP_RATIOS = {"mania": 0.25, "subculture": 0.25, "other": 0.5}
MIN_GROUP_CHANCE = 0.4
# 最近の割合と目安の差に、この値を掛けて確率に足す(大きいほど目安に戻りやすい)。
GROUP_CORRECTION = 2

# 難易度(1〜10)ごとの目安。プロンプトと判定モデルの両方で使う。
DIFFICULTY_GUIDES = {
    1: "小学生でもほぼ全員が正解できる",
    2: "中学生ならほとんどが正解できる",
    3: "大人ならほとんどが正解できる一般常識",
    4: "大人の7割ほどが正解できる",
    5: "大人の半分ほどが正解できる",
    6: "大人の3〜4割が正解できる。少し詳しい知識や考える力が必要",
    7: "その分野が好きな人なら正解できる",
    8: "その分野にかなり詳しい人でないと難しい",
    9: "その分野の専門家や上級のクイズ愛好家向け",
    10: "専門家でも迷う超難問",
}
# Geminiで作る問題の、一番低い難易度。判定モデルは1〜10で見積もるので、目安は1から残す。
MIN_DIFFICULTY = 5
# マニア向けの問題で目標にする、一番低い難易度(表示の下限は MIN_DIFFICULTY のまま)。
MANIA_MIN_DIFFICULTY = 7
# 難易度を「IQ〇〇レベル」と表示するための、お遊びの対応表(実際のIQとは関係ない)。
IQ_LEVELS = {1: 80, 2: 85, 3: 90, 4: 95, 5: 100, 6: 110, 7: 120, 8: 130, 9: 140, 10: 150}

QUIZ_PROMPT = (
    "あなたは、正確さを重んじるクイズ作家です。日本語の4択クイズを1問作ってください。\n"
    "ジャンル: {genre}\n"
    "難易度: 10段階中の{difficulty}({guide})\n"
    "条件:\n"
    "- 難易度は必ず守ること。簡単すぎても難しすぎてもいけない。\n"
    "- 確実に裏付けのある事実だけを使い、正解が1つに決まる問題にすること。"
    "諸説ある話や、時期によって答えが変わる話は避けること。\n"
    "- 小説・映画・音楽・アニメなどの作品を扱う問題では、作者・登場人物・発表年などのはっきり"
    "確認できる事実を問い、登場人物の心情や作品のテーマなど、解釈が分かれることは問わないこと。\n"
    "- 計算や推理が必要な問題は、答えを自分で検算してから出すこと。\n"
    "- 間違いの選択肢は、もっともらしいが明らかに誤りといえるものにすること。"
    "「すべて正しい」「該当なし」のような選択肢は使わないこと。\n"
    "- 正解だけが極端に長い・詳しいなど、見た目で正解が分からないようにすること。\n"
    "- 問題文は200文字以内、選択肢はそれぞれ40文字以内、解説は150文字以内にすること。\n"
    "- 選択肢はあとで並べ替えるので、選択肢の文に番号や記号を付けず、"
    "問題文や解説でも選択肢の番号に触れないこと。\n"
    "- 解説は、1文目に正解の根拠となる事実だけを簡潔に書き、全体を短く分かりやすくすること。"
    "1文目には、記事に書かれていない理由・目的・効果などを付け足さないこと。"
    # 裏付けられない文は、2文目以降なら確認のときに削るため(fact_check)。
    "2文目以降は、どの文が削られても意味が通るように、それぞれ独立した文にすること。\n"
    # 正解の判定に関係のない細かい情報には間違いが混ざりやすく、検証でも見逃すことがあるため。
    "- 間違いの選択肢の細かい数字・年号などは、正解の理由を説明するのに必要な場合だけ"
    "書くこと。少しでも不確かな情報は書かないこと。\n"
    "- 路線・地域・時期などの条件によって変わる数字は、条件ごとに分けて書き、"
    "違う条件の数字をまとめて書かないこと。\n"
    "- 計算や推理の問題を除き、問題文・正解・解説のすべての文は、日本語版Wikipediaの記事で"
    "確認できる事実だけにすること。\n"
    "- search_terms には、問題文・正解・解説の事実が書かれている日本語版Wikipediaの記事名を"
    "1〜4個書くこと。\n"
    "- correct_article には正解の、wrong_articles には間違いの選択肢の(同じ順番で3個)、"
    "説明が書かれている日本語版Wikipediaの記事名を書くこと。その選択肢だけの記事がなければ、"
    "説明が書かれている別の記事でよい。計算や推理の問題では、関連する分野の記事でよい。\n"
    "- 記事名は、同じ名前の別の記事と間違えない正式なものにすること"
    "(例:ギリシア神話の女神なら「ヘラ」ではなく「ヘーラー」)。\n"
    "- 指定された形のJSONだけを出力すること。\n"
    "{extra}"
)

# マニア向けのジャンル(MANIA_GENRES)で加える指示。例の問題は、そのまま出さないように伝える。
MANIA_RULES = (
    "- この問題は、音楽・映画・アニメ・漫画に詳しいマニア向けのトリビアにすること。"
    "アルバム名・収録曲・シングルの順番・メンバー・監督・スタッフ・出演者・声優・興行収入・"
    "単行本の巻数・連載誌・主題歌・公開年など、作品やアーティストそのものについての"
    "細かい事実を問うこと。\n"
    "- 歴史的な意義・理論・文化論・評論など、アカデミックな要素は一切入れないこと。\n"
    "- 誰でも知っている代表作や大ヒット曲を答えさせる問題は避け、ファンでも迷うような、"
    "マニアックで細かい知識を問うこと。\n"
    "- 問題の形の例(この形を参考にし、この問題そのものは出さないこと):"
    "「ダフト・パンクの2枚目のスタジオ・アルバムは？」"
    "「コーエン兄弟の監督作のうち、興行収入が最も高い作品は？」"
    "「ちばてつや『のたり松太郎』の単行本は全何巻？」\n"
)

QUIZ_SCHEMA = {
    "type": "object",
    "properties": {
        "question": {"type": "string", "description": "問題文"},
        "correct_answer": {"type": "string", "description": "正解の選択肢"},
        "wrong_answers": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 3,
            "description": "間違いの選択肢(3つ)",
        },
        "explanation": {"type": "string", "description": "正解の解説"},
        "search_terms": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 4,
            "description": "事実を確認できる日本語版Wikipediaの記事名",
        },
        "correct_article": {
            "type": "string",
            "description": "正解の説明がある日本語版Wikipediaの記事名",
        },
        "wrong_articles": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 3,
            "description": "間違いの選択肢の説明がある日本語版Wikipediaの記事名(同じ順番)",
        },
    },
    "required": [
        "question",
        "correct_answer",
        "wrong_answers",
        "explanation",
        "search_terms",
        "correct_article",
        "wrong_articles",
    ],
    "additionalProperties": False,
}

# yes(=1に近い)が「問題あり」を意味するnoul質問。正解と解説も見せて確認する。
CHECK_QUESTIONS = {
    "is_wrong": {
        "type": "noul",
        "instructions": (
            "このクイズで「正解」とされている答えや、問題文の前提は、事実として誤っていますか？"
        ),
        "criteria": {
            "true_description": "正解または問題文の前提が誤っている",
            "false_description": "正解も問題文の前提も正しい",
        },
    },
    "is_ambiguous": {
        "type": "noul",
        "instructions": (
            "「正解」以外の選択肢も正解といえる、または問題文があいまいで正解を1つに決められませんか？"
        ),
        "criteria": {
            "true_description": "正解といえる選択肢が複数ある、または正解を1つに決められない",
            "false_description": "正解は1つだけに決まる",
        },
    },
    "has_bad_explanation": {
        "type": "noul",
        "instructions": (
            "解説に事実の誤りがある、解説が「正解」と食い違っている、"
            "または解説が選択肢の番号に触れていますか？"
        ),
        "criteria": {
            "true_description": "解説に誤りや食い違いがある、または選択肢の番号に触れている",
            "false_description": "解説は正しく、正解と合っていて、選択肢の番号にも触れていない",
        },
    },
}


class Quiz(NamedTuple):
    genre: str
    difficulty: int
    question: str
    choices: list[str]
    correct: int  # choices の何番目が正解か(0〜3)
    explanation: str
    model: str


# ユーザーが投稿した問題の、ジャンルとモデル名の欄に入れる値。
# 難易度は入力してもらわないので0にして、表示しない。
USER_QUIZ_LABEL = "みんなの投稿"
USER_QUIZ_DIFFICULTY = 0


def has_duplicates(choices: Sequence[str]) -> bool:
    """同じ選択肢があるか(大文字と小文字の違いは区別しない)。"""
    return len({choice.casefold() for choice in choices}) != len(choices)


def make_user_quiz(
    question: str, answer: str, wrong_answers: Sequence[str], explanation: str
) -> Quiz:
    """ユーザーが入力した内容から問題を作る。正解の位置はランダムに決める。"""
    choices = [answer, *wrong_answers]
    if len(choices) != 4 or has_duplicates(choices):
        raise ValueError("選択肢が4つそろっていないか、重複しています")
    random.shuffle(choices)
    return Quiz(
        USER_QUIZ_LABEL,
        USER_QUIZ_DIFFICULTY,
        question,
        choices,
        choices.index(answer),
        explanation,
        USER_QUIZ_LABEL,
    )


class _Draft(NamedTuple):
    question: str
    choices: list[str]
    correct: int
    explanation: str
    search_terms: list[str]
    choice_articles: list[str]  # 選択肢ごとの記事名。正解が先頭(choices とは順番が違う)


def _text(value: object, name: str, max_chars: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} が空、または文字列ではありません")
    value = value.strip()
    if len(value) > max_chars:
        raise ValueError(f"{name} が長すぎます({len(value)}文字)")
    return value


def parse_quiz(text: str) -> _Draft:
    """Geminiが出力したJSONを確認し、選択肢をシャッフルして返す。おかしければ例外を出す。

    文字数や選択肢の重複はスキーマでは保証されないため、ここで必ず確認する。
    """
    # JSONを指定していても、コードブロック(```json … ```)で囲まれて返ってきた場合に備える。
    data = json.loads(text.strip().removeprefix("```json").strip("`\n "))
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), list)
        for key in ("wrong_answers", "search_terms", "wrong_articles")
    ):
        raise ValueError("クイズのJSONの形が正しくありません")

    answer = _text(data.get("correct_answer"), "correct_answer", MAX_CHOICE_CHARS)
    choices = [answer] + [
        _text(wrong, "wrong_answers", MAX_CHOICE_CHARS) for wrong in data["wrong_answers"]
    ]
    if len(choices) != 4 or has_duplicates(choices):
        raise ValueError("選択肢が4つそろっていないか、重複しています")
    if len(data["wrong_articles"]) != 3:
        raise ValueError("間違いの選択肢の記事名が3つそろっていません")

    # AIは正解を決まった位置に置きがちなので、並び順はコードで決める。
    random.shuffle(choices)
    return _Draft(
        question=_text(data.get("question"), "question", MAX_QUESTION_CHARS),
        choices=choices,
        correct=choices.index(answer),
        explanation=_text(data.get("explanation"), "explanation", MAX_EXPLANATION_CHARS),
        search_terms=[
            _text(term, "search_terms", MAX_CHOICE_CHARS)
            for term in data["search_terms"][:MAX_SEARCH_TERMS]
        ],
        choice_articles=[
            _text(title, "記事名", MAX_CHOICE_CHARS)
            for title in (data.get("correct_article"), *data["wrong_articles"])
        ],
    )


def choose_group(recent_genres: list[str]) -> str:
    """次の問題のグループ(GENRE_GROUPS のキー)を、最近の割合が目安に近づくように選ぶ。"""
    # みんなの投稿や、今は使っていないジャンルは数えない。
    latest = [genre for genre in recent_genres if genre in GENRES][:RECENT_GENRES]
    weights = []
    for name, ratio in GROUP_RATIOS.items():
        chance = ratio
        if latest:
            share = sum(genre in GENRE_GROUPS[name] for genre in latest) / len(latest)
            chance += GROUP_CORRECTION * (ratio - share)
        weights.append(max(chance, ratio * MIN_GROUP_CHANCE))
    return random.choices(list(GROUP_RATIOS), weights)[0]


def choose_genre(group: str, recent_genres: list[str]) -> str:
    """グループの中から、最近使っていないジャンルを選ぶ。

    すべて最近使っていれば、一番前に使ったジャンルを選ぶ。
    """
    genres = GENRE_GROUPS[group]
    latest = recent_genres[:RECENT_GENRES]
    unused = [genre for genre in genres if genre not in latest]
    if unused:
        return random.choice(unused)
    return max(genres, key=latest.index)


def build_prompt(genre: str, difficulty: int, recent_questions: list[str]) -> str:
    extra = MANIA_RULES if genre in MANIA_GENRES else ""
    if recent_questions:
        listed = "\n".join(f"  - {q}" for q in recent_questions)
        extra += f"- 次の過去の問題と同じ、または似た問題は出さないこと:\n{listed}\n"
    return QUIZ_PROMPT.format(
        genre=genre, difficulty=difficulty, guide=DIFFICULTY_GUIDES[difficulty], extra=extra
    )


async def find_problems(draft: _Draft, genre: str) -> list[str]:
    """Gemini Decisionでクイズを検証し、見つかった問題点のIDを返す(なければ空リスト)。"""
    answer = draft.choices[draft.correct]
    options = {str(i): choice for i, choice in enumerate(draft.choices, 1)}
    listed = "\n".join(f"{number}. {choice}" for number, choice in options.items())
    question = f"問題: {draft.question}\n選択肢:\n{listed}"

    # 先に正解を伏せて解かせる。正解を見せる確認とは、別のリクエストに分ける必要がある。
    solved = await gemini_decision.decide(
        question,
        {
            "answer": {
                "type": "choice",
                "instructions": "このクイズの正解はどれですか？",
                "criteria": options,
            }
        },
    )
    checked = await gemini_decision.decide(
        f"{question}\n正解: {answer}\n解説: {draft.explanation}",
        CHECK_QUESTIONS,
    )

    solved_probabilities: dict[str, float] = solved["answer"]["probabilities"]
    correct_key = str(draft.correct + 1)
    disagreement = max(p for key, p in solved_probabilities.items() if key != correct_key)
    probabilities = {q: checked[q]["noul"] for q in CHECK_QUESTIONS}
    # 閾値と難易度を実データで調整するため、通った場合も含めて毎回残す。
    logger.info(
        "Quiz check: %s disagreement=%.3f head=%r",
        " ".join(f"{q}={p:.3f}" for q, p in probabilities.items()),
        disagreement,
        draft.question[:30],
    )

    problems = [q for q, p in probabilities.items() if p >= REJECT_THRESHOLD]
    if disagreement >= DISAGREE_THRESHOLD:
        problems.append("disagreement")
    if genre in UNSOURCED_GENRES and solved_probabilities[correct_key] < SOLVE_THRESHOLD:
        problems.append("not_solved")
    return problems


async def rate_difficulty(draft: _Draft, difficulty: int) -> int:
    """判定モデルが見積もった難易度(1〜10の整数)を返す。

    Geminiは指定より簡単な問題を作りがちなので、表示にはこの値を使う。
    見積もれなかったときは、指定した難易度 difficulty を返す(検証は済んでいるので出題は続ける)。
    """
    try:
        answers = await gemini_decision.decide(
            f"問題: {draft.question}\n選択肢:\n" + "\n".join(draft.choices),
            {
                "difficulty": {
                    "type": "score",
                    "instructions": (
                        "正解を知らない人にとって、このクイズはどのくらい難しいですか？"
                    ),
                    "criteria": list(DIFFICULTY_GUIDES.values()),
                }
            },
        )
        # scoreは0始まりなので、難易度(1〜10)に合わせて1を足す。
        rated = answers["difficulty"]["score"] + 1
        logger.info("Quiz difficulty: target=%d rated=%.1f", difficulty, rated)
    except Exception:
        logger.exception("Failed to rate quiz difficulty")
        return difficulty
    # round() は4.5を4にするので、四捨五入する。
    return min(max(math.floor(rated + 0.5), 1), 10)


async def create_quiz(
    recent: list[tuple[str, str]] | None = None,
    *,
    models: Sequence[str] | None = None,
    timeout: float = 60,
    save_quota: bool = False,
) -> Quiz | None:
    """検証に通ったクイズを返す。用意できなければNoneを返す。

    雑学と違って成績に影響するため、検証できなかった問題は出さない。
    recent は最近の (ジャンル, 問題文) を新しい順に並べたもの。似た出題を避けるために使う。
    models と timeout は、問題の生成に使うモデルと、1モデルあたりの待ち時間(秒)。
    save_quota なら、作り直しを減らし、どのモデルでも生成できなければすぐにやめる。
    無料枠は上位モデルごとに1日20回で、503などのエラーも回数に入るため。
    """
    if not gemini_decision.is_configured():
        logger.error("GEMINI_API_KEY is not set")
        return None

    recent = recent or []
    recent_genres = [genre for genre, _ in recent]
    recent_questions = [question for _, question in recent]
    # 作り直しのたびに選び直すと、検証に通りやすいグループや簡単な問題に偏るため、
    # グループと難易度は1回だけ選ぶ。難易度はAIに任せると中くらいに偏るため、コード側で均等に選ぶ。
    group = choose_group(recent_genres)
    lowest = MANIA_MIN_DIFFICULTY if group == "mania" else MIN_DIFFICULTY
    difficulty = random.choice([d for d in DIFFICULTY_GUIDES if d >= lowest])

    max_attempts = SAVING_MAX_ATTEMPTS if save_quota else MAX_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        genre = choose_genre(group, recent_genres)
        try:
            try:
                draft, model = await gemini.generate(
                    build_prompt(genre, difficulty, recent_questions),
                    parse_quiz,
                    json_schema=QUIZ_SCHEMA,
                    timeout=timeout,
                    models=models,
                )
            except Exception:
                if not save_quota:
                    raise
                # 最後のモデルが503だと、ほかのモデルの429には気づけないので、理由を問わずやめる。
                logger.exception("No Gemini model could generate a quiz; giving up for now")
                return None
            problems = await find_problems(draft, genre)
            if not problems and genre not in UNSOURCED_GENRES:
                # 判定モデルだけの確認に通ったら、Wikipediaの記事とも照らし合わせる。
                result = await fact_check.check(
                    draft.question,
                    draft.choices,
                    draft.correct,
                    draft.explanation,
                    draft.search_terms,
                    draft.choice_articles,
                )
                problems = result.problems
                draft = draft._replace(explanation=result.explanation)
        except fact_check.SourceUnavailableError:
            # 続けてアクセスするとWikipediaに負担をかけるため、今回はここでやめる。
            logger.exception("Wikipedia is unavailable; giving up for now")
            return None
        except (fact_check.QuotaExceededError, APIError) as e:
            if isinstance(e, APIError) and e.status_code != 429:
                logger.exception("Failed to generate or verify quiz (attempt %d)", attempt)
                continue
            # 続けて使うと、/dic や朝の雑学など、同じ上限を使う機能まで止めてしまう。
            logger.exception("Gemini quota was exceeded; giving up for now")
            return None
        except Exception:
            logger.exception("Failed to generate or verify quiz (attempt %d)", attempt)
            continue

        if not problems:
            # 指定した難易度ではなく、見積もった難易度で判断・表示する。
            rated = await rate_difficulty(draft, difficulty)
            if rated < MIN_DIFFICULTY:
                problems = ["too_easy"]
        if not problems:
            return Quiz(
                genre,
                rated,
                draft.question,
                draft.choices,
                draft.correct,
                draft.explanation,
                model,
            )
        logger.warning("Quiz rejected (attempt %d): %s", attempt, ", ".join(problems))

    return None
