import asyncio
import json
import logging
from typing import Any

from google import genai
from google.genai import types

from config import GEMINI_API_KEY, GEMINI_MODEL

logger = logging.getLogger(__name__)

# 免費方案可用的文字 / 圖片理解模型優先順序（排除付費生圖與純語音 TTS 模型）
DEFAULT_FREE_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
]


def _build_model_list() -> list[str]:
    candidates: list[str] = []
    if GEMINI_MODEL:
        candidates.append(GEMINI_MODEL.replace("models/", "").strip())
    candidates.extend(DEFAULT_FREE_MODELS)

    deduped: list[str] = []
    for name in candidates:
        if name and name not in deduped:
            deduped.append(name)
    return deduped


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on", "是"}


class GeminiManager:
    def __init__(self):
        self.client = (
            genai.Client(api_key=GEMINI_API_KEY, http_options={"api_version": "v1"})
            if GEMINI_API_KEY
            else None
        )
        self.models = _build_model_list()
        self.current_model_idx = 0
        self.last_successful_model: str | None = None

    @property
    def current_model(self) -> str:
        if not self.models:
            return "未設定"
        return self.models[self.current_model_idx]

    def _build_contents(
        self,
        prompt: str,
        image_bytes: bytes | None = None,
        image_mime_type: str | None = None,
    ):
        if image_bytes and image_mime_type:
            return [
                prompt,
                types.Part.from_bytes(data=image_bytes, mime_type=image_mime_type),
            ]
        return prompt

    async def generate_with_fallback(
        self,
        prompt: str,
        *,
        image_bytes: bytes | None = None,
        image_mime_type: str | None = None,
    ) -> str:
        """嘗試用當前模型，遇到限流／過載／不可用時自動切換下一個免費模型。"""
        if not self.client:
            logger.error("GEMINI_API_KEY 未設定，無法呼叫 Gemini API。")
            return ""

        contents = self._build_contents(prompt, image_bytes=image_bytes, image_mime_type=image_mime_type)

        for _ in range(len(self.models)):
            model_name = self.models[self.current_model_idx]
            try:
                response = await asyncio.to_thread(
                    self.client.models.generate_content,
                    model=model_name,
                    contents=contents,
                )
                self.last_successful_model = model_name
                return response.text.strip() if response.text else ""
            except Exception as e:
                error_str = str(e).upper()
                retryable = any(
                    token in error_str
                    for token in (
                        "503",
                        "UNAVAILABLE",
                        "429",
                        "RESOURCE_EXHAUSTED",
                        "404",
                        "NOT_FOUND",
                        "403",
                        "PERMISSION_DENIED",
                        "DEADLINE_EXCEEDED",
                    )
                )
                if retryable:
                    logger.warning("模型 %s 無法使用或負載過高 (%s)，切換下一個模型...", model_name, e)
                    self.current_model_idx = (self.current_model_idx + 1) % len(self.models)
                    await asyncio.sleep(1)
                    continue
                logger.exception("發生不可恢復的 Gemini API 錯誤: %s", e)
                break
        return ""


manager = GeminiManager()


def get_active_gemini_model() -> str:
    return manager.last_successful_model or manager.current_model


async def generate_text(
    prompt: str,
    *,
    image_bytes: bytes | None = None,
    image_mime_type: str | None = None,
) -> str:
    """bot.py 呼叫的統一介面，支援純文字與圖片+文字輸入。"""
    return await manager.generate_with_fallback(
        prompt,
        image_bytes=image_bytes,
        image_mime_type=image_mime_type,
    )


async def parse_course_query(nl_query: str) -> dict[str, Any]:
    """將使用者自然語言查課需求解析為結構化條件 JSON。"""
    instruction = (
        "你是一個臺科大課程查詢解析器。請將使用者查詢轉為 JSON。\n"
        "請嚴格遵守欄位定義：\n"
        "- course_no: 課號（例如 CS3001301），若無則留空字串。\n"
        "- course_name: 課程名稱關鍵字（不要包含「通識」「英文」「不衝堂」「有空位」「週三下午」等篩選詞），若無則留空字串。\n"
        "- course_teacher: 教師姓名，若無則留空字串。\n"
        "- day: 星期代碼 (M, T, W, R, F, S, U)。週一=M, 週二=T, 週三=W, 週四=R, 週五=F, 週六=S, 週日=U。若無則留空字串。\n"
        "- period_type: 節次分類，僅能輸出 ['morning', 'afternoon', 'evening', 'none']。\n"
        "  - morning: 早上 (1-4節)\n"
        "  - afternoon: 下午 (5-10節)\n"
        "  - evening: 晚上 (A-D節)\n"
        "- periods: 明確節次列表，例如 '67節' -> ['6', '7']，若無則留空列表 []。\n"
        "- only_general: 是否只找通識課 (true/false)。\n"
        "- foreign_language: 是否只找英文／外語授課 (true/false)。\n"
        "- dimension: 通識向度代碼（例如 A, B, C, D, E, F），若無則留空字串。\n"
        "- only_undergraduate: 是否只找大學部課程 (true/false)。\n"
        "- only_master: 是否只找研究所／碩博班課程 (true/false)。\n"
        "- exclude_conflicts: 使用者是否要求「不衝堂 / 空堂 / 避開我的課」(true/false)。\n"
        "- only_available: 使用者是否要求「有空位 / 還有名額 / 未額滿」(true/false)。\n"
        "規則：\n"
        "- 若只提到星期幾，day 填入代碼，period_type 填 'none'。\n"
        "- 若使用者沒提到節次範圍，period_type 填 'none'。\n"
        "- 輸出請僅包含原始 JSON，禁止使用 Markdown 標記，禁止說明文字。\n\n"
        f"查詢: {nl_query}"
    )

    reply = await generate_text(instruction)

    try:
        start = reply.find("{")
        end = reply.rfind("}") + 1
        if start == -1 or end == 0:
            raise ValueError("找不到 JSON 結構")

        data = json.loads(reply[start:end])
        return {
            "course_no": str(data.get("course_no", "") or "").strip(),
            "course_name": str(data.get("course_name", "") or "").strip(),
            "course_teacher": str(data.get("course_teacher", "") or "").strip(),
            "day": str(data.get("day", "") or "").strip().upper(),
            "period_type": str(data.get("period_type", "none") or "none").strip().lower(),
            "periods": data.get("periods", []) if isinstance(data.get("periods", []), list) else [],
            "only_general": _as_bool(data.get("only_general", False)),
            "foreign_language": _as_bool(data.get("foreign_language", False)),
            "dimension": str(data.get("dimension", "") or "").strip().upper(),
            "only_undergraduate": _as_bool(data.get("only_undergraduate", False)),
            "only_master": _as_bool(data.get("only_master", False)),
            "exclude_conflicts": _as_bool(data.get("exclude_conflicts", False)),
            "only_available": _as_bool(data.get("only_available", False)),
        }
    except Exception as e:
        logger.error("JSON 解析失敗: %s | 回覆內容: %s", e, reply)
        return {
            "course_no": "",
            "course_name": nl_query.strip(),
            "course_teacher": "",
            "day": "",
            "period_type": "none",
            "periods": [],
            "only_general": False,
            "foreign_language": False,
            "dimension": "",
            "only_undergraduate": False,
            "only_master": False,
            "exclude_conflicts": False,
            "only_available": False,
        }
