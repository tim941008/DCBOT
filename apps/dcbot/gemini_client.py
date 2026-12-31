import asyncio
import json
import logging
from typing import Any

from google import genai
from google.genai import types

from config import GEMINI_API_KEY, GEMINI_MODEL
from course_search import CATEGORY_PREFIX_RULES, parse_query_rules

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


# /聊 聊天專用快模型順序：flash-lite 優先，思考型 gemini-4-hydrogen 只當最後 fallback。
# 主機 GEMINI_MODEL 若設成 hydrogen，一般功能維持原順序，聊天路徑不受影響（不動 .env）。
CHAT_FAST_MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
]


def build_chat_model_list(configured: str | None = None) -> list[str]:
    """聊天模型清單：快模型在前、hydrogen 永遠最後。

    configured（主機 GEMINI_MODEL）若是非 hydrogen 的自訂模型，排在快模型之後、
    hydrogen 之前；若就是 hydrogen，不會被拉到前面。
    """
    name = (configured if configured is not None else GEMINI_MODEL or "")
    name = name.replace("models/", "").strip()
    ordered = [m for m in CHAT_FAST_MODELS if m != "gemini-4-hydrogen"]
    if name and name not in ordered and name != "gemini-4-hydrogen":
        ordered.append(name)
    ordered.append("gemini-4-hydrogen")
    return ordered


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
        attachments: list[tuple[bytes, str]] | None = None,
    ):
        parts: list[Any] = [prompt]
        if image_bytes and image_mime_type:
            parts.append(types.Part.from_bytes(data=image_bytes, mime_type=image_mime_type))
        for raw_bytes, mime_type in attachments or []:
            if raw_bytes and mime_type:
                parts.append(types.Part.from_bytes(data=raw_bytes, mime_type=mime_type))
        return parts if len(parts) > 1 else prompt

    async def generate_with_fallback(
        self,
        prompt: str,
        *,
        image_bytes: bytes | None = None,
        image_mime_type: str | None = None,
        attachments: list[tuple[bytes, str]] | None = None,
    ) -> str:
        """嘗試用當前模型，遇到限流／過載／不可用時自動切換下一個免費模型。"""
        if not self.client:
            logger.error("GEMINI_API_KEY 未設定，無法呼叫 Gemini API。")
            return ""

        contents = self._build_contents(
            prompt,
            image_bytes=image_bytes,
            image_mime_type=image_mime_type,
            attachments=attachments,
        )

        response = await self.generate_content_with_fallback(contents)
        if response is None:
            return ""
        return response.text.strip() if getattr(response, "text", None) else ""

    async def generate_content_with_fallback(
        self,
        contents: Any,
        *,
        system_instruction: str | None = None,
        tools: list[Any] | None = None,
        thinking_budget: int | None = 512,
        models: list[str] | None = None,
        tool_config: Any | None = None,
    ) -> Any | None:
        """原始 generate_content（含 system instruction／function calling 工具）。

        沿用模型 fallback 慣例：限流／過載／不可用時切下一個模型。
        thinking_budget 預設壓低（聊天查詢不需要長思考，延遲差很多）；
        模型不支援時自動拿掉重試。全部失敗回傳 None。

        models 指定時（/聊 快模型清單）每次從清單第一個開始試，不讀寫
        current_model_idx，不影響其他功能的模型輪替；fallback 也不 sleep。
        tool_config 可強制第一輪工具呼叫（mode=ANY）；模型不支援時拿掉重試。
        """
        if not self.client:
            logger.error("GEMINI_API_KEY 未設定，無法呼叫 Gemini API。")
            return None

        def _make_config(with_thinking: bool, with_tool_config: bool):
            if not (system_instruction or tools or with_thinking or with_tool_config):
                return None
            return types.GenerateContentConfig(
                system_instruction=system_instruction or None,
                tools=tools or None,
                tool_config=tool_config if with_tool_config else None,
                thinking_config=(
                    types.ThinkingConfig(thinking_budget=thinking_budget)
                    if with_thinking and thinking_budget is not None
                    else None
                ),
            )

        with_thinking = True
        with_tool_config = tool_config is not None
        config = _make_config(with_thinking, with_tool_config)

        explicit_models = [m for m in (models or []) if m]
        model_idx = 0
        # +2 給 thinking／tool_config 不支援時的同模型重試
        attempts = (len(explicit_models) if explicit_models else len(self.models)) + 2
        for _ in range(attempts):
            if explicit_models:
                if model_idx >= len(explicit_models):
                    break
                model_name = explicit_models[model_idx]
            else:
                model_name = self.models[self.current_model_idx]
            try:
                kwargs: dict[str, Any] = {"model": model_name, "contents": contents}
                if config is not None:
                    kwargs["config"] = config
                response = await asyncio.to_thread(
                    self.client.models.generate_content,
                    **kwargs,
                )
                self.last_successful_model = model_name
                return response
            except Exception as e:
                error_str = str(e).upper()
                if "THINKING" in error_str and with_thinking:
                    # 模型不支援 thinking 設定：拿掉後同模型重試一次
                    logger.warning("模型 %s 不支援 thinking 設定，拿掉重試", model_name)
                    with_thinking = False
                    config = _make_config(with_thinking, with_tool_config)
                    continue
                if with_tool_config and any(
                    token in error_str
                    for token in ("TOOL_CONFIG", "FUNCTION_CALLING", "ALLOWED_FUNCTION")
                ):
                    # 模型不支援強制工具呼叫：拿掉後同模型重試（退回自動判斷）
                    logger.warning("模型 %s 不支援 tool_config，拿掉重試", model_name)
                    with_tool_config = False
                    config = _make_config(with_thinking, with_tool_config)
                    continue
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
                    if explicit_models:
                        model_idx += 1
                    else:
                        self.current_model_idx = (self.current_model_idx + 1) % len(self.models)
                        await asyncio.sleep(1)
                    continue
                logger.exception("發生不可恢復的 Gemini API 錯誤: %s", e)
                break
        return None


