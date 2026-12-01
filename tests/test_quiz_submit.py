import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from libs.quiz import USER_QUIZ_LABEL, make_user_quiz
from views.quiz_submit import STEPS, TIMEOUT_SECONDS, QuizSubmission, StepModal

QUESTION, ANSWER, WRONG, EXPLANATION = STEPS
ANSWERS = {
    "question": ["日本で一番高い山は？"],
    "answer": ["富士山"],
    "wrong_answers": ["北岳", "奥穂高岳", "槍ヶ岳"],
    "explanation": ["標高は3,776mです。\n静岡県と山梨県にあります。"],
}


def _interaction(has_message=True):
    interaction = MagicMock(spec=discord.Interaction)
    interaction.message = MagicMock() if has_message else None
    interaction.response = MagicMock(
        send_modal=AsyncMock(),
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
        defer=AsyncMock(),
    )
    interaction.edit_original_response = AsyncMock()
    return interaction


def _labels(submission):
    return [button.label for button in submission.view.children]


async def _press(submission, label):
    """ボタンを押す(Discordと同じく、先に操作してよいかを確認する)。"""
    view = submission.view
    interaction = _interaction()
    button = next(b for b in view.children if b.label == label)
    if await view.interaction_check(interaction):
        await button.callback(interaction)
    return interaction


async def _fill(modal, values, has_message=True):
    """入力欄に入力して送信する。"""
    for field, value in zip(modal.fields, values, strict=True):
        field._value = value
    interaction = _interaction(has_message)
    await modal.on_submit(interaction)
    return interaction


async def _fill_all(save):
    """コマンドを打ってから、確認画面が出るまで進める。"""
    submission = QuizSubmission(save)
    command = _interaction(has_message=False)
    await submission.start(command)
    modal = command.response.send_modal.await_args.args[0]
    await _fill(modal, ANSWERS["question"], has_message=False)
    for step in STEPS[1:]:
        pressed = await _press(submission, "入力する")
        await _fill(pressed.response.send_modal.await_args.args[0], ANSWERS[step.key])
    return submission


def _run(scenario):
    return asyncio.run(scenario())


def test_questions_are_asked_one_at_a_time_in_order():
    async def scenario():
        submission = QuizSubmission(AsyncMock())

        # コマンドを打つと、すぐに問題文の入力欄が開く
        command = _interaction(has_message=False)
        await submission.start(command)
        modal = command.response.send_modal.await_args.args[0]
        assert modal.title == "まず問題文をください"

        # 答えが見えないように、最初の返信は本人にだけ見せる
        first = await _fill(modal, ANSWERS["question"], has_message=False)
        sent = first.response.send_message.await_args.kwargs
        assert sent["ephemeral"] is True
        assert "次に正解をください" in sent["content"]

        # そのあとは、同じメッセージを書き換えながら進む
        for step, next_text in (
            (ANSWER, "不正解の選択肢を3つください"),
            (WRONG, "最後に解説をください"),
            (EXPLANATION, "この内容で投稿しますか"),
        ):
            pressed = await _press(submission, "入力する")
            modal = pressed.response.send_modal.await_args.args[0]
            assert modal.title == step.prompt
            assert len(modal.fields) == len(step.labels)
            shown = await _fill(modal, ANSWERS[step.key])
            assert next_text in shown.response.edit_message.await_args.kwargs["content"]
            shown.response.send_message.assert_not_awaited()

        embed = submission.build_embed().description
        for values in ANSWERS.values():
            for value in values:
                assert value in embed

    _run(scenario)


def test_quiz_is_saved_only_after_confirmation():
    save = AsyncMock(return_value=3)

    async def scenario():
        submission = await _fill_all(save)
        save.assert_not_awaited()
        return await _press(submission, "投稿する")

    interaction = _run(scenario)

    save.assert_awaited_once()
    quiz = save.await_args.args[0]
    assert quiz.question == ANSWERS["question"][0]
    assert quiz.choices[quiz.correct] == "富士山"
    assert sorted(quiz.choices) == sorted(ANSWERS["answer"] + ANSWERS["wrong_answers"])
    assert quiz.explanation == ANSWERS["explanation"][0]
    assert quiz.genre == USER_QUIZ_LABEL
    message = interaction.edit_original_response.await_args.kwargs
    assert "出題待ち: 3問" in message["content"]
    assert message["view"] is None


