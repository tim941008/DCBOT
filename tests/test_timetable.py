import json
import tempfile
import unittest
from pathlib import Path

from timetable_service import (
    SCHOOL_PERIOD_MINUTES,
    TimeInterval,
    TimetableStore,
    detect_school,
    filter_non_conflicting_courses,
    find_course_conflicts,
    has_course_conflict,
    intervals_overlap,
    node_to_intervals,
    normalize_course,
    sync_tracking_to_timetable,
)


class TestSchoolAndIntervals(unittest.TestCase):
    def test_detect_school(self):
        self.assertEqual(detect_school("3T1001001"), "NTU")
        self.assertEqual(detect_school("  3t9999001 "), "NTU")
        self.assertEqual(detect_school("3N2002001"), "NTNU")
        self.assertEqual(detect_school("3n8888001"), "NTNU")
        self.assertEqual(detect_school("CS1001701"), "NTUST")
        self.assertEqual(detect_school("GE1234301"), "NTUST")
        self.assertEqual(detect_school(""), "NTUST")

    def test_school_period_minutes_definitions(self):
        # 共同日間第 1 節 08:10-09:00
        for school in ("NTUST", "NTU", "NTNU"):
            self.assertEqual(SCHOOL_PERIOD_MINUTES[school]["1"], (490, 540))

        # 台大與師大含第 0 節 07:10-08:00，臺科大不含
        self.assertNotIn("0", SCHOOL_PERIOD_MINUTES["NTUST"])
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTU"]["0"], (430, 480))
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTNU"]["0"], (430, 480))

        # 夜間節次差異：臺科大 vs 師大
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTUST"]["A"], (18 * 60 + 25, 19 * 60 + 15))
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTUST"]["B"], (19 * 60 + 20, 20 * 60 + 10))
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTNU"]["A"], (18 * 60 + 40, 19 * 60 + 30))
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTNU"]["B"], (19 * 60 + 35, 20 * 60 + 25))
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTNU"]["C"], (20 * 60 + 30, 21 * 60 + 20))
        self.assertEqual(SCHOOL_PERIOD_MINUTES["NTNU"]["D"], (21 * 60 + 25, 22 * 60 + 15))

    def test_node_to_intervals_ntust_and_external(self):
        ntust_ivs = node_to_intervals("M3,M4", course_no="CS1001701")
        self.assertEqual(
            ntust_ivs,
            [
                TimeInterval(day="M", start_min=620, end_min=670, slot="M3", school="NTUST"),
                TimeInterval(day="M", start_min=680, end_min=730, slot="M4", school="NTUST"),
            ],
        )

        ntu_ivs = node_to_intervals("W0,W10,WA", course_no="3T1234001")
        self.assertEqual(
            ntu_ivs,
            [
                TimeInterval(day="W", start_min=430, end_min=480, slot="W0", school="NTU"),
                TimeInterval(day="W", start_min=1050, end_min=1100, slot="W10", school="NTU"),
                TimeInterval(day="W", start_min=1105, end_min=1155, slot="WA", school="NTU"),
            ],
        )

        ntnu_ivs = node_to_intervals("MA, MB", course_no="3N5678001")
        self.assertEqual(
            ntnu_ivs,
            [
                TimeInterval(day="M", start_min=1120, end_min=1170, slot="MA", school="NTNU"),
                TimeInterval(day="M", start_min=1175, end_min=1225, slot="MB", school="NTNU"),
            ],
        )

        # 明確傳入 school 時優先使用
        explicit_ivs = node_to_intervals("MA", school="NTNU", course_no="CS1001701")
        self.assertEqual(explicit_ivs[0].school, "NTNU")
        self.assertEqual((explicit_ivs[0].start_min, explicit_ivs[0].end_min), (1120, 1170))

        # 空字串與無效節次
        self.assertEqual(node_to_intervals(""), [])
        self.assertEqual(node_to_intervals("M0", school="NTUST"), [])

    def test_intervals_overlap_and_buffer(self):
        # NTUST MB (19:20-20:10) vs NTNU MA (18:40-19:30) -> 重疊 10 分鐘
        ntust_mb = node_to_intervals("MB", school="NTUST")[0]
        ntnu_ma = node_to_intervals("MA", school="NTNU")[0]
        self.assertTrue(intervals_overlap(ntust_mb, ntnu_ma))
        self.assertTrue(intervals_overlap(ntnu_ma, ntust_mb))

        # 不同天不重疊
        ntnu_ta = node_to_intervals("TA", school="NTNU")[0]
        self.assertFalse(intervals_overlap(ntust_mb, ntnu_ta))

        # 緊鄰不重疊（結束 == 開始）
        a = TimeInterval(day="M", start_min=490, end_min=540, slot="M1", school="NTUST")
        b = TimeInterval(day="M", start_min=540, end_min=590, slot="M2", school="NTUST")
        self.assertFalse(intervals_overlap(a, b, buffer_minutes=0))
        self.assertTrue(intervals_overlap(a, b, buffer_minutes=5))

        # NTUST M1 (08:10-09:00) vs NTU M0 (07:10-08:00)，間隔剛好 10 分鐘
        ntu_m0 = node_to_intervals("M0", school="NTU")[0]
        ntust_m1 = node_to_intervals("M1", school="NTUST")[0]
        self.assertFalse(intervals_overlap(ntu_m0, ntust_m1, buffer_minutes=0))
        self.assertFalse(intervals_overlap(ntu_m0, ntust_m1, buffer_minutes=10))
        self.assertTrue(intervals_overlap(ntu_m0, ntust_m1, buffer_minutes=15))


