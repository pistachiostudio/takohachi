"""Claude(Messages API)の共通呼び出し。"""

import logging
import os
from collections.abc import Callable

import anthropic

logger = logging.getLogger(__name__)

CLAUDE_MODEL = "claude-opus-5-6"
MAX_TOKENS = 16000


class NotConfiguredError(Exception):
    """ANTHROPIC_API_KEY が設定されていない。"""


def is_temporary(error: Exception) -> bool:
    """時間を空けて試し直せば成功しそうな失敗か。

    混雑や通信の失敗、出力の形式の間違いならTrue。APIキーの間違いや残高不足(400番台)ならFalse。
    """
    if isinstance(error, NotConfiguredError):
        return False
    if isinstance(error, anthropic.APIStatusError):
        return error.status_code in (408, 409, 429) or error.status_code >= 500
    return True


async def generate[T](
    prompt: str, parse: Callable[[str], T], *, json_schema: dict, timeout: float = 120
) -> tuple[T, str]:
    """Claudeで json_schema の形のJSONを生成し、(parseの結果, モデル名) を返す。

    失敗したら例外を出す(混雑などの一時的なエラーは、SDKが1回だけ再試行する)。
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise NotConfiguredError("ANTHROPIC_API_KEY が設定されていません")
    async with anthropic.AsyncAnthropic(
        api_key=api_key, timeout=timeout, max_retries=1
    ) as client:
        message = await client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": json_schema}},
        )
    logger.info(
        "Claude(%s): input %d, output %d tokens",
        CLAUDE_MODEL,
        message.usage.input_tokens,
        message.usage.output_tokens,
    )
    # 途中で切れた場合(max_tokens)や断られた場合(refusal)は、JSONとして使えない。
    if message.stop_reason != "end_turn":
        raise ValueError(f"Claudeの出力が完了しませんでした({message.stop_reason})")
    text = "".join(block.text for block in message.content if block.type == "text")
    return parse(text), CLAUDE_MODEL
