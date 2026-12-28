"""Discord 上傳檔案解析模組：支援圖片、PDF、DOCX 與各類純文字／程式碼檔案。"""
from __future__ import annotations

from dataclasses import dataclass
import io
from pathlib import Path
from typing import Literal
import xml.etree.ElementTree as ET
import zipfile

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_TEXT_CHARS = 30_000

IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
ALLOWED_IMAGE_MIMES = set(IMAGE_MIME_TYPES.values())

TEXT_EXTENSIONS: set[str] = {
    ".txt",
    ".md",
    ".markdown",
    ".csv",
    ".tsv",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".py",
    ".java",
    ".c",
    ".cpp",
    ".cc",
    ".h",
    ".hpp",
    ".cs",
    ".go",
    ".rs",
    ".rb",
    ".php",
    ".sql",
    ".sh",
    ".ps1",
    ".bat",
    ".ini",
    ".toml",
    ".cfg",
    ".conf",
    ".log",
    ".tex",
    ".r",
    ".m",
}

SUPPORTED_FILE_DESCRIPTION = "PDF、DOCX、TXT、MD、CSV、JSON、YAML、程式碼（.py/.js/.c/.cpp/.java 等）或圖片（PNG/JPG/WebP/GIF）"


class UnsupportedFileError(ValueError):
    """檔案格式不支援、過大或內容無法解析時拋出。"""


@dataclass(frozen=True)
class ParsedAttachment:
    kind: Literal["image", "pdf", "text"]
    filename: str
    mime_type: str
    raw_bytes: bytes | None = None
    text_content: str = ""
    truncated: bool = False


def _clean_content_type(content_type: str | None) -> str:
    return (content_type or "").split(";")[0].strip().lower()


def _decode_text_bytes(data: bytes) -> str:
    """依序嘗試 UTF-8 / UTF-8-SIG / CP950(Big5) / UTF-16 解碼文字檔。"""
    for encoding in ("utf-8-sig", "utf-8", "cp950", "big5", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def is_image_attachment(filename: str, content_type: str | None = None) -> bool:
    """依檔名或 MIME 類型判斷附件是否為圖片（供下載前預檢大小上限）。"""
    ext = Path((filename or "").strip()).suffix.lower()
    mime = _clean_content_type(content_type)
    return mime in ALLOWED_IMAGE_MIMES or ext in IMAGE_MIME_TYPES


def get_attachment_size_limit(filename: str, content_type: str | None = None) -> tuple[int, str]:
    """回傳該附件適用的位元組上限與可讀標籤。"""
    if is_image_attachment(filename, content_type):
        return MAX_IMAGE_BYTES, "8 MB"
    return MAX_FILE_BYTES, "15 MB"


def _extract_paragraph_text(para: ET.Element, ns: dict[str, str]) -> str:
    texts = [node.text for node in para.findall(".//w:t", ns) if node.text]
    return "".join(texts).strip()


def _extract_docx_text(data: bytes) -> str:
    """使用內建 zipfile + XML 解析 .docx 段落與表格文字（以 ` | ` 分隔表格儲存格）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if "word/document.xml" not in zf.namelist():
                raise UnsupportedFileError("無法解析 DOCX 內容（找不到 word/document.xml）。")
            xml_bytes = zf.read("word/document.xml")
    except zipfile.BadZipFile as exc:
        raise UnsupportedFileError("DOCX 檔案已損毀或格式不正確。") from exc

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise UnsupportedFileError("DOCX XML 內容無法解析。") from exc

    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    body = root.find("w:body", ns)
    if body is None:
        return ""

    lines: list[str] = []
    for child in body:
        tag = child.tag
        if tag == f"{w_ns}p":
            line = _extract_paragraph_text(child, ns)
            if line:
                lines.append(line)
        elif tag == f"{w_ns}tbl":
            for row in child.findall("w:tr", ns):
                cells: list[str] = []
                for cell in row.findall("w:tc", ns):
                    cell_parts = [
                        _extract_paragraph_text(p, ns)
                        for p in cell.findall(".//w:p", ns)
                    ]
                    cell_text = " ".join(part for part in cell_parts if part).strip()
                    cells.append(cell_text)
                if any(cells):
                    lines.append(" | ".join(cells))
    return "\n".join(lines)


def _truncate_text(text: str, max_chars: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(normalized) <= max_chars:
        return normalized, False
    return normalized[:max_chars], True


def parse_uploaded_file(
    filename: str,
    data: bytes,
    *,
    content_type: str | None = None,
    max_text_chars: int = MAX_TEXT_CHARS,
) -> ParsedAttachment:
    """依檔名與 MIME 類型解析上傳的附件內容。"""
    safe_name = (filename or "uploaded_file").strip()
    ext = Path(safe_name).suffix.lower()
    mime = _clean_content_type(content_type)

    # 1. 圖片
    if mime in ALLOWED_IMAGE_MIMES or ext in IMAGE_MIME_TYPES:
        if len(data) > MAX_IMAGE_BYTES:
            raise UnsupportedFileError("圖片大小超過 8 MB 上限，請壓縮後再上傳。")
        resolved_mime = mime if mime in ALLOWED_IMAGE_MIMES else IMAGE_MIME_TYPES[ext]
        return ParsedAttachment(
            kind="image",
            filename=safe_name,
            mime_type=resolved_mime,
            raw_bytes=data,
        )

    if len(data) > MAX_FILE_BYTES:
        raise UnsupportedFileError("檔案大小超過 15 MB 上限，請縮小檔案後再上傳。")

    # 2. PDF（由 Gemini 原生多模態直接讀取）
    if mime == "application/pdf" or ext == ".pdf":
        if not data.startswith(b"%PDF"):
            raise UnsupportedFileError("PDF 檔案標頭不正確，請確認是否為有效的 PDF 檔案。")
        return ParsedAttachment(
            kind="pdf",
            filename=safe_name,
            mime_type="application/pdf",
            raw_bytes=data,
        )

    # 3. DOCX
    if (
        ext == ".docx"
        or mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ):
        extracted = _extract_docx_text(data)
        if not extracted:
            raise UnsupportedFileError("DOCX 檔案中沒有可讀取的文字內容。")
        text, truncated = _truncate_text(extracted, max_chars=max_text_chars)
        return ParsedAttachment(
            kind="text",
            filename=safe_name,
            mime_type="text/plain",
            text_content=text,
            truncated=truncated,
        )

    # 4. 純文字 / CSV / JSON / Markdown / 程式碼
    if ext in TEXT_EXTENSIONS or mime.startswith("text/") or mime in {"application/json", "application/xml"}:
        decoded = _decode_text_bytes(data)
        if not decoded.strip():
            raise UnsupportedFileError("檔案內容是空的，沒有可讀取的文字。")
        text, truncated = _truncate_text(decoded, max_chars=max_text_chars)
        return ParsedAttachment(
            kind="text",
            filename=safe_name,
            mime_type=mime or "text/plain",
            text_content=text,
            truncated=truncated,
        )

    raise UnsupportedFileError(f"目前不支援此檔案格式（`{ext or mime or '未知'}`）。支援：{SUPPORTED_FILE_DESCRIPTION}。")
