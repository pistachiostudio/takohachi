import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from libs.quiz import MAX_CHOICE_CHARS, USER_QUIZ_LABEL, make_user_quiz
from views.quiz_submit import (
    ANSWER_FORM,
    BUTTON_TIMEOUT_SECONDS,
    QUESTION_FORM,
    QuizSubmission,
    SubmissionModal,
)

QUESTION = {"question": "日本で一番高い山は？\n次から選んでください。"}
ANSWER = {
    "answer": "富士山",
    "wrong1": "北岳",
    "wrong2": "奥穂高岳",
    "wrong3": "槍ヶ岳",
    "explanation": "標高は3,776mです。\n静岡県と山梨県にあります。",
}


def _interaction(has_message=True):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.message = MagicMock() if has_message else None
    interaction.response = MagicMock(
        send_modal=AsyncMock(), send_message=AsyncMock(), defer=AsyncMock()
    )
    interaction.edit_original_response = AsyncMock()
    return interaction


async def _open(submission):
    """コマンドを打ったときに開くフォームを返す。"""
    command = _interaction(has_message=False)
    await submission.start(command)
    return command.response.send_modal.await_args.args[0]


async def _send(modal, values, has_message=True):
    """フォームに入力して送信する。"""
    for key, value in values.items():
        modal.inputs[key]._value = value
    interaction = _interaction(has_message)
    await modal.on_submit(interaction)
    return interaction


async def _press(submission, label):
    """ボタンを押す(Discordと同じく、先に操作してよいかを確認する)。"""
    view = submission.view
    interaction = _interaction()
    button = next(b for b in view.children if b.label == label)
    if await view.interaction_check(interaction):
        await button.callback(interaction)
    return interaction


async def _press_and_open(submission, label):
    """ボタンを押して、開いたフォームを返す。"""
    interaction = await _press(submission, label)
    return interaction.response.send_modal.await_args.args[0]


async def _first_form_sent(save):
    """1つ目のフォームを送信したところまで進める。"""
    submission = QuizSubmission(save)
    await _send(await _open(submission), QUESTION, has_message=False)
    return submission


def _shown(interaction):
    """最後に表示したメッセージの内容を返す。"""
    return interaction.edit_original_response.await_args.kwargs


def _labels(submission):
    return [button.label for button in submission.view.children]


def _values(modal):
    return {key: text_input.value for key, text_input in modal.inputs.items()}


def _run(scenario):
    return asyncio.run(scenario())


def test_quiz_is_entered_in_two_forms_with_one_button_between_them():
    save = AsyncMock(return_value=3)

    async def scenario():
        submission = QuizSubmission(save)

        # 1つ目: 問題文
        first = await _open(submission)
        assert list(first.inputs) == ["question"]
        sent = await _send(first, QUESTION, has_message=False)
        # 答えが見えないように、返信は本人にだけ見せる
        sent.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        # 送信が終わったと思われないように、まだ途中だとはっきり伝える
        assert "まだ投稿は完了していません" in _shown(sent)["content"]
        assert "シャッフル" in _shown(sent)["content"]
        assert "日本で一番高い山は？" in _shown(sent)["embed"].description
        assert _labels(submission) == ["選択肢と解説を入力する", "問題文を直す"]
        save.assert_not_awaited()

        # 2つ目: 4つの選択肢(それぞれ別の欄)と解説。送信するだけで投稿が完了する
        second = await _press_and_open(submission, "選択肢と解説を入力する")
        assert list(second.inputs) == ["answer", "wrong1", "wrong2", "wrong3", "explanation"]
        done = await _send(second, ANSWER)
        done.response.defer.assert_awaited_once_with()
        return done

    message = _shown(_run(scenario))

    save.assert_awaited_once()
    quiz = save.await_args.args[0]
    assert quiz.question == QUESTION["question"]
    assert quiz.choices[quiz.correct] == "富士山"
    assert sorted(quiz.choices) == sorted(["富士山", "北岳", "奥穂高岳", "槍ヶ岳"])
    assert quiz.explanation == ANSWER["explanation"]
    assert quiz.genre == USER_QUIZ_LABEL

    assert "投稿しました" in message["content"]
    assert "シャッフル" in message["content"]
    assert "出題待ち: 3問" in message["content"]
    assert "静岡県" in message["embed"].description
    assert message["view"] is None


def test_answer_form_explains_that_choices_are_shuffled():
    async def scenario():
        return SubmissionModal(QuizSubmission(AsyncMock()), ANSWER_FORM).to_dict()

    answer = next(c for c in _run(scenario)["components"] if c["label"] == "正解")

    assert "4つの選択肢は、ランダムにシャッフル" in answer["description"]