class TestCrossSchoolConflicts(unittest.TestCase):
    def test_cross_school_evening_conflict(self):
        timetable = [
            {
                "course_no": "CS3001701",
                "course_name": "夜間專題",
                "node": "MB",
                "room": "RB-105",
                "teacher": "王小明",
                "credit": "2",
                "school": "NTUST",
            }
        ]
        # 3N 師大 MA (18:40-19:30) 與 臺科大 MB (19:20-20:10) 重疊
        ntnu_ma_course = {
            "CourseNo": "3N1001001",
            "CourseName": "師大夜間教育學",
            "Node": "MA",
            "ClassRoomNo": "誠101",
            "CourseTeacher": "陳老師",
            "CreditPoint": "2",
        }
        conflicts = find_course_conflicts(timetable, ntnu_ma_course)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["course_no"], "CS3001701")
        self.assertEqual(conflicts[0]["overlaps"][0]["existing_slot"], "MB")
        self.assertEqual(conflicts[0]["overlaps"][0]["existing_time"], "19:20-20:10")
        self.assertEqual(conflicts[0]["overlaps"][0]["candidate_slot"], "MA")
        self.assertEqual(conflicts[0]["overlaps"][0]["candidate_time"], "18:40-19:30")
        self.assertTrue(has_course_conflict(timetable, ntnu_ma_course))

        # 3N 師大 MC (20:30-21:20) 與 臺科大 MB (19:20-20:10) 間隔 20 分鐘 -> 不重疊
        ntnu_mc_course = {
            "CourseNo": "3N1002001",
            "CourseName": "師大進階討論",
            "Node": "MC",
        }
        self.assertFalse(has_course_conflict(timetable, ntnu_mc_course))
        self.assertEqual(find_course_conflicts(timetable, ntnu_mc_course), [])
        # 若要求跨校通勤緩衝 25 分鐘，間隔 20 分鐘則視為衝堂
        self.assertTrue(has_course_conflict(timetable, ntnu_mc_course, buffer_minutes=25))

    def test_filter_non_conflicting_courses(self):
        timetable = [
            {"course_no": "CS1001701", "course_name": "資料結構", "node": "M3,M4"},
            {"course_no": "CS2001701", "course_name": "夜間實作", "node": "MB"},
        ]
        candidates = [
            {"CourseNo": "GE1001301", "CourseName": "衝堂通識", "Node": "M4,M5"},
            {"CourseNo": "3N9001001", "CourseName": "師大夜間衝堂", "Node": "MA"},
            {"CourseNo": "3T2001001", "CourseName": "台大早七課", "Node": "M0"},
            {"CourseNo": "EE1002701", "CourseName": "週四下午課", "Node": "R6,R7"},
            {"CourseNo": "CS4999701", "CourseName": "專題研究（無節次）", "Node": ""},
        ]

        filtered = filter_non_conflicting_courses(candidates, timetable)
        self.assertEqual(
            [c["CourseNo"] for c in filtered],
            ["3T2001001", "EE1002701", "CS4999701"],
        )

        # 空課表時原樣回傳
        self.assertEqual(filter_non_conflicting_courses(candidates, []), candidates)


