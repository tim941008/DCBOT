import json
import logging
import asyncio
from typing import Dict
from google import genai

from config import GEMINI_API_KEY, GEMINI_MODEL

logger = logging.getLogger(__name__)
class GeminiManager:
    def __init__(self):
        # 初始化客戶端
        self.client = genai.Client(api_key=GEMINI_API_KEY, http_options={'api_version': 'v1'})
        # 定義模型清單：優先使用 flash，若失敗則切換至 pro
        self.models = ["gemini-3.8-flash",  "gemini-3.1-flash-lite","gemini-3.1-flash-lite","gemini-3.8-flash-tts"]
        self.current_model_idx = 0

    async def generate_with_fallback(self, prompt: str) -> str:
        """嘗試用當前模型，失敗則自動切換下一個"""
        
        # 最多嘗試所有可用模型
        for _ in range(len(self.models)):
            model_name = self.models[self.current_model_idx]
            try:
                # 執行呼叫 (這裡使用同步方法，但被包裝在非同步函式中)
                response = self.client.models.generate_content(
                    model=model_name.replace("models/", ""),
                    contents=prompt,
                )
                return response.text if response.text else ""
                
            except Exception as e:
                error_str = str(e).upper()
                # 偵測是否為負載過高或限流錯誤
                if "503" in error_str or "UNAVAILABLE" in error_str or "429" in error_str:
                    logger.warning(f"模型 {model_name} 負載過高 (錯誤: {e})，準備切換模型...")
                    
                    # 切換到下一個模型
                    self.current_model_idx = (self.current_model_idx + 1) % len(self.models)
                    
                    # 短暫冷卻後重試
                    await asyncio.sleep(2)
                    continue
                else:
                    logger.exception("發生不可恢復的 API 錯誤: %s", e)
                    break
        return ""

# 實例化管理員
manager = GeminiManager()

async def generate_text(prompt: str) -> str:
    """bot.py 呼叫的統一介面"""
    return await manager.generate_with_fallback(prompt)
# 1. 強制指定 API 版本為 'v1'，避免預設連到 v1beta


async def parse_course_query(nl_query: str) -> Dict[str, str]:
    """將使用者查詢解析為結構化 JSON (分類導向版本)"""
    
    instruction = (
        "你是一個課程查詢解析器。請將使用者查詢轉為 JSON。\n"
        "請嚴格遵守欄位定義：\n"
        "- course_no, course_name, course_teacher: 提取相關實體，若無則留空字串。\n"
        "- day: 星期代碼 (M, T, W, R, F, S, U)。若無則留空字串。\n，ex:禮拜五的課->F\n"
        "- period_type: 節次分類，僅能輸出 ['morning', 'afternoon', 'evening', 'none']。\n"
        "- periods: 節次數字列表，例如 '67節' -> ['6', '7']。若無則留空列表 []。\n"
        "  - morning: 包含早上 (1-4節)\n"
        "  - afternoon: 包含下午 (5-10節)\n"
        "  - evening: 包含晚上 (A-C節)\n"
        "規則:\n"
        "- 若只提到星期幾，day 填入代碼，period_type 填 'none'。\n"
        "- 若使用者沒提到節次範圍，period_type 填 'none'。\n"
        "- 輸出請僅包含原始 JSON，禁止使用 Markdown 標記，禁止說明文字。\n\n"
        f"查詢: {nl_query}"
    )

    reply = await generate_text(instruction)
    print(f"GPT 回覆: {reply}")  # Debug: 查看 GPT 回覆內容
    
    # --- 強力防呆解析區 (使用 find 定位 JSON) ---
    try:
        # 自動定位 JSON 的起始與結束，忽略任何前後綴廢話
        start = reply.find('{')
        end = reply.rfind('}') + 1
        if start == -1 or end == 0:
            raise ValueError("找不到 JSON 結構")
        
        data = json.loads(reply[start:end])
        print(f"解析後的資料: {data}")  # Debug: 查看解析後的資料
        # 回傳標準化結果
        return {
            "course_no": data.get("course_no", ""),
            "course_name": data.get("course_name", "") , 
            "course_teacher": data.get("course_teacher", ""),
            "day": data.get("day", ""),
            "period_type": data.get("period_type", "none"),
            "periods": data.get("periods", [])
        }
    except Exception as e:
        logger.error("JSON 解析失敗: %s | 回覆內容: %s", e, reply)
        # 失敗時採用基礎回傳，至少讓名稱不遺失
        return {
            "course_no": "", 
            "course_name": nl_query.strip(), 
            "course_teacher": "", 
            "day": "", 
            "period_type": "none",
            "periods": []
        }