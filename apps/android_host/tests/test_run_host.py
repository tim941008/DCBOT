"""Unit tests for apps/android_host/scripts/run_host.py."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import run_host  # noqa: E402


class TestRunHostCloudFeatures(unittest.TestCase):
    def test_exponential_backoff_progression_and_cap(self):
        self.assertEqual(run_host._compute_backoff(1), 5)
        self.assertEqual(run_host._compute_backoff(2), 10)
        self.assertEqual(run_host._compute_backoff(3), 20)
        self.assertEqual(run_host._compute_backoff(4), 40)
        self.assertEqual(run_host._compute_backoff(5), 60)
        self.assertEqual(run_host._compute_backoff(10), 60)

    def test_system_metrics_returns_disk_stats(self):
        metrics = run_host.get_system_metrics()
        self.assertIn("disk_free_gb", metrics)
        self.assertIn("disk_total_gb", metrics)
        self.assertGreater(metrics["disk_total_gb"], 0)

    def test_detect_tunnel_command_priority(self):
        env_map = {
            "MCP_PORT": "8765",
            "NGROK_AUTHTOKEN": "tok_123",
            "NGROK_DOMAIN": "demo.ngrok-free.dev",
        }
        with (
            patch.object(run_host, "_read_env_value", side_effect=lambda k: env_map.get(k, "")),
            patch("shutil.which", side_effect=lambda n: "/usr/bin/ngrok" if n == "ngrok" else "/usr/bin/proot-distro"),
        ):
            mode, cmd, known = run_host._detect_tunnel_command()
            self.assertEqual(mode, "ngrok")
            self.assertEqual(cmd[0], "/usr/bin/proot-distro")
            self.assertIn("--url=https://demo.ngrok-free.dev", cmd)
            self.assertEqual(known, "https://demo.ngrok-free.dev")

    def test_detect_tunnel_off_without_ngrok_config(self):
        # 缺 token 或網域任一 -> 不開 tunnel（只用 ngrok 固定網址）
        for env_map in (
            {"MCP_PORT": "8765", "NGROK_AUTHTOKEN": "", "NGROK_DOMAIN": "demo.ngrok-free.dev"},
            {"MCP_PORT": "8765", "NGROK_AUTHTOKEN": "tok_123", "NGROK_DOMAIN": ""},
            {"MCP_PORT": "8765", "NGROK_AUTHTOKEN": "", "NGROK_DOMAIN": ""},
        ):
            with patch.object(run_host, "_read_env_value", side_effect=lambda k, m=env_map: m.get(k, "")):
                mode, cmd, known = run_host._detect_tunnel_command()
                self.assertEqual(mode, "off")
                self.assertEqual(cmd, [])
                self.assertEqual(known, "")
                with patch.object(run_host, "_read_env_value", side_effect=lambda k, m=env_map: m.get(k, "")):
                    self.assertTrue(run_host._ngrok_missing_reason())

    def test_tunnel_url_regex_matching(self):
        self.assertEqual(
            run_host._NGROK_RE.search("url=https://captive-imperfect-unmarked.ngrok-free.dev").group(0),
            "https://captive-imperfect-unmarked.ngrok-free.dev",
        )

    def test_handle_moodle_bind_validation(self):
        code, resp = run_host.handle_moodle_bind({"discord_user_id": "bad", "link": "dcbot://token=abc"})
        self.assertEqual(code, 400)
        self.assertFalse(resp["ok"])

        code2, resp2 = run_host.handle_moodle_bind(
            {"discord_user_id": "123456789012345678", "link": "dcbot://token=abc"},
            binder=lambda uid, lnk: {"account": "王小明", "course_count": 5},
        )
        self.assertEqual(code2, 200)
        self.assertTrue(resp2["ok"])
        self.assertEqual(resp2["course_count"], 5)


    def test_pull_from_github_deploys_assets(self):
        # 主機扁平佈局：apps/dcbot/assets/*.mp4 必須一起部署到
        # ROOT_DIR/assets，否則教學影片在主機上永遠附不上
        import io
        import tempfile
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("DCBOT-main/apps/dcbot/bot.py", "# bot\n")
            zf.writestr("DCBOT-main/apps/dcbot/mcp_tutorial.py", "# tutorial\n")
            zf.writestr(
                "DCBOT-main/apps/dcbot/assets/gemini-mcp-tutorial.mp4", "QUJD\n"
            )
            zf.writestr("DCBOT-main/apps/dcbot/tests/test_x.py", "# skip\n")
        raw = buf.getvalue()

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return raw

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with (
                patch.object(run_host, "ROOT_DIR", root),
                patch.object(
                    run_host, "_fetch_latest_github_sha", return_value=("a" * 40, "msg")
                ),
                patch.object(run_host.urllib.request, "urlopen", return_value=_Resp()),
                patch.object(run_host, "save_host_config"),
                patch.object(run_host, "restart_bot_request"),
            ):
                self.assertTrue(run_host._pull_from_github(force=True))
            self.assertTrue((root / "bot.py").is_file())
            self.assertEqual(
                (root / "assets" / "gemini-mcp-tutorial.mp4").read_text(), "QUJD\n"
            )
            self.assertFalse((root / "tests").exists())

    def _zip_resp(self, files: dict[str, str]):
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in files.items():
                zf.writestr(f"DCBOT-main/{name}", content)
        raw = buf.getvalue()

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return raw

        return _Resp()

    def test_pull_self_update_marks_repull_and_restarts(self):
        # 雞生蛋防護：拉到新版 run_host.py 時不能把 deployed_sha 標成最新，
        # 要標 repull_pending 並自我重啟，讓新版程序重新拉取補齊 assets
        import tempfile

        resp = self._zip_resp({
            "apps/dcbot/bot.py": "# bot\n",
            "apps/dcbot/assets/gemini-mcp-tutorial.mp4": "QUJD\n",
            "apps/android_host/scripts/run_host.py": "# new supervisor\n",
        })
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "run_host.py").write_text("# old supervisor\n")
            with (
                patch.object(run_host, "ROOT_DIR", root),
                patch.object(run_host, "deployed_sha", "a" * 40),
                patch.object(run_host, "repull_pending", False),
                patch.object(
                    run_host, "_fetch_latest_github_sha", return_value=("b" * 40, "msg")
                ),
                patch.object(run_host.urllib.request, "urlopen", return_value=resp),
                patch.object(run_host, "save_host_config") as save,
                patch.object(run_host, "_self_restart") as self_restart,
                patch.object(run_host, "restart_bot_request"),
            ):
                self.assertTrue(run_host._pull_from_github(force=True))
                # deployed_sha 維持舊值、repull_pending 標記、自我重啟被呼叫
                self.assertEqual(run_host.deployed_sha, "a" * 40)
                self.assertTrue(run_host.repull_pending)
                self_restart.assert_called_once_with()
                save.assert_called()
            self.assertEqual((root / "run_host.py").read_text(), "# new supervisor\n")
            self.assertTrue((root / "assets" / "gemini-mcp-tutorial.mp4").is_file())

    def test_auto_deploy_action_repull_cases(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with (
                patch.object(run_host, "ROOT_DIR", root),
                patch.object(run_host, "deployed_sha", "a" * 40),
                patch.object(run_host, "repull_pending", False),
                patch.object(run_host, "_asset_repull_attempted", False),
            ):
                # SHA 相同但 assets 缺失 -> 補拉一次
                self.assertEqual(run_host._auto_deploy_action("a" * 40), "pull")
                # 已嘗試過就不再迴圈重拉
                with patch.object(run_host, "_asset_repull_attempted", True):
                    self.assertEqual(run_host._auto_deploy_action("a" * 40), "none")
                # assets 補齊後 SHA 相同 -> 不拉
                asset = root / "assets" / "gemini-mcp-tutorial.mp4"
                asset.parent.mkdir(parents=True)
                asset.write_bytes(b"x" * 10)
                self.assertEqual(run_host._auto_deploy_action("a" * 40), "none")
                # 新 SHA -> 拉
                self.assertEqual(run_host._auto_deploy_action("b" * 40), "pull")
                # repull_pending 即使 SHA 相同也要拉
                with patch.object(run_host, "repull_pending", True):
                    self.assertEqual(run_host._auto_deploy_action("a" * 40), "pull")
            with (
                patch.object(run_host, "ROOT_DIR", root),
                patch.object(run_host, "deployed_sha", ""),
                patch.object(run_host, "repull_pending", False),
                patch.object(run_host, "_asset_repull_attempted", False),
            ):
                # 首次且 assets 已存在 -> 只記基準
                self.assertEqual(run_host._auto_deploy_action("a" * 40), "baseline")


if __name__ == "__main__":
    unittest.main()
