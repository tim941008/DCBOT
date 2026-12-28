import os
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
load_dotenv(ROOT_DIR / ".env")
load_dotenv(ROOT_DIR.parent.parent / ".env", override=False)

COURSE_API_URL = "https://querycourse.ntust.edu.tw/QueryCourse/api/courses"
COURSE_QUERY_URL = "https://querycourse.ntust.edu.tw/querycourse/#/"
COURSE_SELECTION_URL = "https://courseselection.ntust.edu.tw/Home/Index"
COURSE_SEMESTER = "1152"
MOODLE_BASE_URL = os.getenv("MOODLE_BASE_URL", "https://moodle2.ntust.edu.tw").rstrip("/")
MOODLE_ALLOWED_HOSTS = tuple(
    h.strip().lower()
    for h in os.getenv("MOODLE_ALLOWED_HOSTS", "moodle2.ntust.edu.tw").split(",")
    if h.strip()
)
MOODLE_CREDENTIAL_KEY = os.getenv("MOODLE_CREDENTIAL_KEY", "").strip()
ADMIN_NOTIFY_USER_ID = os.getenv("ADMIN_NOTIFY_USER_ID", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("Gemini_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "")
ENABLE_VOICE = os.getenv("ENABLE_VOICE", "true").strip().lower() not in {"0", "false", "no", "off"}


def get_proxy_url() -> str | None:
    """從標準環境變數讀取 HTTP/HTTPS 代理網址，供受限沙盒環境統一使用。"""
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return None


def is_voice_enabled() -> bool:
    """檢查語音功能是否啟用（純 HTTP 代理且封鎖 UDP 的沙盒可設 ENABLE_VOICE=false）。"""
    return os.getenv("ENABLE_VOICE", "true").strip().lower() not in {"0", "false", "no", "off"}


def get_env_variable(name: str, required: bool = True) -> str:
    value = os.getenv(name)
    if required and not value:
        raise RuntimeError(f"環境變數 {name} 未設定，請檢查 .env 檔案。")
    return value or ""
