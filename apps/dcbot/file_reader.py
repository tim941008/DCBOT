"""檔案解析模組：支援圖片、PDF、Office 文件、試算表、ZIP 目錄與純文字／程式碼。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import io
import re
from pathlib import Path
from typing import Literal
import xml.etree.ElementTree as ET
import zipfile

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 15 * 1024 * 1024
MAX_TEXT_CHARS = 30_000
MAX_SPREADSHEET_SHEETS = 20
MAX_SPREADSHEET_ROWS_PER_SHEET = 300
MAX_SPREADSHEET_SCAN_ROWS_PER_SHEET = 5_000
MAX_SPREADSHEET_TOTAL_ROWS = 1_200
MAX_SPREADSHEET_COLUMNS = 40
MAX_SPREADSHEET_CELL_CHARS = 500
MAX_ZIP_ENTRIES = 200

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

SUPPORTED_FILE_DESCRIPTION = "PDF、DOCX、PPTX、XLSX/XLS 試算表、ZIP 目錄、TXT、MD、CSV、JSON、YAML、程式碼（.py/.js/.c/.cpp/.java 等）或圖片（PNG/JPG/WebP/GIF）"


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

def _format_cell_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        text = "TRUE" if value else "FALSE"
    elif isinstance(value, datetime):
        text = value.isoformat(sep=" ", timespec="seconds")
    elif isinstance(value, (date, time)):
        text = value.isoformat()
    elif isinstance(value, Decimal):
        text = format(value.normalize(), "f")
    elif isinstance(value, float):
        text = format(value, ".12g")
    else:
        text = str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    if len(text) > MAX_SPREADSHEET_CELL_CHARS:
        text = text[:MAX_SPREADSHEET_CELL_CHARS] + "…"
    return text


def _spreadsheet_row_line(values: object) -> str | None:
    cells = [_format_cell_value(value) for value in values]  # type: ignore[arg-type]
    while cells and not cells[-1]:
        cells.pop()
    if not any(cells):
        return None
    return " | ".join(cells)


def _format_spreadsheet(
    sheets: list[tuple[str, list[str], int, int, bool]],
) -> tuple[str, bool]:
    """把各工作表已收集的非空列組成文字表格。"""
    parts: list[str] = []
    truncated = False
    total_rows = 0
    for name, lines, total_sheet_rows, total_sheet_cols, sheet_truncated in sheets:
        if total_rows >= MAX_SPREADSHEET_TOTAL_ROWS:
            truncated = True
            break
        allowed = MAX_SPREADSHEET_TOTAL_ROWS - total_rows
        shown = lines[:allowed]
        if len(shown) < len(lines):
            sheet_truncated = True
        total_rows += len(shown)
        truncated = truncated or sheet_truncated
        dims = f"（{total_sheet_rows} 列 × {total_sheet_cols} 欄）" if total_sheet_rows or total_sheet_cols else ""
        body = "\n".join(shown) if shown else "（無資料）"
        if sheet_truncated:
            body += "\n…（此工作表內容已截斷）"
        parts.append(f"--- Sheet: {name}{dims} ---\n{body}")
    if len(sheets) > len(parts):
        truncated = True
        parts.append("…（其餘工作表已截斷）")
    return "\n\n".join(parts).strip(), truncated


def _collect_sheet_lines(rows, *, total_rows: int, total_cols: int) -> tuple[list[str], bool]:
    lines: list[str] = []
    truncated = total_cols > MAX_SPREADSHEET_COLUMNS or total_rows > MAX_SPREADSHEET_SCAN_ROWS_PER_SHEET
    for values in rows:
        line = _spreadsheet_row_line(values)
        if line is None:
            continue
        if len(lines) >= MAX_SPREADSHEET_ROWS_PER_SHEET:
            truncated = True
            break
        lines.append(line)
    return lines, truncated


def _extract_xlsx_with_openpyxl(data: bytes) -> tuple[str, bool]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        worksheets = list(workbook.worksheets)
        sheets = []
        for ws in worksheets[:MAX_SPREADSHEET_SHEETS]:
            total_rows = int(ws.max_row or 0)
            total_cols = int(ws.max_column or 0)
            scan_rows = min(total_rows or MAX_SPREADSHEET_SCAN_ROWS_PER_SHEET,
                            MAX_SPREADSHEET_SCAN_ROWS_PER_SHEET)
            rows = ws.iter_rows(
                min_row=1,
                max_row=scan_rows,
                max_col=min(total_cols or MAX_SPREADSHEET_COLUMNS, MAX_SPREADSHEET_COLUMNS),
                values_only=True,
            )
            lines, truncated = _collect_sheet_lines(rows, total_rows=total_rows, total_cols=total_cols)
            sheets.append((str(ws.title), lines, total_rows, total_cols, truncated))
        text, truncated = _format_spreadsheet(sheets)
        return text, truncated or len(worksheets) > MAX_SPREADSHEET_SHEETS
    finally:
        workbook.close()


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _column_index(cell_ref: str) -> int:
    letters = re.match(r"[A-Z]+", cell_ref.upper())
    if not letters:
        return 0
    result = 0
    for char in letters.group(0):
        result = result * 26 + ord(char) - ord("A") + 1
    return result - 1


def _extract_xlsx_fallback(data: bytes) -> tuple[str, bool]:
    """openpyxl 尚未安裝時的標準函式庫備援（讀快取值與 shared strings）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for item in root:
                    if _xml_local_name(item.tag) == "si":
                        shared.append("".join(
                            node.text or "" for node in item.iter()
                            if _xml_local_name(node.tag) == "t"
                        ))
            workbook = ET.fromstring(zf.read("xl/workbook.xml"))
            rels: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rel_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rel_root:
                    rel_id = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "").lstrip("/")
                    if target and not target.startswith("xl/"):
                        target = "xl/" + target
                    rels[rel_id] = target
            sheet_specs: list[tuple[str, str]] = []
            for elem in workbook.iter():
                if _xml_local_name(elem.tag) != "sheet":
                    continue
                rel_id = next((v for k, v in elem.attrib.items() if _xml_local_name(k) == "id"), "")
                target = rels.get(rel_id, "")
                if target in names:
                    sheet_specs.append((elem.attrib.get("name", "Sheet"), target))
            sheets = []
            for sheet_name, target in sheet_specs[:MAX_SPREADSHEET_SHEETS]:
                root = ET.fromstring(zf.read(target))
                total_rows = 0
                total_cols = 0
                for elem in root.iter():
                    if _xml_local_name(elem.tag) == "dimension":
                        ref = elem.attrib.get("ref", "")
                        end = ref.split(":")[-1]
                        match = re.match(r"([A-Z]+)(\d+)", end.upper())
                        if match:
                            total_cols = _column_index(match.group(1)) + 1
                            total_rows = int(match.group(2))
                        break
                parsed_rows: list[list[str]] = []
                scanned = 0
                for row in root.iter():
                    if _xml_local_name(row.tag) != "row":
                        continue
                    scanned += 1
                    if scanned > MAX_SPREADSHEET_SCAN_ROWS_PER_SHEET:
                        break
                    cells: dict[int, str] = {}
                    for cell in row:
                        if _xml_local_name(cell.tag) != "c":
                            continue
                        col = _column_index(cell.attrib.get("r", ""))
                        if col >= MAX_SPREADSHEET_COLUMNS:
                            continue
                        cell_type = cell.attrib.get("t", "")
                        value = ""
                        for child in cell:
                            child_name = _xml_local_name(child.tag)
                            if child_name == "v":
                                value = child.text or ""
                            elif child_name == "is":
                                value = "".join(
                                    node.text or "" for node in child.iter()
                                    if _xml_local_name(node.tag) == "t"
                                )
                        if cell_type == "s" and value.isdigit() and int(value) < len(shared):
                            value = shared[int(value)]
                        elif cell_type == "b":
                            value = "TRUE" if value == "1" else "FALSE"
                        cells[col] = value
                    if cells:
                        parsed_rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
                lines, truncated = _collect_sheet_lines(
                    parsed_rows, total_rows=total_rows or scanned, total_cols=total_cols
                )
                sheets.append((sheet_name, lines, total_rows or scanned, total_cols, truncated))
            text, truncated = _format_spreadsheet(sheets)
            return text, truncated or len(sheet_specs) > MAX_SPREADSHEET_SHEETS
    except (KeyError, ET.ParseError, zipfile.BadZipFile) as exc:
        raise UnsupportedFileError("XLSX 檔案已損毀或格式不正確。") from exc