def test_answer_position_is_random():
    positions = {
        make_user_quiz("問題", "正解", ["a", "b", "c"], "解説").correct for _ in range(200)
    }

    assert positions == {0, 1, 2, 3}


def test_saving_twice_is_prevented():
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def save(quiz):
            started.set()
            await release.wait()
            return 1

        save_mock = AsyncMock(side_effect=save)
        submission = await _fill_all(save_mock)
        first = asyncio.create_task(_press(submission, "投稿する"))
        await started.wait()
        second = await _press(submission, "投稿する")
        release.set()
        await first

        save_mock.assert_awaited_once()
        assert "終わっています" in second.response.send_message.await_args.args[0]

    _run(scenario)


def test_input_is_kept_when_saving_fails():
    save = AsyncMock(side_effect=[RuntimeError("db down"), 1])

    async def scenario():
        submission = await _fill_all(save)
        failed = await _press(submission, "投稿する")
        assert (
            "保存できませんでした" in failed.edit_original_response.await_args.kwargs["content"]
        )
        # 保存中に時間切れになっていても、新しいボタンでもう一度押せる
        assert failed.edit_original_response.await_args.kwargs["view"] is submission.view
        assert not submission.view.is_finished()
        return await _press(submission, "投稿する")

    interaction = _run(scenario)

    assert "投稿しました" in interaction.edit_original_response.await_args.kwargs["content"]
    assert save.await_count == 2


@pytest.mark.parametrize(
    ("step", "inputs", "message"),
    [
        (ANSWER, ["  "], "空欄"),
        (WRONG, ["北岳", " 富士山 ", "槍ヶ岳"], "同じ選択肢"),
        (WRONG, ["Alps", "ALPS", "槍ヶ岳"], "同じ選択肢"),
    ],
)
def test_invalid_input_is_asked_again_without_losing_it(step, inputs, message):
    async def scenario():
        submission = QuizSubmission(AsyncMock())
        for done in STEPS[: STEPS.index(step)]:
            assert submission.accept(done, ANSWERS[done.key]) is None

        interaction = await _fill(StepModal(submission, step), inputs)

        content = interaction.response.edit_message.await_args.kwargs["content"]
        assert message in content
        assert step.prompt in content
        # もう一度開くと、さっき入力した内容が残っている
        stripped = [text.strip() for text in inputs]
        assert [field.value for field in StepModal(submission, step).fields] == stripped

    _run(scenario)


def test_blank_first_question_is_asked_again():
    async def scenario():
        submission = QuizSubmission(AsyncMock())
        interaction = await _fill(StepModal(submission, QUESTION), [" "], has_message=False)

        sent = interaction.response.send_message.await_args.kwargs
        assert "空欄" in sent["content"] and QUESTION.prompt in sent["content"]
        assert "embed" not in sent
        assert _labels(submission) == ["入力する", "やめる"]

    _run(scenario)


def test_each_item_can_be_fixed_before_submitting():
    save = AsyncMock(return_value=1)

    async def scenario():
        submission = await _fill_all(save)
        assert set(_labels(submission)) == {
            "投稿する",
            "やめる",
            *(f"{step.name}を直す" for step in STEPS),
        }

        pressed = await _press(submission, "問題文を直す")
        modal = pressed.response.send_modal.await_args.args[0]
        assert modal.fields[0].value == ANSWERS["question"][0]
        await _fill(modal, ["直した問題文"])

        # 直す途中で重複しても、前の内容のまま投稿できる
        pressed = await _press(submission, "正解を直す")
        shown = await _fill(pressed.response.send_modal.await_args.args[0], ["北岳"])
        assert "同じ選択肢" in shown.response.edit_message.await_args.kwargs["content"]
        await _press(submission, "投稿する")

    _run(scenario)

    quiz = save.await_args.args[0]
    assert quiz.question == "直した問題文"
    assert quiz.choices[quiz.correct] == "富士山"


