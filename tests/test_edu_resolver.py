import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import course_api


class TestEduResolverAndFourLayerTree(unittest.TestCase):
    def _write_sample_tree(self, path: Path, *, include_mm_grade1: bool = False) -> None:
        entries = [
            {
                "edu_code": "2B0EE1",
                "label": "電機工程系 四技 一年級",
                "college_no": "2",
                "college_name": "電資學院",
                "dept_no": "EE",
                "dept_name": "電機工程系",
                "period_code": "B0",
                "period_name": "四技",
                "grade": "1",
                "grade_name": "一年級",
            },
            {
                "edu_code": "2B0EE3",
                "label": "電機工程系 四技 三年級",
                "college_no": "2",
                "college_name": "電資學院",
                "dept_no": "EE",
                "dept_name": "電機工程系",
                "period_code": "B0",
                "period_name": "四技",
                "grade": "3",
                "grade_name": "三年級",
            },
            {
                "edu_code": "2A0EE3",
                "label": "電機工程系 二技 三年級",
                "college_no": "2",
                "college_name": "電資學院",
                "dept_no": "EE",
                "dept_name": "電機工程系",
                "period_code": "A0",
                "period_name": "二技",
                "grade": "3",
                "grade_name": "三年級",
            },
            {
                "edu_code": "2MMEE*",
                "label": "電機工程系 研究所",
                "college_no": "2",
                "college_name": "電資學院",
                "dept_no": "EE",
                "dept_name": "電機工程系",
                "period_code": "MM",
                "period_name": "研究所",
                "grade": "*",
                "grade_name": "不分年級",
            },
            {
                "edu_code": "2B0CS4",
                "label": "資訊工程系 四技 四年級",
                "college_no": "2",
                "college_name": "電資學院",
                "dept_no": "CS",
                "dept_name": "資訊工程系",
                "period_code": "B0",
                "period_name": "四技",
                "grade": "4",
                "grade_name": "四年級",
            },
        ]
        if include_mm_grade1:
            entries.append(
                {
                    "edu_code": "2MMEE1",
                    "label": "電機工程系 碩士班 一年級",
                    "college_no": "2",
                    "college_name": "電資學院",
                    "dept_no": "EE",
                    "dept_name": "電機工程系",
                    "period_code": "MM",
                    "period_name": "碩士班",
                    "grade": "1",
                    "grade_name": "一年級",
                }
            )
        path.write_text(
            json.dumps({"semester": "1151", "entries": entries}, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_build_edu_tree_uses_real_four_layer_api_fields(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                cache_file = Path(tmp) / "edu_tree_1151.json"

                async def fake_colleges():
                    return [{"CollegeNo": "2", "CollegeName": "電資學院"}]

                async def fake_depts(cno):
                    self.assertEqual(cno, "2")
                    return [{"DeptNo": "EE", "Department": "電機工程系"}]

                async def fake_periods(dno):
                    self.assertEqual(dno, "EE")
                    return [
                        {"PeriodCode": "B0", "Period": "四技"},
                        {"PeriodCode": "MM", "Period": "研究所"},
                    ]

                async def fake_grades(prefix):
                    if prefix == "2B0EE":
                        return [{"GradeCode": "3", "Grade": "三"}]
                    return []

                with (
                    patch.object(course_api, "fetch_colleges", side_effect=fake_colleges),
                    patch.object(course_api, "fetch_departments", side_effect=fake_depts),
                    patch.object(course_api, "fetch_periods", side_effect=fake_periods),
                    patch.object(course_api, "fetch_grades", side_effect=fake_grades),
                ):
                    entries = await course_api.build_edu_tree("1151", cache_path=cache_file)

                by_code = {e["edu_code"]: e for e in entries}
                self.assertIn("2B0EE3", by_code)
                self.assertEqual(by_code["2B0EE3"]["label"], "電機工程系 四技 三年級")
                self.assertEqual(by_code["2B0EE3"]["grade"], "3")
                self.assertIn("2MMEE*", by_code)
                self.assertEqual(by_code["2MMEE*"]["label"], "電機工程系 研究所")

        asyncio.run(scenario())

    def test_resolve_colloquial_exact_ee3_and_cs4(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "edu_tree_1151.json"
            self._write_sample_tree(cache_file)

            # 「電機三」優先匹配四技 B0 -> 2B0EE3（而非二技 2A0EE3）
            for query in ("電機三", "電機大三", "電機工程系三年級", "EE3"):
                res = course_api.resolve_edu_input(query, "1151", cache_path=cache_file)
                self.assertEqual(res["status"], "exact", msg=f"failed for {query}")
                self.assertEqual(res["match"]["edu_code"], "2B0EE3", msg=f"failed for {query}")

            # 「資工四」-> 2B0CS4
            res_cs = course_api.resolve_edu_input("資工四", "1151", cache_path=cache_file)
            self.assertEqual(res_cs["status"], "exact")
            self.assertEqual(res_cs["match"]["edu_code"], "2B0CS4")

    def test_resolve_grad_wildcard_and_exact_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 情境 A：MM 只有通配 2MMEE* -> 「電機碩一」回退至 2MMEE*
            cache_wild = Path(tmp) / "tree_wild.json"
            self._write_sample_tree(cache_wild, include_mm_grade1=False)
            res_wild = course_api.resolve_edu_input("電機碩一", "1151", cache_path=cache_wild)
            self.assertEqual(res_wild["status"], "exact")
            self.assertEqual(res_wild["match"]["edu_code"], "2MMEE*")

            # 情境 B：MM 有 2MMEE1 -> 「電機碩一」精準命中 2MMEE1
            cache_exact = Path(tmp) / "tree_exact.json"
            self._write_sample_tree(cache_exact, include_mm_grade1=True)
            res_exact = course_api.resolve_edu_input("電機碩一", "1151", cache_path=cache_exact)
            self.assertEqual(res_exact["status"], "exact")
            self.assertEqual(res_exact["match"]["edu_code"], "2MMEE1")

    def test_resolve_dept_only_returns_ambiguous_and_autocomplete_labels(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "edu_tree_1151.json"
            self._write_sample_tree(cache_file)

            # 只打「電機」-> 鎖定 EE 並回傳該系所有年級／學制候選清單
            res = course_api.resolve_edu_input("電機", "1151", cache_path=cache_file)
            self.assertEqual(res["status"], "ambiguous")
            codes = [c["edu_code"] for c in res["candidates"]]
            self.assertEqual(codes, ["2B0EE1", "2B0EE3", "2A0EE3", "2MMEE*"])
            self.assertNotIn("2B0CS4", codes)

            # Autocomplete 輸入「電機」-> name 為中文標籤、value 為 EduCode
            choices = course_api.suggest_edu_code_choices("電機", semester="1151", cache_path=cache_file)
            self.assertEqual(choices[0], ("電機工程系 四技 一年級", "2B0EE1"))
            self.assertIn(("電機工程系 研究所", "2MMEE*"), choices)


if __name__ == "__main__":
    unittest.main()
