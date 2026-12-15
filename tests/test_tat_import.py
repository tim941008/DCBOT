import unittest

from tat_import import match_catalog_courses, parse_parsed_courses

CATALOG = [
    {"CourseNo": "EE3601301", "CourseName": "控制系統", "Node": "T6,T7,W3"},
    {"CourseNo": "EE3601302", "CourseName": "控制系統", "Node": "M2,M3"},
    {"CourseNo": "PE145A023", "CourseName": "體育(匹克球)(上)", "Node": "T3,T4"},
    {"CourseNo": "GE3710302", "CourseName": "近代東亞視覺與文化史", "Node": "W8,W9"},
]


class ParseParsedCoursesTests(unittest.TestCase):
    def test_parses_json_with_code_fence_and_merges_duplicates(self):
        text = """```json
        [{"name": "控制系統", "slots": ["W3"]},
         {"name": "控制系統", "slots": ["T6", "T7"]},
         {"name": "體育（匹克球）（上）", "slots": ["二3", "T4"]}]
        ```"""
        parsed = parse_parsed_courses(text)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["slots"], ["W3", "T6", "T7"])
        self.assertEqual(parsed[1]["slots"], ["T3", "T4"])

    def test_invalid_text_returns_empty(self):
        self.assertEqual(parse_parsed_courses("不是課表"), [])
        self.assertEqual(parse_parsed_courses(""), [])


class MatchCatalogCoursesTests(unittest.TestCase):
    def test_matches_section_by_slots(self):
        parsed = [{"name": "控制系統", "slots": ["W3", "T6", "T7"]}]
        matched, unmatched = match_catalog_courses(parsed, CATALOG)
        self.assertEqual([c["CourseNo"] for c in matched], ["EE3601301"])
        self.assertEqual(unmatched, [])

    def test_fullwidth_parentheses_name_matches(self):
        parsed = [{"name": "體育（匹克球）（上）", "slots": ["T3", "T4"]}]
        matched, _ = match_catalog_courses(parsed, CATALOG)
        self.assertEqual([c["CourseNo"] for c in matched], ["PE145A023"])

    def test_unknown_course_is_unmatched(self):
        parsed = [{"name": "不存在的課", "slots": ["M1"]}]
        matched, unmatched = match_catalog_courses(parsed, CATALOG)
        self.assertEqual(matched, [])
        self.assertEqual(len(unmatched), 1)

    def test_same_name_no_slot_overlap_is_unmatched(self):
        parsed = [{"name": "控制系統", "slots": ["F9"]}]
        matched, unmatched = match_catalog_courses(parsed, CATALOG)
        self.assertEqual(matched, [])
        self.assertEqual(len(unmatched), 1)


if __name__ == "__main__":
    unittest.main()
