import io
import unittest
import zipfile

from chat_context import build_chat_prompt
from file_reader import (
    MAX_IMAGE_BYTES,
    UnsupportedFileError,
    parse_uploaded_file,
)


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>"
        for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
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

    def test_unsupported_extension_raises(self):
        with self.assertRaises(UnsupportedFileError):
            parse_uploaded_file("archive.exe", b"MZ\x90\x00", content_type="application/octet-stream")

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


if __name__ == "__main__":
    unittest.main()