def test_forms_fit_in_discord_limits():
    async def scenario():
        submission = QuizSubmission(AsyncMock())
        return [SubmissionModal(submission, f).to_dict() for f in (QUESTION_FORM, ANSWER_FORM)]

    for payload in _run(scenario):
        assert len(payload["title"]) <= 45
        assert len(payload["components"]) <= 5
        for label in payload["components"]:
            assert len(label["label"]) <= 45
            assert len(label.get("description") or "") <= 100
            assert 1 <= label["component"]["max_length"] <= 4000


def test_answer_position_is_random():
    positions = {
        make_user_quiz("問題", "正解", ["a", "b", "c"], "解説").correct for _ in range(200)
    }

    assert positions == {0, 1, 2, 3}


def test_blank_question_is_asked_again():
    save = AsyncMock(return_value=1)

    async def scenario():
        submission = QuizSubmission(save)
        failed = await _send(await _open(submission), {"question": " \n "}, has_message=False)
        assert "空欄" in _shown(failed)["content"]
        # 直すまで、選択肢と解説には進めない
        assert _labels(submission) == ["問題文を直す"]

        fixed = await _send(await _press_and_open(submission, "問題文を直す"), QUESTION)
        assert "まだ投稿は完了していません" in _shown(fixed)["content"]
        assert _labels(submission) == ["選択肢と解説を入力する", "問題文を直す"]

    _run(scenario)

    save.assert_not_awaited()


def test_question_can_be_fixed_before_the_answer():
    save = AsyncMock(return_value=1)

    async def scenario():
        submission = await _first_form_sent(save)
        modal = await _press_and_open(submission, "問題文を直す")
        assert _values(modal) == QUESTION
        await _send(modal, {"question": "直した問題文"})
        await _send(await _press_and_open(submission, "選択肢と解説を入力する"), ANSWER)

    _run(scenario)

    assert save.await_args.args[0].question == "直した問題文"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"answer": "  "}, "空欄"),
        ({"wrong2": " "}, "空欄"),
        ({"explanation": " \n "}, "空欄"),
        ({"wrong2": " 富士山 "}, "同じ選択肢"),
        ({"wrong1": "Alps", "wrong3": "ALPS"}, "同じ選択肢"),
    ],
)
def test_answer_form_can_be_fixed_without_typing_everything_again(changes, message):
    save = AsyncMock(return_value=1)

    async def scenario():
        submission = await _first_form_sent(save)
        modal = await _press_and_open(submission, "選択肢と解説を入力する")
        failed = await _send(modal, ANSWER | changes)
        assert message in _shown(failed)["content"]
        assert "まだ投稿は完了していません" in _shown(failed)["content"]
        assert _labels(submission) == ["選択肢と解説を直す", "問題文を直す"]
        save.assert_not_awaited()

        # 開き直したフォームには、さっき入力した内容が残っている
        modal = await _press_and_open(submission, "選択肢と解説を直す")
        assert _values(modal) == {k: v.strip() for k, v in (ANSWER | changes).items()}
        fixed = await _send(modal, ANSWER)
        assert "投稿しました" in _shown(fixed)["content"]

    _run(scenario)

    save.assert_awaited_once()


def test_fixing_the_question_does_not_submit_an_invalid_answer():
    save = AsyncMock(return_value=1)

    async def scenario():
        submission = await _first_form_sent(save)
        modal = await _press_and_open(submission, "選択肢と解説を入力する")
        await _send(modal, ANSWER | {"wrong1": "富士山"})
        shown = await _send(await _press_and_open(submission, "問題文を直す"), QUESTION)
        assert "同じ選択肢" in _shown(shown)["content"]
        assert _labels(submission) == ["選択肢と解説を直す", "問題文を直す"]

    _run(scenario)

    save.assert_not_awaited()


def test_saving_can_be_retried_without_typing_anything():
    save = AsyncMock(side_effect=[RuntimeError("db down"), 1])

    async def scenario():
        submission = await _first_form_sent(save)
        modal = await _press_and_open(submission, "選択肢と解説を入力する")
        failed = await _send(modal, ANSWER)
        assert "保存できませんでした" in _shown(failed)["content"]
        assert _labels(submission) == ["もう一度投稿する", "問題文を直す", "選択肢と解説を直す"]
        return await _press(submission, "もう一度投稿する")

    interaction = _run(scenario)

    assert "投稿しました" in _shown(interaction)["content"]
    assert save.await_count == 2


