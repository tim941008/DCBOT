"""lottery_estimate 單元測試。"""

from __future__ import annotations

import unittest

from formatters import format_course_card
from lottery_estimate import estimate_lottery_probability, format_lottery_estimate


class TestEstimateLotteryProbability(unittest.TestCase):
    def test_not_oversubscribed_is_certain(self) -> None:
        self.assertEqual(estimate_lottery_probability(40, 50, 1), 1.0)
        self.assertEqual(estimate_lottery_probability(50, 50, 10), 1.0)
        self.assertEqual(estimate_lottery_probability(500, 0, 1), 1.0)

    def test_first_rank_beats_later_ranks(self) -> None:
        probs = [estimate_lottery_probability(200, 50, rank) for rank in (1, 3, 5, 10)]
        self.assertEqual(probs, sorted(probs, reverse=True))
        self.assertGreater(probs[0], 0.9)
        self.assertLess(probs[-1], 0.05)

    def test_more_applicants_lower_probability(self) -> None:
        self.assertGreater(
            estimate_lottery_probability(100, 50, 3),
            estimate_lottery_probability(300, 50, 3),
        )

    def test_probability_bounds(self) -> None:
        for applicants in (51, 100, 1000):
            for rank in (1, 5, 30):
                p = estimate_lottery_probability(applicants, 50, rank)
                self.assertGreaterEqual(p, 0.0)
                self.assertLessEqual(p, 1.0)


class TestFormatLotteryEstimate(unittest.TestCase):
    def test_empty_when_not_oversubscribed(self) -> None:
        self.assertEqual(format_lottery_estimate(40, 50), "")
        self.assertEqual(format_lottery_estimate(500, 50, unlimited=True), "")

    def test_line_when_oversubscribed(self) -> None:
        text = format_lottery_estimate(200, 50)
        self.assertIn("選課比例", text)
        self.assertIn("第1志願約", text)
        self.assertIn("非保證", text)

    def test_course_card_shows_estimate_only_when_full(self) -> None:
        full = {
            "CourseName": "熱門通識",
            "CourseNo": "GE0000001",
            "CourseTeacher": "老師",
            "Node": "一 1-2",
            "ChooseStudent": 200,
            "Restrict2": 50,
        }
        self.assertIn("選課比例", format_course_card(full))
        open_course = dict(full, ChooseStudent=30)
        self.assertNotIn("選課比例", format_course_card(open_course))


if __name__ == "__main__":
    unittest.main()
