import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import zipfile

import discord

from chat_context import (
    CHANNEL_FILE_SUMMARY_LIMIT,
    build_chat_prompt,
    clear_channel_file_context,
    get_channel_file_context,
    save_channel_file_context,
)
from file_reader import (
    _extract_xls_text,
    _extract_xlsx_fallback,
    MAX_FILE_BYTES,
    MAX_IMAGE_BYTES,
    UnsupportedFileError,
    get_attachment_size_limit,
    parse_uploaded_file,
)
from timetable_service import TimetableStore
from ui_views import ImportCoursesToTimetableView


def _make_docx_bytes(paragraphs: list[str], tables: list[list[list[str]]] | None = None) -> bytes:
    parts = [
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>"
        for p in paragraphs
    ]
    for table in tables or []:
        rows_xml = []
        for row in table:
            cells_xml = "".join(
                f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>"
                for cell in row
            )
            rows_xml.append(f"<w:tr>{cells_xml}</w:tr>")
        parts.append(f"<w:tbl>{''.join(rows_xml)}</w:tbl>")
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(parts)}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


class TestFileReader(unittest.TestCase):
    def test_parse_utf8_and_big5_text_files(self):
        parsed = parse_uploaded_file("notes.md", "# 選課筆記\n作業系統 3 學分".encode("utf-8"))
        self.assertEqual(parsed.kind, "text")
        self.assertIn("作業系統", parsed.text_content)
        self.assertFalse(parsed.truncated)

        big5_csv = "課號,課名\nCS101,資料結構\n".encode("cp950")
        parsed_csv = parse_uploaded_file("courses.csv", big5_csv)
        self.assertEqual(parsed_csv.kind, "text")
        self.assertIn("資料結構", parsed_csv.text_content)
        parsed_excel_mime_csv = parse_uploaded_file(
            "courses.csv", big5_csv, content_type="application/vnd.ms-excel"
        )
        self.assertIn("資料結構", parsed_excel_mime_csv.text_content)

    def test_parse_text_truncation(self):
        long_text = ("A" * 500).encode("utf-8")
        parsed = parse_uploaded_file("long.py", long_text, max_text_chars=100)
        self.assertEqual(len(parsed.text_content), 100)
        self.assertTrue(parsed.truncated)

    def test_parse_docx_extracts_paragraphs(self):
        docx_bytes = _make_docx_bytes(["期中考 30%", "期末專題 40%"])
        parsed = parse_uploaded_file("syllabus.docx", docx_bytes)
        self.assertEqual(parsed.kind, "text")
        self.assertIn("期中考 30%", parsed.text_content)
        self.assertIn("期末專題 40%", parsed.text_content)

    def test_parse_pdf_valid_and_invalid_header(self):
        parsed = parse_uploaded_file("syllabus.pdf", b"%PDF-1.7\nfake-content")
        self.assertEqual(parsed.kind, "pdf")
        self.assertEqual(parsed.mime_type, "application/pdf")
        self.assertEqual(parsed.raw_bytes, b"%PDF-1.7\nfake-content")

        with self.assertRaises(UnsupportedFileError):
            parse_uploaded_file("bad.pdf", b"not-a-pdf")

    def test_parse_image_and_size_limit(self):
        parsed = parse_uploaded_file("schedule.png", b"\x89PNG\r\n\x1a\n1234", content_type="image/png")
        self.assertEqual(parsed.kind, "image")
        self.assertEqual(parsed.mime_type, "image/png")

        with self.assertRaises(UnsupportedFileError):
            parse_uploaded_file("huge.png", b"x" * (MAX_IMAGE_BYTES + 1), content_type="image/png")

    def test_parse_xlsx_extracts_sheets_as_text_table(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Scores"
        sheet.append(["Name", "Score", "Pass"])
        sheet.append(["Amy", 95, True])
        notes = workbook.create_sheet("Notes")
        notes.append(["VLSI final"])
        buf = io.BytesIO()
        workbook.save(buf)

        parsed = parse_uploaded_file("VLSI_Score.xlsx", buf.getvalue())
        self.assertEqual(parsed.kind, "text")
        self.assertIn("--- Sheet: Scores（2 列 × 3 欄） ---", parsed.text_content)
        self.assertIn("Name | Score | Pass", parsed.text_content)
        self.assertIn("Amy | 95 | TRUE", parsed.text_content)
        self.assertIn("--- Sheet: Notes", parsed.text_content)
        self.assertFalse(parsed.truncated)

        fallback_text, fallback_truncated = _extract_xlsx_fallback(buf.getvalue())
        self.assertIn("Amy | 95 | TRUE", fallback_text)
        self.assertFalse(fallback_truncated)

    def test_parse_xlsx_truncates_large_sheet(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Big"
        sheet.append(["Name", "Score"])
        for idx in range(305):
            sheet.append([f"Student{idx}", idx])
        buf = io.BytesIO()
        workbook.save(buf)

        parsed = parse_uploaded_file("big.xlsx", buf.getvalue(), max_text_chars=100_000)
        self.assertTrue(parsed.truncated)
        self.assertIn("Student298 | 298", parsed.text_content)
        self.assertNotIn("Student304 | 304", parsed.text_content)
        self.assertIn("此工作表內容已截斷", parsed.text_content)

    def test_extract_xls_formats_cells(self):
        import sys
        import types
        from datetime import datetime
        from unittest.mock import patch

        class Cell:
            def __init__(self, value, ctype=1):
                self.value = value
                self.ctype = ctype

        class Sheet:
            name = "Legacy"
            nrows = 2
            ncols = 3
            values = [
                [Cell("Name"), Cell("Score"), Cell("Date")],
                [Cell("Bob"), Cell(88.0, 2), Cell(45000.0, 3)],
            ]

            def cell(self, row, col):
                return self.values[row][col]

        class Book:
            nsheets = 1
            datemode = 0

            def sheets(self):
                return [Sheet()]

        fake_xlrd = types.SimpleNamespace(
            XL_CELL_DATE=3,
            XL_CELL_BOOLEAN=4,
            open_workbook=lambda file_contents: Book(),
            xldate_as_datetime=lambda value, datemode: datetime(2026, 12, 31, 9, 30),
        )
        with patch.dict(sys.modules, {"xlrd": fake_xlrd}):
            text, truncated = _extract_xls_text(b"legacy-xls")
        self.assertFalse(truncated)
        self.assertIn("--- Sheet: Legacy（2 列 × 3 欄） ---", text)
        self.assertIn("Bob | 88 | 2026-12-31 09:30:00", text)

    def test_parse_pptx_and_zip_listing(self):
        pptx_buf = io.BytesIO()
        with zipfile.ZipFile(pptx_buf, "w") as zf:
            zf.writestr(
                "ppt/slides/slide1.xml",
                '<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><a:t>Slide title</a:t></p:sld>',
            )
        parsed_pptx = parse_uploaded_file("lecture.pptx", pptx_buf.getvalue())
        self.assertIn("--- Slide 1 ---", parsed_pptx.text_content)
        self.assertIn("Slide title", parsed_pptx.text_content)

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("docs/readme.txt", "hello")
            zf.writestr("scores.xlsx", b"not-read")
        parsed_zip = parse_uploaded_file("materials.zip", zip_buf.getvalue())
        self.assertIn("僅列目錄，未解壓內容", parsed_zip.text_content)
        self.assertIn("docs/readme.txt（5 bytes）", parsed_zip.text_content)
        self.assertIn("scores.xlsx", parsed_zip.text_content)
        self.assertFalse(parsed_zip.truncated)

    def test_unsupported_extension_raises(self):
        with self.assertRaises(UnsupportedFileError) as ctx:
            parse_uploaded_file("archive.exe", b"MZ\x90\x00", content_type="application/octet-stream")
        self.assertIn("XLSX/XLS", str(ctx.exception))

    def test_chat_prompt_includes_attached_file_context(self):
        prompt = build_chat_prompt(
            "幫我整理這份檔案重點",
            [],
            [],
            attached_file={
                "filename": "syllabus.docx",
                "kind": "text",
                "text_content": "期中考 30%",
                "truncated": True,
            },
        )
        self.assertIn("syllabus.docx", prompt)
        self.assertIn("期中考 30%", prompt)
        self.assertIn("截斷", prompt)

    def test_parse_docx_preserves_table_structure_with_pipe_separator(self):
        docx_bytes = _make_docx_bytes(
            ["課程評分方式"],
            tables=[
                [
                    ["評分項目", "比例", "說明"],
                    ["期中考", "30%", "紙筆測驗"],
                    ["期末專題", "40%", "分組報告"],
                ]
            ],
        )
        parsed = parse_uploaded_file("syllabus.docx", docx_bytes)
        lines = parsed.text_content.splitlines()
        self.assertEqual(lines[0], "課程評分方式")
        self.assertEqual(lines[1], "評分項目 | 比例 | 說明")
        self.assertEqual(lines[2], "期中考 | 30% | 紙筆測驗")
        self.assertEqual(lines[3], "期末專題 | 40% | 分組報告")

    def test_attachment_size_limits(self):
        self.assertEqual(get_attachment_size_limit("photo.png", "image/png"), (MAX_IMAGE_BYTES, "8 MB"))
        self.assertEqual(get_attachment_size_limit("syllabus.pdf", "application/pdf"), (MAX_FILE_BYTES, "15 MB"))
        self.assertEqual(get_attachment_size_limit("notes.txt", "text/plain"), (MAX_FILE_BYTES, "15 MB"))

    def test_channel_file_context_multi_turn_and_limit(self):
        ch_id = "ch_test_1"
        u1, u2 = "user_1", "user_2"
        clear_channel_file_context(ch_id, u1)
        clear_channel_file_context(ch_id, u2)

        oversized = "重點" * (CHANNEL_FILE_SUMMARY_LIMIT)
        saved = save_channel_file_context(ch_id, u1, "report.pdf", "pdf", oversized)
        self.assertEqual(len(saved["text_content"]), CHANNEL_FILE_SUMMARY_LIMIT)
        self.assertTrue(saved["truncated"])
        self.assertTrue(saved["from_history"])

        # 同頻道不同使用者互相隔離
        self.assertIsNone(get_channel_file_context(ch_id, u2))
        recalled = get_channel_file_context(ch_id, u1)
        self.assertIsNotNone(recalled)
        self.assertEqual(recalled["filename"], "report.pdf")

        prompt = build_chat_prompt("剛才那份報告的結論是什麼？", [], [], attached_file=recalled)
        self.assertIn("先前曾上傳過檔案", prompt)
        self.assertIn("report.pdf", prompt)

        clear_channel_file_context(ch_id, u1)
        self.assertIsNone(get_channel_file_context(ch_id, u1))

    def test_import_courses_to_timetable_view(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = TimetableStore(Path(tmp) / "timetables.json")
                courses = [
                    {"CourseNo": "CS3001301", "CourseName": "作業系統", "Node": "M3,M4", "ClassRoomNo": "TR-211"},
                    {"CourseNo": "CS3002301", "CourseName": "演算法", "Node": "W6,W7", "ClassRoomNo": "IB-301"},
                ]
                view = ImportCoursesToTimetableView(courses, author_id=777, store=store)
                btn = next(item for item in view.children if isinstance(item, discord.ui.Button))
                self.assertIn("一鍵匯入我的課表", btn.label)

                inter = MagicMock(spec=discord.Interaction)
                inter.user = MagicMock()
                inter.user.id = 777
                inter.response = MagicMock()
                inter.response.defer = AsyncMock()
                inter.response.send_message = AsyncMock()
                inter.edit_original_response = AsyncMock()
                inter.followup = MagicMock()
                inter.followup.send = AsyncMock()

                await btn.callback(inter)
                inter.response.defer.assert_awaited_once_with(ephemeral=True)
                inter.edit_original_response.assert_awaited_once()
                inter.followup.send.assert_awaited_once()
                self.assertTrue(btn.disabled)
                self.assertEqual(len(store.get_courses("777")), 2)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
