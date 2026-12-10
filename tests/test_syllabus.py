from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from config import COURSE_SEMESTER
from syllabus_service import (
    analyze_syllabus,
    extract_syllabus_rules,
    format_syllabus_summary,
)


class TestExtractSyllabusRules(unittest.TestCase):
    def test_chinese_grading_and_exams(self):
        course = {
            "CourseNo": "CS1001301",
            "CourseName": "資料結構",
            "Contents": (
                "評分方式：期中考 30%、期末考：40%、作業/平時成績 20%、專題報告 10%。\n"
                "本課程介紹基本資料結構與演算法設計。"
            ),
            "CourseNotes": "需分組報告，每組 3 人。",
        }
        result = extract_syllabus_rules(course)

        self.assertEqual(result["course_no"], "CS1001301")
        self.assertEqual(result["course_name"], "資料結構")
        self.assertEqual(
            result["grading"],
            [
                {"item": "期中考", "percent": 30},
                {"item": "期末考", "percent": 40},
                {"item": "作業/平時成績", "percent": 20},
                {"item": "專題報告", "percent": 10},
            ],
        )
        self.assertIs(result["has_midterm"], True)
        self.assertIs(result["has_final"], True)
        self.assertIs(result["has_group_project"], True)
        self.assertTrue(len(result["highlights"]) >= 1)

    def test_english_grading_and_group_project(self):
        course = {
            "CourseNo": "EE2002301",
            "CourseName": "Digital Signal Processing",
            "Syllabus": (
                "Grading Policy:\n"
                "- Midterm 30%\n"
                "- Final Exam: 40%\n"
                "- Homework: 15%\n"
                "- Group Project 15%\n"
            ),
        }
        result = extract_syllabus_rules(course)

        self.assertEqual(
            result["grading"],
            [
                {"item": "Midterm", "percent": 30},
                {"item": "Final Exam", "percent": 40},
                {"item": "Homework", "percent": 15},
                {"item": "Group Project", "percent": 15},
            ],
        )
        self.assertIs(result["has_midterm"], True)
        self.assertIs(result["has_final"], True)
        self.assertIs(result["has_group_project"], True)

    def test_negative_phrases_chinese(self):
        course = {
            "CourseNo": "GE1005301",
            "CourseName": "創新設計思維",
            "Contents": "本課程無期中考、無期末考、需分組報告與期末展示。",
        }
        result = extract_syllabus_rules(course)

        self.assertIs(result["has_midterm"], False)
        self.assertIs(result["has_final"], False)
        self.assertIs(result["has_group_project"], True)

    def test_negative_phrases_variants_and_no_group(self):
        course_zh = {
            "CourseNo": "CS3009301",
            "CourseName": "獨立研究",
            "CourseNotes": "免期中考、不考期末考，採個人報告且無分組。",
        }
        res_zh = extract_syllabus_rules(course_zh)
        self.assertIs(res_zh["has_midterm"], False)
        self.assertIs(res_zh["has_final"], False)
        self.assertIs(res_zh["has_group_project"], False)

        course_en = {
            "CourseNo": "IM3010301",
            "CourseName": "Seminar",
            "Outline": "No midterm and no final exam. Team project is required.",
        }
        res_en = extract_syllabus_rules(course_en)
        self.assertIs(res_en["has_midterm"], False)
        self.assertIs(res_en["has_final"], False)
        self.assertIs(res_en["has_group_project"], True)