class TestTimetableStore(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.storage_path = Path(self._tmpdir.name) / "timetables.json"
        self.store = TimetableStore(storage_path=self.storage_path)

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_normalize_course_fields(self):
        api_course = {
            "CourseNo": " 3t1002001 ",
            "CourseName": "普通心理學",
            "Node": "W3,W4",
            "ClassRoomNo": "普102",
            "CourseTeacher": "林老師",
            "CreditPoint": "3.0",
        }
        norm = normalize_course(api_course)
        self.assertEqual(
            norm,
            {
                "course_no": "3T1002001",
                "course_name": "普通心理學",
                "node": "W3,W4",
                "room": "普102",
                "teacher": "林老師",
                "credit": "3.0",
                "school": "NTU",
            },
        )

        # 兼容 Room 與 room
        self.assertEqual(normalize_course({"CourseNo": "CS1", "Room": "IB-201"})["room"], "IB-201")
        self.assertEqual(normalize_course({"course_no": "CS1", "room": "TR-309"})["room"], "TR-309")

    def test_add_import_dedup_remove_clear(self):
        user_id = 123456789

        # 單筆新增與重複防呆
        c1 = {
            "CourseNo": " cs1001701 ",
            "CourseName": "資料結構",
            "Node": "M3,M4",
            "ClassRoomNo": "RB-102",
            "CourseTeacher": "張教授",
            "CreditPoint": "3",
        }
        self.assertTrue(self.store.add_course(user_id, c1))
        self.assertFalse(self.store.add_course(user_id, c1))
        self.assertFalse(self.store.add_course(user_id, {"course_no": "   "}))

        # 批次匯入（含已存在重複、批內重複、空課號、外校課）
        batch = [
            {"CourseNo": "CS1001701", "CourseName": "重複課", "Node": "M3,M4"},
            {"CourseNo": "3N1001001", "CourseName": "師大課", "Node": "MA", "Room": "誠101"},
            {"CourseNo": "3n1001001", "CourseName": "批內重複師大課", "Node": "MA"},
            {"CourseNo": "3T2002001", "CourseName": "台大課", "Node": "R6,R7"},
            {"CourseNo": "", "CourseName": "無課號"},
        ]
        result = self.store.import_courses(user_id, batch)
        self.assertEqual([c["course_no"] for c in result["added"]], ["3N1001001", "3T2002001"])
        self.assertEqual(len(result["skipped"]), 3)

        # int 與 str user_id 互通，且取回清單修改不會汙染內部資料
        courses = self.store.get_courses(str(user_id))
        self.assertEqual([c["course_no"] for c in courses], ["CS1001701", "3N1001001", "3T2002001"])
        self.assertEqual(courses[1]["school"], "NTNU")
        self.assertEqual(courses[2]["school"], "NTU")
        courses[0]["course_name"] = "被外部竄改"
        self.assertEqual(self.store.get_courses(user_id)[0]["course_name"], "資料結構")

        # 移除單筆（大小寫與空白容錯）
        self.assertTrue(self.store.remove_course(user_id, " 3n1001001 "))
        self.assertFalse(self.store.remove_course(user_id, "NOT_EXIST"))
        self.assertEqual(
            [c["course_no"] for c in self.store.get_courses(user_id)],
            ["CS1001701", "3T2002001"],
        )

        # 清空課表
        removed_count = self.store.clear_timetable(user_id)
        self.assertEqual(removed_count, 2)
        self.assertEqual(self.store.get_courses(user_id), [])
        self.assertEqual(self.store.clear_timetable(user_id), 0)

    def test_persistence_across_restart(self):
        self.store.import_courses(
            999,
            [
                {
                    "CourseNo": "CS1001701",
                    "CourseName": "演算法",
                    "Node": "T3,T4",
                    "ClassRoomNo": "IB-301",
                    "CourseTeacher": "李教授",
                    "CreditPoint": "3",
                },
                {
                    "CourseNo": "3N3003001",
                    "CourseName": "教育心理學",
                    "Node": "WA,WB",
                    "Room": "樸201",
                    "CourseTeacher": "王教授",
                    "CreditPoint": "2",
                },
            ],
        )
        self.store.add_course(888, {"course_no": "3T0001001", "course_name": "微積分", "node": "M1,M2"})

        # 確認 JSON 已原子寫入且無殘留 .tmp 檔
        self.assertTrue(self.storage_path.exists())
        self.assertFalse(self.storage_path.with_suffix(".json.tmp").exists())
        raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        self.assertIn("999", raw)
        self.assertIn("888", raw)

        # 模擬重啟：建立新實例讀取同一 JSON
        reloaded_store = TimetableStore(storage_path=self.storage_path)
        courses_999 = reloaded_store.get_courses(999)
        self.assertEqual([c["course_no"] for c in courses_999], ["CS1001701", "3N3003001"])
        self.assertEqual(courses_999[0]["room"], "IB-301")
        self.assertEqual(courses_999[1]["school"], "NTNU")
        self.assertEqual(reloaded_store.get_courses(888)[0]["school"], "NTU")


class _FakeResponse:
    def __init__(self, data):
        self.data = data


class _FakeUserTimetablesQuery:
    def __init__(self, rows: list[dict], upsert_calls: list[dict]):
        self._rows = rows
        self._upsert_calls = upsert_calls
        self._op = "select"
        self._filters: dict[str, str] = {}
        self._payload = None

    def select(self, *_args, **_kwargs):
        self._op = "select"
        return self

    def delete(self):
        self._op = "delete"
        return self

    def upsert(self, payload, *, on_conflict: str = "", ignore_duplicates: bool = False):
        self._op = "upsert"
        self._payload = payload
        self._upsert_calls.append(
            {
                "payload": payload,
                "on_conflict": on_conflict,
                "ignore_duplicates": ignore_duplicates,
            }
        )
        return self

    def eq(self, col: str, val):
        self._filters[col] = str(val)
        return self

    def execute(self):
        if self._op == "select":
            matched = [
                dict(r)
                for r in self._rows
                if all(str(r.get(k, "")) == v for k, v in self._filters.items())
            ]
            return _FakeResponse(matched)

        if self._op == "upsert":
            inserted = []
            for row in self._payload or []:
                key = (row["user_id"], row["semester"], row["course_no"])
                exists = any(
                    (r["user_id"], r["semester"], r["course_no"]) == key for r in self._rows
                )
                if not exists:
                    self._rows.append(dict(row))
                    inserted.append(dict(row))
            return _FakeResponse(inserted)

        if self._op == "delete":
            removed = []
            kept = []
            for r in self._rows:
                if all(str(r.get(k, "")) == v for k, v in self._filters.items()):
                    removed.append(dict(r))
                else:
                    kept.append(r)
            self._rows[:] = kept
            return _FakeResponse(removed)

        return _FakeResponse([])


class _FakeSupabaseClient:
    def __init__(self):
        self.rows: list[dict] = []
        self.upsert_calls: list[dict] = []

    def table(self, name: str):
        assert name == "user_timetables"
        return _FakeUserTimetablesQuery(self.rows, self.upsert_calls)


class TestTimetableStoreSupabaseAndInMemory(unittest.TestCase):
    def test_in_memory_fallback_and_selective_clear(self):
        mem_store = TimetableStore(storage_path=None, supabase=None, auto_supabase=False)
        mem_store.import_courses(
            "u1",
            [{"CourseNo": "CS1001301", "CourseName": "計算機概論", "Node": "M3,M4"}],
            source="required",
        )
        mem_store.import_courses(
            "u1",
            [{"CourseNo": "GE2001301", "CourseName": "藝術鑑賞", "Node": "W6,W7"}],
            source="manual",
        )
        courses = mem_store.get_courses("u1")
        self.assertEqual(len(courses), 2)
        self.assertEqual({c["course_no"]: c["source"] for c in courses}, {"CS1001301": "required", "GE2001301": "manual"})

        # 只清空 required，保留 manual
        removed = mem_store.clear_timetable("u1", source="required")
        self.assertEqual(removed, 1)
        remaining = mem_store.get_courses("u1")
        self.assertEqual([c["course_no"] for c in remaining], ["GE2001301"])

    def test_supabase_crud_upsert_dedup_and_source_preservation(self):
        fake_sb = _FakeSupabaseClient()
        store = TimetableStore(supabase=fake_sb, default_semester="1151")

        # 1. 手動新增
        res1 = store.import_courses(
            "u_sb",
            [{"CourseNo": "CS3001301", "CourseName": "作業系統", "Node": "M3,M4"}],
            source="manual",
            semester="1151",
        )
        self.assertEqual(len(res1["added"]), 1)
        self.assertEqual(fake_sb.upsert_calls[-1]["on_conflict"], "user_id,semester,course_no")
        self.assertTrue(fake_sb.upsert_calls[-1]["ignore_duplicates"])

        # 2. 匯入必修包含重複課號 -> 不應報錯，也不應覆蓋原 manual source
        res2 = store.import_courses(
            "u_sb",
            [
                {"CourseNo": "CS3001301", "CourseName": "作業系統", "Node": "M3,M4"},
                {"CourseNo": "CS1001301", "CourseName": "計算機概論", "Node": "T2,T3"},
            ],
            source="required",
            semester="1151",
        )
        self.assertEqual([c["course_no"] for c in res2["added"]], ["CS1001301"])
        self.assertEqual([c["course_no"] for c in res2["skipped"]], ["CS3001301"])

        fetched = store.get_courses("u_sb", semester="1151")
        self.assertEqual(
            {c["course_no"]: c["source"] for c in fetched},
            {"CS3001301": "manual", "CS1001301": "required"},
        )

        # 3. 單筆移除
        self.assertTrue(store.remove_course("u_sb", "CS3001301", semester="1151"))
        self.assertFalse(store.remove_course("u_sb", "CS3001301", semester="1151"))
        self.assertEqual([c["course_no"] for c in store.get_courses("u_sb", semester="1151")], ["CS1001301"])

        # 4. 依 source='required' 清空
        self.assertEqual(store.clear_timetable("u_sb", semester="1151", source="required"), 1)
        self.assertEqual(store.get_courses("u_sb", semester="1151"), [])


class TestSyncTrackingToTimetable(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = TimetableStore(storage_path=Path(self._tmp.name) / "tt.json")

    def tearDown(self):
        self._tmp.cleanup()

    def _sources(self, user_id="u1"):
        return {c["course_no"]: c["source"] for c in self.store.get_courses(user_id)}

    def test_track_adds_course_with_tracking_source(self):
        self.assertTrue(
            sync_tracking_to_timetable("u1", "CS1001301", "程式設計", tracked=True, store=self.store)
        )
        self.assertEqual(self._sources(), {"CS1001301": "tracking"})
        # 重複同步不重複加入
        self.assertFalse(
            sync_tracking_to_timetable("u1", "CS1001301", "程式設計", tracked=True, store=self.store)
        )
        self.assertEqual(self._sources(), {"CS1001301": "tracking"})

    def test_untrack_removes_only_tracking_source(self):
        sync_tracking_to_timetable("u1", "CS1001301", "程式設計", tracked=True, store=self.store)
        self.store.add_course("u1", {"course_no": "GE1001301", "course_name": "通識"}, source="manual")
        self.store.add_course("u1", {"course_no": "CS2001301", "course_name": "必修"}, source="required")

        self.assertTrue(sync_tracking_to_timetable("u1", "CS1001301", tracked=False, store=self.store))
        self.assertEqual(self._sources(), {"GE1001301": "manual", "CS2001301": "required"})

        # 手動／必修來源的課取消追蹤時不被移出
        self.assertFalse(sync_tracking_to_timetable("u1", "GE1001301", tracked=False, store=self.store))
        self.assertFalse(sync_tracking_to_timetable("u1", "CS2001301", tracked=False, store=self.store))
        self.assertEqual(self._sources(), {"GE1001301": "manual", "CS2001301": "required"})

    def test_track_does_not_override_existing_source(self):
        self.store.add_course("u1", {"course_no": "CS1001301", "course_name": "程式設計"}, source="required")
        self.assertFalse(
            sync_tracking_to_timetable("u1", "CS1001301", "程式設計", tracked=True, store=self.store)
        )
        self.assertEqual(self._sources(), {"CS1001301": "required"})
        # 之後取消追蹤也不會把必修課拿掉
        self.assertFalse(sync_tracking_to_timetable("u1", "CS1001301", tracked=False, store=self.store))
        self.assertEqual(self._sources(), {"CS1001301": "required"})

    def test_empty_course_no_is_noop(self):
        self.assertFalse(sync_tracking_to_timetable("u1", "  ", tracked=True, store=self.store))
        self.assertEqual(self._sources(), {})


if __name__ == "__main__":
    unittest.main()
