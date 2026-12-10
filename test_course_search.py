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


if __name__ == "__main__":
    unittest.main()