def test_cancelled_submission_cannot_be_continued():
    save = AsyncMock()

    async def scenario():
        submission = await _fill_all(save)
        opened = StepModal(submission, QUESTION)  # 開いたままの入力欄
        cancelled = await _press(submission, "やめる")
        assert cancelled.response.edit_message.await_args.kwargs["view"] is None

        late = await _fill(opened, ["あとから送信"])
        assert "終わっています" in late.response.send_message.await_args.args[0]

    _run(scenario)

    save.assert_not_awaited()


def test_success_is_shown_even_if_the_count_is_unknown():
    async def scenario():
        submission = await _fill_all(AsyncMock(return_value=None))
        return await _press(submission, "投稿する")

    content = _run(scenario).edit_original_response.await_args.kwargs["content"]
    assert "投稿しました" in content
    assert "出題待ち" not in content


def test_pressing_buttons_does_not_extend_the_deadline():
    # 画面を書き換えられる期限(表示から15分)は、ボタンを押しても延びない
    async def scenario():
        with patch("views.quiz_submit.time.monotonic", return_value=1000) as now:
            submission = await _fill_all(AsyncMock())
            assert submission.view.timeout == TIMEOUT_SECONDS
            now.return_value += 600
            await _press(submission, "問題文を直す")
            assert submission.view.timeout == TIMEOUT_SECONDS - 600

    _run(scenario)


def test_open_form_can_still_be_submitted_after_the_timeout():
    async def scenario():
        submission = await _fill_all(AsyncMock())
        pressed = await _press(submission, "解説を直す")
        await submission.view.on_timeout()

        modal = pressed.response.send_modal.await_args.args[0]
        shown = await _fill(modal, ["時間をかけて書いた解説"])

        assert submission.values["explanation"] == ["時間をかけて書いた解説"]
        assert "投稿しますか" in shown.response.edit_message.await_args.kwargs["content"]
        assert not submission.view.is_finished()

    _run(scenario)


def test_preview_escapes_symbols_and_fits_even_when_they_are_many():
    submission = QuizSubmission(AsyncMock())
    assert submission.accept(QUESTION, ["__init__"]) is None
    assert r"\_\_init\_\_" in submission.build_embed().description

    for step in STEPS:
        inputs = ["*" * (step.max_chars - i) for i in range(len(step.labels))]
        if step is ANSWER:
            inputs = ["_" * step.max_chars]
        assert submission.accept(step, inputs) is None
    assert len(submission.build_embed().description) <= 4096
    # 省略するのは確認用の表示だけで、投稿する内容は変わらない
    assert submission.build_quiz().explanation == "*" * EXPLANATION.max_chars


def test_timeout_tells_the_user_to_start_over():
    async def scenario():
        submission = await _fill_all(AsyncMock())
        view = submission.view
        await view.on_timeout()
        return submission, view

    submission, view = _run(scenario)

    assert not submission.closed  # 開いている入力欄からは続けられる
    content = view.interaction.edit_original_response.await_args.kwargs["content"]
    assert "時間切れ" in content


def test_timeout_does_not_overwrite_the_result():
    async def scenario():
        submission = await _fill_all(AsyncMock(return_value=1))
        view = submission.view
        await _press(submission, "投稿する")
        await view.on_timeout()
        return view

    _run(scenario).interaction.edit_original_response.assert_not_awaited()


def test_screens_fit_in_discord_limits():
    async def scenario():
        submission = QuizSubmission(AsyncMock())
        for step in STEPS:
            modal = StepModal(submission, step)
            assert len(modal.title) <= 45
            assert len(modal.children) <= 5
            assert all(len(label) <= 45 for label in step.labels)
            modal.to_dict()  # Discordに送る形に変換できる
            inputs = [str(i) + "あ" * (step.max_chars - 1) for i in range(len(step.labels))]
            if step is ANSWER:
                inputs = ["い" * step.max_chars]
            assert submission.accept(step, inputs) is None
            assert len(submission.build_embed().description) <= 4096
        await submission.show(_interaction())
        # ボタンは1行に5個まで
        assert all(len(row["components"]) <= 5 for row in submission.view.to_components())

    _run(scenario)
