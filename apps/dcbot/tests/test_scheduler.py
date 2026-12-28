import unittest

from scheduler import (
    ScheduleGroup,
    describe_option,
    generate_schedules,
    parse_schedule_request,
    section_from_course,
)


def make_section(course_no: str, name: str, time_str: str, group: str, remaining: int = 10):
    return section_from_course(
        {
            "CourseNo": course_no,
            "CourseName": name,
            "Node": time_str,
            "AllStudent": 50 - remaining,
            "Restrict2": 50,
            "CreditPoint": 3,
        },
        group,
    )


class ParseRequestTests(unittest.TestCase):
    def test_parse_groups_and_alternatives(self):
        self.assertEqual(
            parse_schedule_request("微積分, 普通物理、CS1001301|cs1001302\n英文"),
            [["微積分"], ["普通物理"], ["CS1001301", "cs1001302"], ["英文"]],
        )

    def test_parse_dedup_and_empty(self):
        self.assertEqual(parse_schedule_request(" , 微積分,微積分,, "), [["微積分"]])
        self.assertEqual(parse_schedule_request(""), [])


class GenerateSchedulesTests(unittest.TestCase):
    def setUp(self):
        self.calc = ScheduleGroup(
            "微積分",
            [
                make_section("MA1", "微積分", "M1,M2", "微積分"),
                make_section("MA2", "微積分", "T3,T4", "微積分"),
            ],
        )
        self.phys = ScheduleGroup(
            "物理",
            [
                make_section("PH1", "物理", "M2,M3", "物理"),
                make_section("PH2", "物理", "T6,T7", "物理"),
            ],
        )

    def test_all_non_conflicting_combinations(self):
        result = generate_schedules([self.calc, self.phys])
        self.assertTrue(result.full_match)
        combos = {tuple(sorted(s.course_no for s in o.sections)) for o in result.options}
        # MA1+PH1 衝堂（M2），其餘三種都可行
        self.assertEqual(combos, {("MA1", "PH2"), ("MA2", "PH1"), ("MA2", "PH2")})
        for option in result.options:
            slots = [slot for s in option.sections for slot in s.slots]
            self.assertEqual(len(slots), len(set(slots)))

    def test_partial_when_no_full_match(self):
        blocker = ScheduleGroup("實驗", [make_section("LB1", "實驗", "M1,T3", "實驗")])
        only_m1 = ScheduleGroup("微積分", [make_section("MA1", "微積分", "M1", "微積分")])
        only_t3 = ScheduleGroup("線代", [make_section("LA1", "線代", "T3", "線代")])
        result = generate_schedules([blocker, only_m1, only_t3])
        self.assertFalse(result.full_match)
        self.assertEqual(result.options[0].course_count, 2)
        self.assertEqual(result.options[0].skipped_groups, ("實驗",))

    def test_missing_group_reported_as_skipped(self):
        empty = ScheduleGroup("不存在的課", [])
        result = generate_schedules([self.calc, empty])
        self.assertFalse(result.full_match)
        self.assertIn("不存在的課", result.options[0].skipped_groups)

    def test_unscheduled_section_never_conflicts(self):
        online = ScheduleGroup("線上課", [make_section("OL1", "線上課", "", "線上課")])
        result = generate_schedules([self.calc, online])
        self.assertTrue(result.full_match)
        self.assertEqual(result.total_found, 2)

    def test_sort_modes(self):
        early = ScheduleGroup(
            "英文",
            [
                make_section("EN1", "英文", "W1", "英文", remaining=1),
                make_section("EN2", "英文", "W5", "英文", remaining=30),
            ],
        )
        no_early = generate_schedules([early], sort_mode="no_early")
        self.assertEqual(no_early.options[0].sections[0].course_no, "EN2")
        seats = generate_schedules([early], sort_mode="seats")
        self.assertEqual(seats.options[0].sections[0].course_no, "EN2")

    def test_free_days_and_gap_metrics(self):
        group_a = ScheduleGroup("A", [make_section("A1", "A", "M1", "A")])
        group_b = ScheduleGroup(
            "B",
            [
                make_section("B1", "B", "M4", "B"),  # 同一天、空堂 2 節
                make_section("B2", "B", "T1", "B"),  # 多一天上課
            ],
        )
        compact = generate_schedules([group_a, group_b], sort_mode="compact").options[0]
        self.assertEqual(compact.sections[-1].course_no, "B2")
        self.assertEqual(compact.gap_periods, 0)
        free = generate_schedules([group_a, group_b], sort_mode="free_days").options[0]
        self.assertEqual({s.course_no for s in free.sections}, {"A1", "B1"})
        self.assertEqual(free.gap_periods, 2)
        self.assertEqual(free.free_weekdays, 4)
        self.assertIn("空堂 2 節", describe_option(free))

    def test_truncation_guard(self):
        groups = [
            ScheduleGroup(
                f"G{g}",
                [make_section(f"G{g}S{s}", f"G{g}", "", f"G{g}") for s in range(10)],
            )
            for g in range(5)
        ]
        result = generate_schedules(groups, max_collect=50, max_results=25)
        self.assertTrue(result.truncated)
        self.assertEqual(len(result.options), 25)


if __name__ == "__main__":
    unittest.main()
