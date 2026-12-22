"""Gemini(generateContent)の共通呼び出し。モデルを順に試し、最初に成功した結果を返す。"""

import logging
import os
from collections.abc import Callable, Sequence

from libs.http_client import HTTPClient

logger = logging.getLogger(__name__)

# 主モデルが失敗したら、この順で次のモデルを1回だけ試す。
# 429(クォータ超過)はモデルごと・1分単位の制限なので、同じモデルに再試行しても
# 成功する見込みは薄く、クォータを追加で消費するだけになる。モデルを変えれば
# 別のクォータ枠になるため、503(一時的な過負荷)にも429にも効く。
#
# gemini-4-hydrogen(2026年11月12日リリースのGemini 4の高速版。3.8-flashの後継)を主モデルにする。
# リリース直後のモデルは需要過多で503が頻発しやすい(2026年9月の3.8-flashでも同様だった)ため、
# 実績のある3.8-flashと、軽量で別のGPU枠のため影響を受けにくい3.5-flash-liteへ順に落とす。
# gemini-2.5-flash は2026年12月1日に廃止(3.5-flash-liteへ自動転送)されるため外した。
GEMINI_MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]
# クイズの作り置きで使うモデル。gemini-helium(2026年12月18日に正式公開)を最初に試す。
# 公開直後で503やタイムアウトが多いため、待たせられない処理(/dic や朝の雑学)では使わない。
STOCK_MODELS = ["gemini-helium", *GEMINI_MODELS]
# 作り置きに余裕があるときに使う、軽量モデル(flash-lite)を除いたモデル
PREFERRED_MODELS = STOCK_MODELS[:-1]


async def generate[T](
    prompt: str,
    parse: Callable[[str], T] = lambda text: text,
    *,
    json_schema: dict | None = None,
    timeout: float = 120,
    models: Sequence[str] | None = None,
) -> tuple[T, str]:
    """Geminiで生成し、(parseの結果, 実際に使ったモデル名) を返す。

    models(省略時は GEMINI_MODELS)の先頭から順に1回ずつ試す。parse が例外を出した場合(出力の形式が
    おかしい場合)も、そのモデルの失敗として次のモデルを試す。
    retry_transient(libs.http_client)はこのパスには適用していない。同じモデルへの
    多重リトライは、失敗のたびに次のモデルへ切り替えるこの仕組みと二重にかかると、
    短時間に大量のリクエストが飛んでクォータを消費してしまうため(過去に実際に発生した。
    詳細は GEMINI_MODELS の説明を参照)。
    """
    models = GEMINI_MODELS if models is None else models
    if not models:
        raise ValueError("GEMINI_MODELS が空です")

    body: dict = {"contents": [{"parts": [{"text": prompt}]}]}
    if json_schema is not None:
        # responseSchema / _responseJsonSchema は非推奨になったため、responseFormat を使う。
        body["generationConfig"] = {
            "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": json_schema}}
        }

    last_error: Exception | None = None
    for model in models:
        try:
            return parse(await _generate_with_model(model, body, timeout)), model
        except Exception as e:
            last_error = e
            logger.warning("Gemini(%s) failed, trying next model: %s", model, e)
    raise last_error


async def _generate_with_model(model: str, body: dict, timeout: float) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    res = await HTTPClient().post(
        url,
        headers={
            "x-goog-api-key": os.environ["GEMINI_API_KEY"],
            "Content-Type": "application/json",
        },
        json=body,
        timeout=timeout,
    )
    candidate = res["candidates"][0]
    if candidate.get("finishReason") == "MAX_TOKENS":
        raise ValueError(f"Geminiの出力がMAX_TOKENSで途切れました({model})")
    # 思考(thought)パートが混ざる場合に備え、本文のテキストだけを連結する。
    parts = candidate["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise ValueError(f"Geminiの出力に本文がありません({model})")
    return text
