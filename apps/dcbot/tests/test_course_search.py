import unittest

from course_search import (
    CourseQuery,
    course_level,
    is_english_taught,
    is_general_course,
    is_other_school,
    merge_course_rows,
    parse_query_rules,
    query_from_parsed,
    search_courses,
    seat_info,
)


class CourseSearchTests(unittest.TestCase):
    def test_merge_course_rows_combines_split_slots(self):
        rows = [
            {"CourseNo": "AD2001301", "CourseName": "建築設計(三)", "Node": "T8,T9"},
            {"CourseNo": "AD2001301", "CourseName": "建築設計(三)", "Node": "R3,R4"},
        ]
        merged = merge_course_rows(rows)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["Node"], "T8,T9,R3,R4")

    def test_seat_info_uses_choose_student_and_unlimited(self):
        c1 = {"CourseNo": "GE3910301", "ChooseStudent": 51, "AllStudent": 53, "Restrict2": "51"}
        s1 = seat_info(c1)
        self.assertEqual((s1.enrolled, s1.capacity, s1.remaining, s1.unlimited), (51, 51, 0, False))

        c2 = {"CourseNo": "EE8001301", "ChooseStudent": 120, "AllStudent": 120, "Restrict2": "9999"}
        s2 = seat_info(c2)
        self.assertTrue(s2.unlimited)
        self.assertGreater(s2.remaining, 0)

    def test_flags_and_level(self):
        c = {
            "CourseNo": "CS3001301",
            "Dimension": "",
            "Contents": "英語授課／EMI課程",
        }
        self.assertFalse(is_other_school(c))
        self.assertEqual(course_level(c), "undergraduate")
        self.assertFalse(is_general_course(c))
        self.assertTrue(is_english_taught(c))

        grad = {"CourseNo": "3T5001701", "Dimension": "A", "Contents": ""}
        self.assertTrue(is_other_school(grad))
        self.assertEqual(course_level(grad), "graduate")
        self.assertTrue(is_general_course(grad))
        self.assertFalse(is_english_taught(grad))

    def test_parse_query_rules(self):
        p = parse_query_rules("週四下午不衝堂有空位的英語授課A向度通識")
        self.assertEqual(p["day"], "R")
        self.assertEqual(p["period_type"], "afternoon")
        self.assertTrue(p["exclude_conflicts"])
        self.assertTrue(p["only_available"])
        self.assertTrue(p["english_taught"])
        self.assertTrue(p["only_general"])
        self.assertEqual(p["dimension"], "A")
        self.assertEqual(p["course_name"], "")

    def test_search_courses_alias_subsequence_and_ranking(self):
        catalog = [
            {
                "CourseNo": "3T1001701",
                "CourseName": "計算機概論",
                "CourseTeacher": "外校老師",
                "Node": "M3,M4",
                "ChooseStudent": 0,
                "Restrict2": "1",
                "Contents": "台大課程",
            },
            {
                "CourseNo": "CS1001301",
                "CourseName": "計算機概論",
                "CourseTeacher": "張三",
                "Node": "W3,W4",
                "ChooseStudent": 40,
                "Restrict2": "55",
                "Contents": "",
            },
            {
                "CourseNo": "CS2001301",
                "CourseName": "作業系統",
                "CourseTeacher": "李四",
                "Node": "R6,R7",
                "ChooseStudent": 50,
                "Restrict2": "50",
                "Contents": "英語授課",
            },
        ]
        # Alias: 計概 -> 計算機概論, NTUST ranked above 3T
        res = search_courses(catalog, CourseQuery(keyword="計概"))
        self.assertEqual([c["CourseNo"] for c in res], ["CS1001301", "3T1001701"])

        # Subsequence with space: "作業 系統"
        res2 = search_courses(catalog, CourseQuery(keyword="作業 系統"))
        self.assertEqual([c["CourseNo"] for c in res2], ["CS2001301"])

        # English-taught filter
        res3 = search_courses(catalog, CourseQuery(english_taught=True))
        self.assertEqual([c["CourseNo"] for c in res3], ["CS2001301"])

    def test_pe_and_category_prefix_parsing_and_search(self):
        for raw in ("體育", "體育課", "PE", "pe"):
            p = parse_query_rules(raw)
            self.assertEqual(p["code_prefixes"], ["PE"], raw)
            self.assertEqual(p["course_name"], "", raw)

        p_combo = parse_query_rules("週三下午有空位的體育課")
        self.assertEqual(p_combo["day"], "W")
        self.assertEqual(p_combo["period_type"], "afternoon")
        self.assertTrue(p_combo["only_available"])
        self.assertEqual(p_combo["code_prefixes"], ["PE"])
        self.assertEqual(p_combo["course_name"], "")

        p_sport = parse_query_rules("禮拜四的羽球體育課")
        self.assertEqual(p_sport["day"], "R")
        self.assertEqual(p_sport["code_prefixes"], ["PE"])
        self.assertEqual(p_sport["course_name"], "羽球")

        p_no = parse_query_rules("PE111A011")
        self.assertEqual(p_no["course_no"], "PE111A011")

        p_fl = parse_query_rules("週二上午的外語課")
        self.assertEqual(p_fl["code_prefixes"], ["FE", "FL"])
        self.assertEqual(p_fl["course_name"], "")

        catalog = [
            {
                "CourseNo": "PE112A032",
                "CourseName": "體育(羽球)(上)",
                "CourseTeacher": "王老師",
                "Node": "W6,W7",
                "ChooseStudent": 20,
                "Restrict2": "32",
                "Contents": "",
            },
            {
                "CourseNo": "PE111A032",
                "CourseName": "體育(網球)(上)",
                "CourseTeacher": "李老師",
                "Node": "W6,W7",
                "ChooseStudent": 32,
                "Restrict2": "32",
                "Contents": "",
            },
            {
                "CourseNo": "3N2231701",
                "CourseName": "體育（桌球初級）",
                "CourseTeacher": "師大老師",
                "Node": "W6,W7",
                "ChooseStudent": 0,
                "Restrict2": "2",
                "Contents": "師大課程",
            },
        ]
        res = search_courses(catalog, query_from_parsed(p_combo))
        self.assertEqual([c["CourseNo"] for c in res], ["PE112A032"])

    def test_pe_subcategories_and_freshman_english(self):
        from formatters import format_course_card

        p1 = parse_query_rules("大一體育")
        self.assertEqual(p1["code_prefixes"], ["PE111"])
        self.assertEqual(p1["course_name"], "")

        p2 = parse_query_rules("興趣體育")
        self.assertEqual(p2["code_prefixes"], ["PE112", "PE113"])
        self.assertEqual(p2["course_name"], "")

        p3 = parse_query_rules("體育羽球")
        self.assertEqual(p3["code_prefixes"], ["PE"])
        self.assertEqual(p3["course_name"], "羽球")

        p4 = parse_query_rules("大一英文")
        self.assertEqual(p4["code_prefixes"], ["CC"])
        self.assertEqual(p4["course_name"], "英文")

        card1 = format_course_card({"CourseNo": "PE111A011", "CourseName": "體育(網球)(上)", "Node": "M9,M10", "ChooseStudent": 10, "Restrict2": "30"})
        card2 = format_course_card({"CourseNo": "PE112A032", "CourseName": "體育(羽球)(上)", "Node": "W6,W7", "ChooseStudent": 10, "Restrict2": "30"})
        self.assertIn("大一體育", card1)
        self.assertIn("興趣選項", card2)