class TestAnalyzeSyllabusLLMAndCache(unittest.IsolatedAsyncioTestCase):
    async def test_llm_enrichment_normal_json_preserves_rule_fields(self):
        course = {
            "CourseNo": "CS2001301",
            "CourseName": "作業系統",
            "Contents": "課程著重核心實作，無期中考，其餘評量依課堂公告。",
        }
        calls = 0

        async def mock_llm(prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "grading": [
                        {"item": "實作作業", "percent": 60},
                        {"item": "期末考", "percent": 40},
                    ],
                    # 刻意回傳 True，確認不會覆蓋規則已明確判定的 False
                    "has_midterm": True,
                    "has_final": True,
                    "has_group_project": False,
                    "highlights": ["著重作業系統核心實作", "期末有筆試"],
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            result = await analyze_syllabus(
                course,
                cache_dir=Path(tmpdir),
                llm_fn=mock_llm,
            )

        self.assertEqual(calls, 1)
        self.assertEqual(result["source"], "rules+llm")
        self.assertFalse(result["cached"])
        self.assertEqual(
            result["grading"],
            [
                {"item": "實作作業", "percent": 60},
                {"item": "期末考", "percent": 40},
            ],
        )
        # 規則已明確判斷無期中考，應保留 False
        self.assertIs(result["has_midterm"], False)
        # 缺漏欄位由 LLM 補齊
        self.assertIs(result["has_final"], True)
        self.assertIs(result["has_group_project"], False)
        self.assertIn("著重作業系統核心實作", result["highlights"])

    async def test_llm_enrichment_markdown_fenced_json(self):
        course = {
            "CourseNo": "CS2002301",
            "CourseName": "人工智慧導論",
            "Objective": "學習搜尋、機器學習與深度學習基礎概念。",
        }

        async def mock_llm(prompt: str) -> str:
            return (
                "以下是解析結果：\n"
                "```json\n"
                "{\n"
                '  "grading": [{"item": "作業", "percent": 50}, {"item": "期末專題", "percent": 50}],\n'
                '  "has_midterm": false,\n'
                '  "has_final": false,\n'
                '  "has_group_project": true,\n'
                '  "highlights": ["涵蓋搜尋與機器學習"]\n'
                "}\n"
                "```\n"
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            result = await analyze_syllabus(
                course,
                cache_dir=Path(tmpdir),
                llm_fn=mock_llm,
            )

        self.assertEqual(result["source"], "rules+llm")
        self.assertEqual(len(result["grading"]), 2)
        self.assertIs(result["has_midterm"], False)
        self.assertIs(result["has_final"], False)
        self.assertIs(result["has_group_project"], True)

    async def test_llm_failure_empty_string_fallback(self):
        course = {
            "CourseNo": "CS2003301",
            "CourseName": "演算法",
            "Contents": "課程內容包含動態規劃與圖論，無期中考。",
        }

        async def mock_llm_empty(prompt: str) -> str:
            return ""

        with tempfile.TemporaryDirectory() as tmpdir:
            result = await analyze_syllabus(
                course,
                cache_dir=Path(tmpdir),
                llm_fn=mock_llm_empty,
            )

        self.assertEqual(result["source"], "rules")
        self.assertEqual(result["grading"], [])
        self.assertIs(result["has_midterm"], False)
        self.assertIsNone(result["has_final"])
        self.assertFalse(result["cached"])

    async def test_cache_hit_and_content_change_invalidation(self):
        course = {
            "CourseNo": "CS3001301",
            "CourseName": "編譯器設計",
            "Contents": "本課程實作簡易編譯器，詳情於課堂說明。",
        }
        calls = 0

        async def mock_llm(prompt: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "grading": [{"item": "專案實作", "percent": 100}],
                    "has_midterm": False,
                    "has_final": False,
                    "has_group_project": True,
                    "highlights": [f"第 {calls} 次解析"],
                },
                ensure_ascii=False,
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_dir = Path(tmpdir)

            # 第一次呼叫：未命中快取，觸發 LLM
            first = await analyze_syllabus(course, cache_dir=cache_dir, llm_fn=mock_llm)
            self.assertEqual(calls, 1)
            self.assertFalse(first["cached"])

            cache_file = cache_dir / f"{COURSE_SEMESTER}_CS3001301.json"
            self.assertTrue(cache_file.exists())

            # 第二次呼叫（相同內容）：命中快取，不觸發 LLM
            second = await analyze_syllabus(course, cache_dir=cache_dir, llm_fn=mock_llm)
            self.assertEqual(calls, 1)
            self.assertTrue(second["cached"])
            self.assertEqual(second["content_hash"], first["content_hash"])

            # 修改 Contents：content_hash 變更，快取失效並重新呼叫 LLM
            updated_course = dict(course)
            updated_course["Contents"] = "本課程改為實作編譯器與期末書面報告。"
            third = await analyze_syllabus(updated_course, cache_dir=cache_dir, llm_fn=mock_llm)
            self.assertEqual(calls, 2)
            self.assertFalse(third["cached"])
            self.assertNotEqual(third["content_hash"], first["content_hash"])
            self.assertIn("第 2 次解析", third["highlights"])

            # force_refresh=True：強制重新呼叫 LLM
            fourth = await analyze_syllabus(
                updated_course,
                cache_dir=cache_dir,
                force_refresh=True,
                llm_fn=mock_llm,
            )
            self.assertEqual(calls, 3)
            self.assertFalse(fourth["cached"])

    async def test_format_syllabus_summary(self):
        result = {
            "course_no": "CS1001301",
            "course_name": "資料結構",
            "grading": [
                {"item": "期中考", "percent": 30},
                {"item": "期末考", "percent": 40},
                {"item": "作業", "percent": 30},
            ],
            "has_midterm": True,
            "has_final": True,
            "has_group_project": False,
            "highlights": ["每週皆有程式作業"],
        }
        summary = format_syllabus_summary(result)

        self.assertIn("資料結構 (CS1001301)", summary)
        self.assertIn("期中考 30%", summary)
        self.assertIn("期末考 40%", summary)
        self.assertIn("**期中考**：有", summary)
        self.assertIn("**期末考**：有", summary)
        self.assertIn("**分組報告**：無", summary)
        self.assertIn("每週皆有程式作業", summary)


if __name__ == "__main__":
    unittest.main()