def extract_function_calls(response: Any) -> list[dict[str, Any]]:
    """從 generate_content 回應取出 function calls：[{name, args, id}]。"""
    calls: list[dict[str, Any]] = []
    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            fc = getattr(part, "function_call", None)
            if fc is not None and getattr(fc, "name", ""):
                calls.append(
                    {
                        "name": str(fc.name),
                        "args": dict(getattr(fc, "args", None) or {}),
                        "id": getattr(fc, "id", None),
                    }
                )
    if not calls:
        # 部分 SDK 版本提供 response.function_calls 便捷屬性
        for fc in getattr(response, "function_calls", None) or []:
            if getattr(fc, "name", ""):
                calls.append(
                    {
                        "name": str(fc.name),
                        "args": dict(getattr(fc, "args", None) or {}),
                        "id": getattr(fc, "id", None),
                    }
                )
    return calls


def extract_response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if text:
        return str(text).strip()
    parts_text: list[str] = []
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            if getattr(part, "text", None):
                parts_text.append(str(part.text))
    return "\n".join(parts_text).strip()


manager = GeminiManager()


def get_active_gemini_model() -> str:
    return manager.last_successful_model or manager.current_model


async def generate_text(
    prompt: str,
    *,
    image_bytes: bytes | None = None,
    image_mime_type: str | None = None,
    attachments: list[tuple[bytes, str]] | None = None,
) -> str:
    """bot.py 呼叫的統一介面，支援純文字、圖片與 PDF 等多模態附件輸入。"""
    return await manager.generate_with_fallback(
        prompt,
        image_bytes=image_bytes,
        image_mime_type=image_mime_type,
        attachments=attachments,
    )


