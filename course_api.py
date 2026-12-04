import logging
import aiohttp
import ssl
import urllib3
from config import COURSE_API_URL, COURSE_SEMESTER

# 關閉不必要的安全警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

# 全域 Session 管理
_session: aiohttp.ClientSession | None = None

def build_course_payload(
    course_no="",
    course_name="",
    course_teacher="",
    *,
    dimension="",
    foreign_language=0,
    only_general=0,
    only_master=0,
    only_undergraduate=0,
):
    return {
        "Semester": COURSE_SEMESTER,
        "CourseNo": course_no,
        "CourseName": course_name,
        "CourseTeacher": course_teacher,
        "Dimension": dimension,
        "CourseNotes": "",
        "ForeignLanguage": int(bool(foreign_language)),
        "OnlyGeneral": int(bool(only_general)),
        "OnleyNTUST": 0,
        "OnlyMaster": int(bool(only_master)),
        "OnlyUnderGraduate": int(bool(only_undergraduate)),
        "Language": "zh"
    }

def normalize_course_no(course_no: str) -> str:
    return course_no.strip().upper()

async def get_course_api_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        # 強制關閉 SSL 驗證，對齊測試腳本
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
        
        # 定義模擬瀏覽器的 Headers
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json"
        }
        
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        _session = aiohttp.ClientSession(
            connector=connector, 
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=60, connect=30, sock_read=60)
        )
    return _session

async def close_course_api_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None

async def fetch_course_data(payload: dict) -> list[dict]:
    try:
        session = await get_course_api_session()
        async with session.post(COURSE_API_URL, json=payload, ssl=False) as response:
            if response.status == 200:
                data = await response.json(content_type=None)
                print(f"DEBUG: API 成功，回傳筆數: {len(data)}")
                return data if isinstance(data, list) else []
            else:
                text = await response.text()
                print(f"DEBUG: API 失敗，狀態碼: {response.status}, 內容: {text}")
                return []
    except Exception as e:
        print(f"DEBUG: 非同步請求異常: {e}")
        return []