def _extract_xlsx_text(data: bytes) -> tuple[str, bool]:
    try:
        return _extract_xlsx_with_openpyxl(data)
    except ImportError:
        return _extract_xlsx_fallback(data)
    except UnsupportedFileError:
        raise
    except Exception as exc:
        raise UnsupportedFileError("XLSX 檔案已損毀或格式不正確。") from exc


def _extract_xls_text(data: bytes) -> tuple[str, bool]:
    try:
        import xlrd
    except ImportError as exc:
        raise UnsupportedFileError("XLS 解析需要 xlrd 套件，主機部署安裝後即可讀取。") from exc
    try:
        book = xlrd.open_workbook(file_contents=data)
    except Exception as exc:
        raise UnsupportedFileError("XLS 檔案已損毀或格式不正確。") from exc
    sheets = []
    for sheet in book.sheets()[:MAX_SPREADSHEET_SHEETS]:
        rows = []
        for row_idx in range(min(sheet.nrows, MAX_SPREADSHEET_SCAN_ROWS_PER_SHEET)):
            values = []
            for col_idx in range(min(sheet.ncols, MAX_SPREADSHEET_COLUMNS)):
                cell = sheet.cell(row_idx, col_idx)
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        value = xlrd.xldate_as_datetime(value, book.datemode)
                    except Exception:
                        pass
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    value = bool(value)
                values.append(value)
            rows.append(values)
        lines, truncated = _collect_sheet_lines(rows, total_rows=sheet.nrows, total_cols=sheet.ncols)
        sheets.append((sheet.name, lines, sheet.nrows, sheet.ncols, truncated))
    text, truncated = _format_spreadsheet(sheets)
    return text, truncated or book.nsheets > MAX_SPREADSHEET_SHEETS


