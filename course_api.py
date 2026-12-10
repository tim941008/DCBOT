import logging
import os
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
        # 本機 VM 直連出站會被攔截，aiohttp 不會自己讀 proxy 環境變數，
        # 必須明確傳 proxy，否則會 SSL WRONG_VERSION_NUMBER、查課永遠回空。
        # proxy 取自環境變數（服務檔設的是無認證的 egress proxy），不寫死在程式裡。
        proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or os.environ.get("http_proxy") or os.environ.get("HTTP_PROXY")
        _session = aiohttp.ClientSession(
            connector=connector,
            headers=headers,
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=60, connect=30, sock_read=60)
        )
    return _session

async def close_course_api_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None

async def fetch_course_data(payload: dict, timeout: float | None = None) -> list[dict]:
    """呼叫查課 API。同一課號拆成多筆（不同時段）的資料會合併成一筆。

    timeout：覆寫單次請求逾時秒數（拉全部課程約需 100 秒，預設 60 秒不夠）。
    """
    from course_search import merge_course_rows

    try:
        session = await get_course_api_session()
        request_kwargs = {}
        if timeout:
            request_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=timeout)
        # 注意：走代理時不能再傳 ssl=False，否則會 Server disconnected。
        # connector 已經用 CERT_NONE 的 context，夠用了。
        async with session.post(COURSE_API_URL, json=payload, **request_kwargs) as response:
            if response.status == 200:
                data = await response.json(content_type=None)
                print(f"DEBUG: API 成功，回傳筆數: {len(data) if isinstance(data, list) else 0}")
                return merge_course_rows(data) if isinstance(data, list) else []
            else:
                text = await response.text()
                print(f"DEBUG: API 失敗，狀態碼: {response.status}, 內容: {text}")
                return []
    except Exception as e:
        print(f"DEBUG: 非同步請求異常: {e}")
        return []