async def parse_course_query(nl_query: str) -> dict[str, Any]:
    """將使用者自然語言查課需求解析為結構化條件 JSON。"""
    rule_parsed = parse_query_rules(nl_query)
    # 若為純課號或單純關鍵字（不含時間／篩選詞），直接走規則解析即可，省下 LLM 延遲與額度
    if rule_parsed.get("course_no") and not rule_parsed.get("course_name"):
        return rule_parsed

    instruction = (
        "你是一個臺科大課程查詢解析器。請將使用者查詢轉為 JSON。\n"
        "請嚴格遵守欄位定義：\n"
        "- course_no: 課號（例如 CS3001301），若無則留空字串。\n"
        "- course_name: 課程名稱關鍵字（不要包含「通識」「體育」「體育課」「外語」「英文授課」「不衝堂」「有空位」「週三下午」等類別或篩選詞），若無則留空字串。\n"
        "- course_teacher: 教師姓名，若無則留空字串。\n"
        "- code_prefixes: 課號前綴列表，例如找體育課填 ['PE']、找外語課填 ['FE', 'FL']，若無則留空列表 []。\n"
        "- day: 星期代碼 (M, T, W, R, F, S, U)。週一=M, 週二=T, 週三=W, 週四=R, 週五=F, 週六=S, 週日=U。若無則留空字串。\n"
        "- period_type: 節次分類，僅能輸出 ['morning', 'afternoon', 'evening', 'none']。\n"
        "  - morning: 早上 (1-4節)\n"
        "  - afternoon: 下午 (5-10節)\n"
        "  - evening: 晚上 (A-D節)\n"
        "- periods: 明確節次列表，例如 '67節' -> ['6', '7']，若無則留空列表 []。\n"
        "- only_general: 是否只找通識課 (true/false)。\n"
        "- english_taught: 是否只找英文／外語授課（EMI）課程 (true/false)。\n"
        "- dimension: 通識向度代碼（例如 A, B, C, D, E, F），若無則留空字串。\n"
        "- only_undergraduate: 是否只找大學部課程 (true/false)。\n"
        "- only_master: 是否只找研究所／碩博班課程 (true/false)。\n"
        "- exclude_conflicts: 使用者是否要求「不衝堂 / 空堂 / 避開我的課」(true/false)。\n"
        "- only_available: 使用者是否要求「有空位 / 還有名額 / 未額滿」(true/false)。\n"
        "規則：\n"
        "- 若只提到星期幾，day 填入代碼，period_type 填 'none'。\n"
        "- 若使用者沒提到節次範圍，period_type 填 'none'。\n"
        "- 若使用者找「體育」「體育課」「PE」，code_prefixes 填 ['PE']，course_name 留空（除非還有指定運動項目如「羽球」）。\n"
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
        english_taught = _as_bool(data.get("english_taught", False)) or _as_bool(data.get("foreign_language", False))
        raw_prefixes = data.get("code_prefixes", [])
        prefixes = [
            str(p).strip().upper()
            for p in (raw_prefixes if isinstance(raw_prefixes, list) else [])
            if str(p).strip()
        ]
        course_name = str(data.get("course_name", "") or "").strip()
        for rule_prefixes, extra_kw, pattern in CATEGORY_PREFIX_RULES:
            if pattern.search(course_name):
                for p in rule_prefixes:
                    if p not in prefixes:
                        prefixes.append(p)
                stripped = " ".join(pattern.sub(" ", course_name).split())
                course_name = f"{stripped} {extra_kw}".strip() if extra_kw else stripped
        for p in rule_parsed.get("code_prefixes", []):
            if p not in prefixes:
                prefixes.append(p)

        return {
            "course_no": str(data.get("course_no", "") or "").strip(),
            "course_name": course_name,
            "course_teacher": str(data.get("course_teacher", "") or "").strip(),
            "code_prefixes": prefixes,
            "day": str(data.get("day", "") or "").strip().upper(),
            "period_type": str(data.get("period_type", "none") or "none").strip().lower(),
            "periods": data.get("periods", []) if isinstance(data.get("periods", []), list) else [],
            "only_general": _as_bool(data.get("only_general", False)),
            "english_taught": english_taught,
            "foreign_language": english_taught,
            "dimension": str(data.get("dimension", "") or "").strip().upper(),
            "only_undergraduate": _as_bool(data.get("only_undergraduate", False)),
            "only_master": _as_bool(data.get("only_master", False)),
            "exclude_conflicts": _as_bool(data.get("exclude_conflicts", False)),
            "only_available": _as_bool(data.get("only_available", False)),
        }
    except Exception as e:
        logger.warning("Gemini 查詢解析失敗 (%s)，改用規則式解析器", e)
        return rule_parsed
