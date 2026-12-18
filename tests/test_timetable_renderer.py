import io
import unittest
from unittest.mock import patch

from PIL import Image

import timetable_renderer as tr

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class TestTimetableRenderer(unittest.TestCase):
    def test_render_returns_valid_png_bytesio(self):
        courses = [
            {
                "course_no": "CS1010301",
                "course_name": "資料結構",
                "node": "M3,M4",
                "room": "TR-211",
                "teacher": "王小明",
            },
            {
                "CourseNo": "EE2020301",
                "CourseName": "計算機組織與設計導論（超長課程名稱自動換行截斷測試）",
                "Node": "W2,W3,W4",
                "ClassRoomNo": "EE-305",
                "CourseTeacher": "李大華",
                "is_wishlist": True,
            },
        ]

        buf = tr.render_weekly_timetable(courses, title="測試週課表", subtitle="1142 學期")
        self.assertIsInstance(buf, io.BytesIO)
        self.assertEqual(buf.tell(), 0)
        data = buf.getvalue()
        self.assertTrue(data.startswith(PNG_SIGNATURE))

        with Image.open(buf) as img:
            self.assertEqual(img.format, "PNG")
            self.assertGreater(img.width, 0)
            self.assertGreater(img.height, 0)

    def test_consecutive_periods_merge_blocks(self):
        courses = [
            {
                "course_no": "CS101",
                "course_name": "演算法",
                "time_str": "M3,M4",
                "Room": "TR-309",
            },
            {
                "course_no": "CS202",
                "course_name": "作業系統",
                "node": "W2,W3,W4",
                "room": "TR-412",
            },
            {
                "course_no": "CS303",
                "course_name": "資料庫系統",
                "node": "F1,F3",  # 不連續，不應合併
                "room": "IB-201",
            },
        ]

        days, periods, blocks, unscheduled = tr.build_timetable_layout(courses)
        self.assertEqual(days, ["M", "T", "W", "R", "F"])
        self.assertEqual(periods, ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "A", "B", "C"])  # A–C 固定顯示
        self.assertEqual(unscheduled, [])

        m_blocks = [b for b in blocks if b.day == "M"]
        self.assertEqual(len(m_blocks), 1)
        self.assertEqual(m_blocks[0].length, 2)
        self.assertEqual(m_blocks[0].periods, ("3", "4"))
        self.assertFalse(m_blocks[0].is_conflict)

        w_blocks = [b for b in blocks if b.day == "W"]
        self.assertEqual(len(w_blocks), 1)
        self.assertEqual(w_blocks[0].length, 3)
        self.assertEqual(w_blocks[0].periods, ("2", "3", "4"))
        self.assertFalse(w_blocks[0].is_conflict)

        f_blocks = [b for b in blocks if b.day == "F"]
        self.assertEqual(len(f_blocks), 2)
        self.assertTrue(all(b.length == 1 for b in f_blocks))

    def test_saturday_and_sunday_column_expansion(self):
        weekday_courses = [
            {"course_no": "GE101", "course_name": "通識", "node": "T2,T3", "room": "IB-101"}
        ]
        sat_courses = weekday_courses + [
            {"course_no": "PE101", "course_name": "羽球", "node": "S3,S4", "room": "GYM-1"}
        ]
        sun_courses = weekday_courses + [
            {"course_no": "EMBA01", "course_name": "專題研討", "node": "U2,U3", "room": "MA-202"}
        ]

        days_weekday, _, _, _ = tr.build_timetable_layout(weekday_courses)
        self.assertEqual(days_weekday, ["M", "T", "W", "R", "F"])

        days_sat_auto, _, _, _ = tr.build_timetable_layout(sat_courses)
        self.assertEqual(days_sat_auto, ["M", "T", "W", "R", "F", "S"])

        days_sat_forced, _, _, _ = tr.build_timetable_layout(weekday_courses, include_saturday=True)
        self.assertEqual(days_sat_forced, ["M", "T", "W", "R", "F", "S"])

        days_sun_auto, _, _, _ = tr.build_timetable_layout(sun_courses)
        self.assertEqual(days_sun_auto, ["M", "T", "W", "R", "F", "S", "U"])

        with Image.open(tr.render_weekly_timetable(weekday_courses)) as img_5d:
            width_5d = img_5d.width
        with Image.open(tr.render_weekly_timetable(sat_courses)) as img_6d:
            width_6d = img_6d.width

        self.assertGreater(width_6d, width_5d)

    def test_period_range_extends_for_zero_and_evening(self):
        courses = [
            {"course_no": "EARLY01", "course_name": "早課", "node": "M0", "room": "T1-101"},
            {"course_no": "NIGHT01", "course_name": "夜間專題", "node": "RA,RB,RC", "room": "TR-514"},
        ]

        _, periods, blocks, _ = tr.build_timetable_layout(courses)
        self.assertEqual(periods[0], "0")
        self.assertEqual(periods[-3:], ["A", "B", "C"])

        night_blocks = [b for b in blocks if b.day == "R"]
        self.assertEqual(len(night_blocks), 1)
        self.assertEqual(night_blocks[0].length, 3)

        buf = tr.render_weekly_timetable(courses)
        self.assertTrue(buf.getvalue().startswith(PNG_SIGNATURE))

    def test_conflict_cell_marked_and_not_merged(self):
        courses = [
            {
                "course_no": "CS101",
                "course_name": "機器學習",
                "node": "T2,T3,T4",
                "room": "TR-211",
            },
            {
                "course_no": "EE202",
                "course_name": "訊號與系統",
                "node": "T3",
                "ClassRoomNo": "EE-201",
            },
        ]

        _, _, blocks, _ = tr.build_timetable_layout(courses)
        t_blocks = [b for b in blocks if b.day == "T"]
        # T2 單一課、T3 衝堂、T4 單一課 -> 應拆成 3 個區塊
        self.assertEqual(len(t_blocks), 3)
        self.assertFalse(t_blocks[0].is_conflict)
        self.assertEqual(t_blocks[0].periods, ("2",))

        self.assertTrue(t_blocks[1].is_conflict)
        self.assertEqual(t_blocks[1].periods, ("3",))
        self.assertEqual(t_blocks[1].length, 1)
        self.assertEqual(len(t_blocks[1].courses), 2)

        self.assertFalse(t_blocks[2].is_conflict)
        self.assertEqual(t_blocks[2].periods, ("4",))

        buf = tr.render_weekly_timetable(courses)
        self.assertTrue(buf.getvalue().startswith(PNG_SIGNATURE))

    def test_class_schedule_mode_stacks_without_conflict_style(self):
        courses = [
            {
                "course_no": "EE3005301",
                "course_name": "計算機組織",
                "node": "T2,W6,W7",
                "RequireOption": "R",
            },
            {
                "course_no": "EE2301701",
                "course_name": "Java 程式設計",
                "node": "M2,W1,W2",
                "RequireOption": "E",
            },
            {
                "course_no": "EE3203701",
                "course_name": "電力電子學",
                "node": "M6,M7,W2",
                "RequireOption": "E",
            },
            {
                "course_no": "EE9999301",
                "course_name": "嵌入式系統設計概論",
                "node": "W2",
                "RequireOption": "E",
            },
        ]

        normal = tr.render_weekly_timetable(courses, title="班級課表")
        class_buf = tr.render_weekly_timetable(
            courses, title="班級課表", class_schedule=True
        )
        self.assertTrue(class_buf.getvalue().startswith(PNG_SIGNATURE))
        # 班級模式同節次分行列出、不畫紅色衝堂，輸出應與一般模式不同
        self.assertNotEqual(normal.getvalue(), class_buf.getvalue())

    def test_font_fallback_without_cjk_font(self):
        courses = [
            {
                "course_no": "CS999",
                "course_name": "無字型環境測試",
                "node": "M1,M2",
                "room": "RB-105",
            },
            {
                "course_no": "CS000",
                "course_name": "未定時間課程",
                "node": "",
            },
        ]
        with patch.object(tr, "_find_cjk_font_path", return_value=None):
            tr._MISSING_FONT_WARNED = False
            status = tr.get_font_status()
            self.assertFalse(status["found"])
            self.assertIn("fonts-noto-cjk", status["warning"])
            with self.assertLogs("timetable_renderer", level="WARNING") as logs:
                buf = tr.render_weekly_timetable(courses)
            self.assertTrue(buf.getvalue().startswith(PNG_SIGNATURE))
            self.assertTrue(any("方塊亂碼" in msg for msg in logs.output))

    def test_light_cream_theme_renders_distinct_bright_canvas(self):
        courses = [
            {"course_no": "CS1010301", "course_name": "資料結構", "node": "M3,M4", "room": "TR-211", "source": "required"},
            {"course_no": "GE1234301", "course_name": "音樂與身心靈管理", "node": "T6,T7", "room": "IB-201"},
        ]
        buf_dark = tr.render_weekly_timetable(courses, theme="dark")
        buf_light = tr.render_weekly_timetable(courses, theme="light")
        self.assertTrue(buf_dark.getvalue().startswith(PNG_SIGNATURE))
        self.assertTrue(buf_light.getvalue().startswith(PNG_SIGNATURE))

        with Image.open(buf_dark) as img_dark, Image.open(buf_light) as img_light:
            dark_bg = img_dark.getpixel((5, 5))
            light_bg = img_light.getpixel((5, 5))
            self.assertLess(sum(dark_bg), 150)
            self.assertGreater(sum(light_bg), 650)

    def test_all_themes_render(self):
        courses = [
            {"course_no": "CS1010301", "course_name": "資料結構", "node": "M3,M4", "source": "required"},
            {"course_no": "GE1234301", "course_name": "音樂欣賞", "node": "T6,T7"},
        ]
        for theme in tr.TIMETABLE_THEMES:
            buf = tr.render_weekly_timetable(courses, theme=theme)
            self.assertTrue(buf.getvalue().startswith(PNG_SIGNATURE), theme)
        # 別名與未知主題回退
        self.assertEqual(tr.normalize_timetable_theme("莫蘭迪"), "morandi")
        self.assertEqual(tr.normalize_timetable_theme("櫻花粉"), "sakura")
        self.assertEqual(tr.normalize_timetable_theme("黑白"), "mono")
        self.assertIsNone(tr.normalize_timetable_theme("neon"))
        buf = tr.render_weekly_timetable(courses, theme="neon")
        self.assertTrue(buf.getvalue().startswith(PNG_SIGNATURE))

    def test_background_image_save_load_remove_and_render(self):
        import io as _io
        import os
        import tempfile
        from unittest.mock import patch

        # 產生一張紅色測試圖
        src = Image.new("RGB", (800, 600), (220, 40, 40))
        buf = _io.BytesIO()
        src.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"TIMETABLE_BG_DIR": tmp}):
                self.assertFalse(tr.has_background_image("12345"))
                self.assertTrue(tr.save_background_image("12345", png_bytes))
                self.assertTrue(tr.has_background_image("12345"))
                loaded = tr.load_background_image("12345")
                self.assertTrue(loaded)

                courses = [{"course_no": "CS1010301", "course_name": "資料結構", "node": "M3,M4"}]
                plain = tr.render_weekly_timetable(courses, theme="light")
                with_bg = tr.render_weekly_timetable(courses, theme="light", background_image=loaded)
                self.assertTrue(with_bg.getvalue().startswith(PNG_SIGNATURE))
                self.assertNotEqual(plain.getvalue(), with_bg.getvalue())

                # 非圖片與過大檔案被拒
                self.assertFalse(tr.save_background_image("12345", b"not an image"))
                self.assertFalse(tr.save_background_image("12345", b"x" * (tr.BACKGROUND_MAX_BYTES + 1)))

                self.assertTrue(tr.remove_background_image("12345"))
                self.assertFalse(tr.has_background_image("12345"))
                self.assertFalse(tr.remove_background_image("12345"))


if __name__ == "__main__":
    unittest.main()