class CourseCatalogAutocompleteTests(unittest.TestCase):
    def test_autocomplete_query_and_course_from_cache(self):
        import json
        import tempfile
        from pathlib import Path
        from course_search import CourseCatalog

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "catalog.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "updated_at": 1700000000,
                        "courses": [
                            {
                                "CourseNo": "CS3001301",
                                "CourseName": "作業系統",
                                "CourseTeacher": "王小明",
                                "Node": "M3,M4",
                            },
                            {
                                "CourseNo": "3T1001001",
                                "CourseName": "作業系統設計",
                                "CourseTeacher": "台大老師",
                                "Node": "T3,T4",
                            },
                            {
                                "CourseNo": "CS2001301",
                                "CourseName": "資料結構",
                                "CourseTeacher": "王大華",
                                "Node": "W6,W7",
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cat = CourseCatalog(cache_file)
            self.assertEqual(cat.get_course("cs3001301")["CourseName"], "作業系統")

            q_choices = cat.suggest_autocomplete("王", mode="query")
            values = [v for _, v in q_choices]
            self.assertIn("王小明", values)
            self.assertIn("王大華", values)

            c_choices = cat.suggest_autocomplete("作業", mode="course")
            self.assertEqual(c_choices[0][1], "CS3001301")
            self.assertIn("3T1001001", [v for _, v in c_choices])

    def test_general_education_domain_parsing_and_filtering(self):
        # 人文通識 -> C,D
        p_hum = parse_query_rules("週四下午的人文通識")
        self.assertTrue(p_hum["only_general"])
        self.assertEqual(p_hum["dimension"], "C,D")
        self.assertEqual(p_hum["course_name"], "")

        # 自然科學 / 自然通識 -> F
        p_nat = parse_query_rules("自然科學有空位")
        self.assertTrue(p_nat["only_general"])
        self.assertEqual(p_nat["dimension"], "F")
        self.assertTrue(p_nat["only_available"])

        # 社會通識 -> E
        p_soc = parse_query_rules("社會通識")
        self.assertTrue(p_soc["only_general"])
        self.assertEqual(p_soc["dimension"], "E")

        # 哲學通識 -> A；藝術領域 -> C；歷史通識 -> D
        self.assertEqual(parse_query_rules("哲學通識")["dimension"], "A")
        self.assertEqual(parse_query_rules("藝術領域")["dimension"], "C")
        self.assertEqual(parse_query_rules("歷史通識")["dimension"], "D")

        # 單純查「社會學」不應誤判成只限通識
        p_plain = parse_query_rules("社會學")
        self.assertFalse(p_plain["only_general"])
        self.assertEqual(p_plain["dimension"], "")
        self.assertEqual(p_plain["course_name"], "社會學")

        # 實際篩選多向度（人文 C,D）
        sample_courses = [
            {"CourseNo": "3NG124701", "CourseName": "音樂鑑賞", "Dimension": "C", "Node": "R6,R7", "ChooseStudent": 10, "Restrict2": "50"},
            {"CourseNo": "3NG292701", "CourseName": "臺灣流行文化", "Dimension": "D", "Node": "R6,R7", "ChooseStudent": 10, "Restrict2": "50"},
            {"CourseNo": "GE3604301", "CourseName": "性別與法律", "Dimension": "E", "Node": "R6,R7", "ChooseStudent": 10, "Restrict2": "50"},
            {"CourseNo": "3NG299701", "CourseName": "天文漫談", "Dimension": "F", "Node": "R6,R7", "ChooseStudent": 10, "Restrict2": "50"},
        ]
        res_hum = search_courses(sample_courses, query_from_parsed(p_hum))
        self.assertEqual({c["CourseNo"] for c in res_hum}, {"3NG124701", "3NG292701"})

        res_nat = search_courses(sample_courses, query_from_parsed(p_nat))
        self.assertEqual([c["CourseNo"] for c in res_nat], ["3NG299701"])


if __name__ == "__main__":
    unittest.main()