@pytest.mark.parametrize(
    ("label", "original", "changes"),
    [
        ("問題文を直す", QUESTION, {"question": "直した問題文"}),
        ("選択肢と解説を直す", ANSWER, {"answer": "剣ヶ峰"}),
    ],
)
def test_content_can_be_fixed_after_saving_fails(label, original, changes):
    save = AsyncMock(side_effect=[RuntimeError("db down"), 1])

    async def scenario():
        submission = await _first_form_sent(save)
        await _send(await _press_and_open(submission, "選択肢と解説を入力する"), ANSWER)
        modal = await _press_and_open(submission, label)
        assert _values(modal) == original
        # もう一方は入力済みなので、直して送信するだけで投稿される
        return await _send(modal, original | changes)

    interaction = _run(scenario)

    assert "投稿しました" in _shown(interaction)["content"]
    quiz = save.await_args.args[0]
    saved = {"question": quiz.question, "answer": quiz.choices[quiz.correct]}
    assert changes.items() <= saved.items()


def test_success_is_shown_even_if_the_count_is_unknown():
    async def scenario():
        submission = await _first_form_sent(AsyncMock(return_value=None))
        return await _send(await _press_and_open(submission, "選択肢と解説を入力する"), ANSWER)

    content = _shown(_run(scenario))["content"]

    assert "投稿しました" in content
    assert "出題待ち" not in content


def test_submitting_twice_saves_only_once():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def save(quiz):
            started.set()
            await release.wait()
            return 1

        save_mock = AsyncMock(side_effect=save)
        submission = await _first_form_sent(save_mock)
        modal = await _press_and_open(submission, "選択肢と解説を入力する")
        other = await _press_and_open(submission, "選択肢と解説を入力する")
        first = asyncio.create_task(_send(modal, ANSWER))
        await started.wait()
        form_during = await _send(other, ANSWER)  # 保存中
        button_during = await _press(submission, "問題文を直す")
        release.set()
        await first
        form_after = await _send(other, ANSWER)  # 投稿後

        save_mock.assert_awaited_once()
        for rejected in (form_during, button_during, form_after):
            sent = rejected.response.send_message.await_args
            assert "投稿済み" in sent.args[0]
            assert sent.kwargs["ephemeral"] is True

    _run(scenario)


def test_pressing_buttons_does_not_extend_the_deadline():
    # 画面を書き換えられる期限(表示から15分)は、ボタンを押しても延びない
    async def scenario():
        with patch("views.quiz_submit.time.monotonic", return_value=1000) as now:
            submission = await _first_form_sent(AsyncMock())
            assert submission.view.timeout == BUTTON_TIMEOUT_SECONDS
            now.return_value += 600
            await _press(submission, "選択肢と解説を入力する")
            assert submission.view.timeout == BUTTON_TIMEOUT_SECONDS - 600

    _run(scenario)


def test_open_form_can_still_be_submitted_after_the_buttons_expire():
    save = AsyncMock(return_value=1)

    async def scenario():
        submission = await _first_form_sent(save)
        modal = await _press_and_open(submission, "選択肢と解説を入力する")
        view = submission.view
        await view.on_timeout()
        assert "時間切れ" in _shown(view.interaction)["content"]
        assert _shown(view.interaction)["view"] is None

        return await _send(modal, ANSWER)

    assert "投稿しました" in _shown(_run(scenario))["content"]
    save.assert_awaited_once()


def test_timeout_does_not_overwrite_the_result():
    async def scenario():
        submission = await _first_form_sent(AsyncMock(return_value=1))
        view = submission.view
        await _send(await _press_and_open(submission, "選択肢と解説を入力する"), ANSWER)
        assert view.is_finished()
        view.interaction.edit_original_response.reset_mock()
        await view.on_timeout()
        view.interaction.edit_original_response.assert_not_awaited()

    _run(scenario)


def test_preview_escapes_symbols_and_fits_even_when_they_are_many():
    submission = QuizSubmission(AsyncMock())
    submission.inputs = ANSWER | {"question": "__init__"}
    assert r"\_\_init\_\_" in submission.build_preview().description

    submission.inputs = {
        field.key: "*" * field.max_chars
        for form in (QUESTION_FORM, ANSWER_FORM)
        for field in form.fields
    } | {f"wrong{i}": "*" * (MAX_CHOICE_CHARS - i) for i in (1, 2, 3)}
    assert len(submission.build_preview().description) <= 4096
    # 省略するのは確認用の表示だけで、投稿する内容は変わらない
    assert submission.build_quiz().explanation == submission.inputs["explanation"]