def _extract_pptx_text(data: bytes) -> str:
    slide_re = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
    slides: list[tuple[int, str]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                match = slide_re.match(name)
                if match:
                    slides.append((int(match.group(1)), name))
            slides.sort()
            parts: list[str] = []
            for idx, slide_path in slides[:120]:
                try:
                    root = ET.fromstring(zf.read(slide_path))
                except Exception:
                    continue
                texts = [
                    (elem.text or "").strip()
                    for elem in root.iter()
                    if elem.tag.endswith("}t") and (elem.text or "").strip()
                ]
                if texts:
                    parts.append(f"--- Slide {idx} ---\n" + "\n".join(texts))
    except zipfile.BadZipFile as exc:
        raise UnsupportedFileError("PPTX 檔案已損毀或格式不正確。") from exc
    return "\n\n".join(parts)


def _extract_zip_listing(data: bytes) -> tuple[str, bool]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise UnsupportedFileError("ZIP 檔案已損毀或格式不正確。") from exc
    lines = [f"ZIP 內容目錄（共 {len(infos)} 個項目；僅列目錄，未解壓內容）："]
    for info in infos[:MAX_ZIP_ENTRIES]:
        kind = "目錄" if info.is_dir() else f"{info.file_size} bytes"
        lines.append(f"- {info.filename}（{kind}）")
    truncated = len(infos) > MAX_ZIP_ENTRIES
    if truncated:
        lines.append(f"…（其餘 {len(infos) - MAX_ZIP_ENTRIES} 個項目已截斷）")
    return "\n".join(lines), truncated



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

    # 4. 試算表（XLSX/XLSM 用 openpyxl；舊版 XLS 用 xlrd）與 PPTX / ZIP 目錄
    spreadsheet_extractor = None
    if ext in {".xlsx", ".xlsm"} or mime in {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel.sheet.macroenabled.12",
    }:
        spreadsheet_extractor = _extract_xlsx_text
    elif ext == ".xls" or (mime == "application/vnd.ms-excel" and ext not in TEXT_EXTENSIONS):
        spreadsheet_extractor = _extract_xls_text
    if spreadsheet_extractor is not None:
        extracted, sheet_truncated = spreadsheet_extractor(data)
        if not extracted or "（無資料）" in extracted and " | " not in extracted:
            # 全部工作表皆空時仍回結構，讓 LLM 明說沒有資料而不是猜內容
            extracted = extracted or "（試算表沒有可讀取的資料）"
        text, text_truncated = _truncate_text(extracted, max_chars=max_text_chars)
        return ParsedAttachment(
            kind="text",
            filename=safe_name,
            mime_type="text/plain",
            text_content=text,
            truncated=sheet_truncated or text_truncated,
        )

    if ext == ".pptx" or mime == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        extracted = _extract_pptx_text(data)
        if not extracted:
            raise UnsupportedFileError("PPTX 投影片中沒有可讀取的文字內容（可能全為圖片）。")
        text, truncated = _truncate_text(extracted, max_chars=max_text_chars)
        return ParsedAttachment(
            kind="text", filename=safe_name, mime_type="text/plain",
            text_content=text, truncated=truncated,
        )

    if ext == ".zip" or mime in {"application/zip", "application/x-zip-compressed"}:
        extracted, zip_truncated = _extract_zip_listing(data)
        text, text_truncated = _truncate_text(extracted, max_chars=max_text_chars)
        return ParsedAttachment(
            kind="text", filename=safe_name, mime_type="text/plain",
            text_content=text, truncated=zip_truncated or text_truncated,
        )

    # 5. 純文字 / CSV / JSON / Markdown / 程式碼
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
