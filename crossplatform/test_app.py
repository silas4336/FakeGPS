"""crossplatform/app.py 的單元測試（只用標準庫）。執行：cd crossplatform && py -m unittest -v"""
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import app

_SETTINGS_TMP = None


def setUpModule():
    # 設定檔改指到暫存資料夾：測試不讀也不寫使用者真正的 ~/.fakegps/settings.json
    global _SETTINGS_TMP
    import tempfile
    _SETTINGS_TMP = mock.patch.object(app, "SETTINGS", Path(tempfile.mkdtemp()) / "settings.json")
    _SETTINGS_TMP.start()


def tearDownModule():
    _SETTINGS_TMP.stop()


LAT0, LON0 = 25.0, 121.5
LAT1 = 25.001  # 往北 0.001 度 ≈ 111.19 m


def trkpts(gpx):
    return [(float(a), float(b)) for a, b in re.findall(r'<trkpt lat="([^"]+)" lon="([^"]+)"', gpx)]


class MakeGpxTest(unittest.TestCase):
    def test_interpolates_along_route_at_speed(self):
        pts = trkpts(app.make_gpx([(LAT0, LON0), (LAT1, LON0)], mps=1.4))
        self.assertEqual(pts[0], (LAT0, LON0))
        # 111.19 m / 1.4 m/s → 每秒一點，79 步 + 起點
        self.assertGreaterEqual(len(pts), 80)
        step = pts[1][0] - pts[0][0]
        self.assertAlmostEqual(step * 111195, 1.4, places=1)
        self.assertTrue(all(b[0] >= a[0] for a, b in zip(pts, pts[1:])))

    def test_single_point_route(self):
        pts = trkpts(app.make_gpx([(LAT0, LON0)], mps=1.4))
        self.assertTrue(pts and all(p == (LAT0, LON0) for p in pts))

    def test_timestamps_one_second_apart(self):
        gpx = app.make_gpx([(LAT0, LON0), (LAT1, LON0)], mps=13.9)
        times = re.findall(r"<time>([^<]+)</time>", gpx)
        self.assertEqual(len(times), len(trkpts(gpx)))
        self.assertEqual(len(set(times)), len(times))


class TunnelCmdsTest(unittest.TestCase):
    def test_set_puts_rsd_before_double_dash(self):
        cmd = app._device_cmds("fd00::1", 51234, lat=-33.8, lon=151.2)["set"]
        self.assertLess(cmd.index("--rsd"), cmd.index("--"))
        self.assertEqual(cmd[cmd.index("--rsd"):], ["--rsd", "fd00::1", "51234", "--", "-33.8", "151.2"])

    def test_tunnel_tries_lockdown_first_then_remote(self):
        # CLAUDE.md：iOS 17.4+ 實測必須用 lockdown start-tunnel，remote 只當舊 iOS 的 fallback
        lockdown, remote = app._tunnel_cmds("UDID-1")
        self.assertEqual(lockdown[:2], ["lockdown", "start-tunnel"])
        self.assertEqual(remote[:2], ["remote", "start-tunnel"])
        for cmd in (lockdown, remote):
            self.assertEqual(cmd[cmd.index("--udid") + 1], "UDID-1")
            self.assertIn("--script-mode", cmd)
        self.assertEqual(remote[remote.index("-p") + 1], "tcp")

    def test_mount_and_play_carry_rsd(self):
        c = app._device_cmds("fd00::1", 51234, gpx="r.gpx")
        self.assertEqual(c["mount"][-3:], ["--rsd", "fd00::1", "51234"])
        self.assertEqual(c["play"][-4:], ["r.gpx", "--rsd", "fd00::1", "51234"])


FAKE = str(Path(__file__).resolve().parent / "devtools" / "fake_pmd3")


def py_proc(code):
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


class WaitForRsdTest(unittest.TestCase):
    def test_deadline_applies_even_when_child_is_silent(self):
        p = py_proc("import time;print('starting',flush=True);time.sleep(30)")
        t = time.monotonic()
        rsd, lines, why = app.wait_for_rsd(p, 1)
        p.kill()
        p.wait()  # 收掉子程序（pipe 由 wait_for_rsd 的讀取執行緒關閉）
        self.assertLess(time.monotonic() - t, 3)
        self.assertEqual((rsd, why, lines), (None, "timeout", ["starting"]))

    def test_exit_returns_full_output(self):
        p = py_proc("print('a');print('b');raise SystemExit(1)")
        rsd, lines, why = app.wait_for_rsd(p, 5)
        p.wait()
        self.assertEqual((rsd, why, lines), (None, "exited", ["a", "b"]))

    def test_parses_host_port(self):
        p = py_proc("import time;print('log');print('fd00::1 51234',flush=True);time.sleep(30)")
        rsd, _, why = app.wait_for_rsd(p, 5)
        p.kill()
        p.wait()  # 收掉子程序（pipe 由 wait_for_rsd 的讀取執行緒關閉）
        self.assertEqual((rsd, why), (("fd00::1", "51234"), None))

    def test_output_after_rsd_kept_in_tail_and_reported_when_tunnel_dies(self):
        import collections
        tail = collections.deque(maxlen=app.TUNNEL_TAIL)
        p = py_proc("import time;print('fd00::1 51234',flush=True);time.sleep(0.5);"
                    "print('ConnectionAbortedError: Device is not connected',flush=True);raise SystemExit(3)")
        rsd, _, _ = app.wait_for_rsd(p, 5, tail)
        saved = dict(app._tunnel)
        try:
            app._tunnel.update(proc=p, host=rsd[0], port=rsd[1], tail=tail)
            self.assertIsNone(app.tunnel_lost())  # 還活著：不算中斷
            p.wait()
            for _ in range(50):  # 讀取執行緒讀到最後一行要一點時間
                if tail:
                    break
                time.sleep(0.05)
            lost = app.tunnel_lost()
            self.assertEqual(lost["code"], 3)
            self.assertIn("Device is not connected", lost["detail"])
            self.assertTrue(lost["hint"])
            with mock.patch.object(app, "detect_devices", return_value=[]):  # 不要真的去跑 usbmux list
                st = app.status()
            self.assertFalse(st["tunnel_up"])
            self.assertEqual(st["tunnel_lost"]["code"], 3)
        finally:
            app._tunnel.clear()
            app._tunnel.update(saved)


class CurlJsonTest(unittest.TestCase):
    """OSRM／地名服務回 UTF-8（中文路名）；不能用系統預設編碼（繁中 Windows 是 cp950）解，
    否則解碼失敗 → 路線退回直線、搜尋沒結果。"""

    def test_utf8_body_with_chinese_names(self):
        body = '{"routes":[{"name":"忠孝東路五段；信義路；松高路；市府路"}]}'
        real_run = subprocess.run

        def fake_curl(cmd, **kw):  # 用真的子程序吐 UTF-8 bytes，讓解碼走 app 實際的參數
            return real_run([sys.executable, "-c", "import sys;sys.stdout.buffer.write(sys.argv[1].encode('utf-8'))",
                             body], **kw)

        with mock.patch.object(app.shutil, "which", return_value="curl"), \
                mock.patch.object(app.subprocess, "run", side_effect=fake_curl):
            d = app._curl_json("https://example.invalid/x")
        self.assertEqual(d["routes"][0]["name"], "忠孝東路五段；信義路；松高路；市府路")


class HintTest(unittest.TestCase):
    def test_known_errors_map_to_actions(self):
        self.assertIn("開發者模式", app.hint_for("DeveloperModeIsNotEnabledError", "x"))
        self.assertIn("系統管理員", app.hint_for("PermissionError: [WinError 5] Access is denied", "x"))
        self.assertEqual(app.hint_for("INFO starting tunnel", "fallback"), "fallback")


@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE})
class StartTunnelWithFakeTest(unittest.TestCase):
    def tearDown(self):
        if app.proc_alive(app._tunnel["proc"]):
            app._tunnel["proc"].kill()
            app._tunnel["proc"].wait()
        app._tunnel.update(proc=None, host=None, port=None, step=None, mounted=False)

    def test_ok_runs_mount(self):
        r = app.start_tunnel()
        self.assertEqual(r, {"ok": True, "rsd": "fd00::1 51234"})

    def test_failure_reports_step_hint_and_full_output(self):
        with mock.patch.dict(os.environ, {"FAKE_TUNNEL": "fail"}):
            r = app.start_tunnel()
        self.assertEqual(r["step"], "tunnel")
        self.assertIn("開發者模式", r["error"])
        # 兩種 tunnel 都試過，完整輸出都要回給使用者
        self.assertIn("$ pymobiledevice3 lockdown start-tunnel", r["detail"])
        self.assertIn("$ pymobiledevice3 remote start-tunnel", r["detail"])
        self.assertIn("DeveloperModeIsNotEnabledError", r["detail"])

    def test_falls_back_to_remote_when_lockdown_fails(self):
        with mock.patch.dict(os.environ, {"FAKE_LOCKDOWN": "fail"}), \
                mock.patch.object(app.subprocess, "Popen", wraps=app.subprocess.Popen) as po:
            r = app.start_tunnel()
        self.assertTrue(r["ok"])
        tunnels = [c.args[0][3] for c in po.call_args_list if "start-tunnel" in c.args[0]]
        self.assertEqual(tunnels, ["lockdown", "remote"])

    def test_mount_failure_is_not_connected_and_retry_reuses_tunnel(self):
        with mock.patch.dict(os.environ, {"FAKE_MOUNT": "fail"}):
            r = app.start_tunnel()
        self.assertEqual(r["step"], "mount")
        proc = app._tunnel["proc"]
        self.assertTrue(app.proc_alive(proc))  # tunnel 本身是好的
        self.assertFalse(app.tunnel_ready())
        with mock.patch.object(app, "detect_devices", return_value=[]):
            self.assertFalse(app.status()["tunnel_up"])  # 畫面不能顯示已連線，連線鈕要能再按
        self.assertEqual(app.set_location(LAT0, LON0), {"ok": False, "error": "請先連線手機"})
        self.assertFalse(app.play_route([(LAT0, LON0), (LAT1, LON0)], 1.4)["ok"])
        r = app.start_tunnel()  # 再按一次：沿用同一條 tunnel，只重掛 DDI
        self.assertTrue(r["ok"])
        self.assertIs(app._tunnel["proc"], proc)
        self.assertTrue(app.tunnel_ready())

    def test_hang_times_out(self):
        with mock.patch.dict(os.environ, {"FAKE_TUNNEL": "hang"}), mock.patch.object(app, "TUNNEL_TIMEOUT", 2):
            t = time.monotonic()
            r = app.start_tunnel()
        self.assertLess(time.monotonic() - t, 10)
        self.assertEqual(r["step"], "tunnel")
        self.assertIn("逾時", r["error"])


class GpxEndpointTest(unittest.TestCase):
    def test_route_ends_exactly_at_destination(self):
        pts, total, truncated = app.gpx_points([(LAT0, LON0), (LAT1, LON0)], 1.4)
        self.assertEqual(pts[-1], (LAT1, LON0))
        self.assertAlmostEqual(total, 111.19, places=1)
        self.assertFalse(truncated)

    def test_long_route_reports_truncation(self):
        pts, _, truncated = app.gpx_points([(LAT0, LON0), (LAT0 + 1, LON0)], 1.4)
        self.assertTrue(truncated)
        self.assertEqual(len(pts), app.MAX_GPX_POINTS + 1)


@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE})
class MovementWithFakeTest(unittest.TestCase):
    """用假 pymobiledevice3 跑 HTTP 端點：set → route（預設起點）→ stop。"""

    @classmethod
    def setUpClass(cls):
        import tempfile
        import threading
        from http.server import ThreadingHTTPServer
        cls.tmp = Path(tempfile.mkdtemp())
        cls.patches = [mock.patch.object(app, n, cls.tmp / f) for n, f in
                       (("RECENTS", "r.json"), ("BOOKMARKS", "b.json"), ("ROUTE_GPX", "r.gpx"))]
        cls.patches.append(mock.patch.object(app, "route_coords", lambda s, e, m: [tuple(s), tuple(e)]))
        for p in cls.patches:
            p.start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()  # 關掉監聽 socket
        for p in cls.patches:
            p.stop()

    def tearDown(self):
        app.stop_sim()
        if app.proc_alive(app._tunnel["proc"]):
            app._tunnel["proc"].kill()
            app._tunnel["proc"].wait()
        app._tunnel.update(proc=None, host=None, port=None, step=None, mounted=False)
        app._last.update(lat=None, lon=None)

    def post(self, path, body=None, expect=200):
        import json
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}{path}",
                                     data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Origin": f"http://127.0.0.1:{self.srv.server_port}"})
        try:
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, expect)
                return json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                self.assertEqual(e.code, expect)
                return json.load(e)
            finally:
                e.close()

    def test_nudge_set_skips_recents(self):
        import json
        self.assertTrue(self.post("/api/start")["ok"])
        self.post("/api/set", {"lat": LAT0, "lon": LON0, "label": "A"})
        self.post("/api/set", {"lat": LAT1, "lon": LON0, "nudge": True})
        rec = json.loads(app.RECENTS.read_text(encoding="utf-8"))
        self.assertEqual([r["lat"] for r in rec].count(LAT1), 0)
        self.assertEqual(app._last["lat"], LAT1)

    def test_route_without_start_or_last_position_errors(self):
        r = self.post("/api/route", {"elat": LAT1, "elon": LON0})
        self.assertFalse(r["ok"])
        self.assertIn("沒有起點", r["error"])

    def test_set_then_route_from_last_position_then_stop(self):
        self.assertTrue(self.post("/api/start")["ok"])
        r = self.post("/api/set", {"lat": LAT0, "lon": LON0})
        self.assertEqual(r, {"ok": True, "confirmed": False})
        r = self.post("/api/route", {"elat": LAT1, "elon": LON0, "mode": "walk"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["path"][0], [LAT0, LON0])
        self.assertEqual(r["path"][-1], [LAT1, LON0])
        self.assertEqual(r["duration_s"], len(r["path"]) - 1)
        st = app.status()
        self.assertTrue(st["simulating"])
        self.assertEqual(st["route_duration"], r["duration_s"])
        self.assertEqual(self.post("/api/stop"), {"ok": True})
        self.assertFalse(app.status()["simulating"])
        # 剛開始就停 → 最近位置應在起點附近，而非終點
        self.assertAlmostEqual(app._last["lat"], LAT0, places=4)


class StatusPollingTest(unittest.TestCase):
    def setUp(self):
        app._dev.update(list=[], at=None, udid=None)

    tearDown = setUp

    def test_status_reuses_cached_device(self):
        dev = {"udid": "U", "name": "N", "version": "18"}
        with mock.patch.object(app, "detect_devices", return_value=[dev]) as det:
            for _ in range(5):
                self.assertEqual(app.status()["device_name"], "N")
        self.assertEqual(det.call_count, 1)

    def test_cache_expires_and_connect_forces_fresh(self):
        with mock.patch.object(app, "detect_devices", return_value=[]) as det:
            app.status()
            app._dev["at"] -= app.DEVICE_TTL + 1
            app.status()
            self.assertEqual(det.call_count, 2)
            app.start_tunnel()
            self.assertEqual(det.call_count, 3)


@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE, "FAKE_DEVICES": "2"})
class MultiDeviceTest(unittest.TestCase):
    def setUp(self):
        app._dev.update(list=[], at=None, udid=None)

    def tearDown(self):
        if app.proc_alive(app._tunnel["proc"]):
            app._tunnel["proc"].kill()
            app._tunnel["proc"].wait()
        app._tunnel.update(proc=None, host=None, port=None, step=None, dev=None, mounted=False)
        self.setUp()

    def test_lists_all_and_selected_one_is_used_for_tunnel(self):
        st = app.status()
        self.assertEqual([d["udid"] for d in st["devices"]], ["0000FAKE-1", "0000FAKE-2"])
        self.assertEqual(st["device_udid"], "0000FAKE-1")
        self.assertEqual(app.select_device("0000FAKE-2"), {"ok": True})
        self.assertEqual(app.select_device("nope")["ok"], False)
        with mock.patch.object(app.subprocess, "Popen", wraps=app.subprocess.Popen) as po:
            self.assertTrue(app.start_tunnel()["ok"])
        tunnel = next(c.args[0] for c in po.call_args_list if "start-tunnel" in c.args[0])
        self.assertIn("0000FAKE-2", tunnel)
        self.assertEqual(app.status()["device_name"], "Fake iPhone 2")
        self.assertFalse(app.select_device("0000FAKE-1")["ok"])  # 連線中不能切換


class RouteCoordsTest(unittest.TestCase):
    """步行／騎車要走有對應路網的服務；服務失敗或回空路線要依序退回，不能讓 gpx_points IndexError"""
    S, E = (LAT0, LON0), (LAT1, LON0)
    GOOD = {"routes": [{"geometry": {"coordinates": [[LON0, LAT0], [LON0, 25.0005], [LON0, LAT1]]}}]}

    def call(self, mode, answers):
        urls = []

        def fake(url, timeout=15):
            urls.append(url)
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        with mock.patch.object(app, "_curl_json", side_effect=fake):
            return app.route_coords(self.S, self.E, mode), urls

    def test_mode_picks_matching_profile(self):
        for mode, prof in (("walk", "routed-foot"), ("bike", "routed-bike"), ("drive", "routed-car")):
            r, urls = self.call(mode, [self.GOOD])
            self.assertIn(f"/{prof}/", urls[0])
            self.assertEqual(r, [(LAT0, LON0), (25.0005, LON0), (LAT1, LON0)])

    def test_falls_back_to_osrm_then_straight_line(self):
        r, urls = self.call("bike", [RuntimeError("down"), self.GOOD])
        self.assertIn("router.project-osrm.org", urls[1])
        self.assertEqual(len(r), 3)
        empty = {"routes": [{"geometry": {"coordinates": []}}]}
        r, urls = self.call("walk", [empty, {"code": "NoRoute"}])
        self.assertEqual(r, [self.S, self.E])
        self.assertEqual(len(urls), 2)

    def test_gpx_points_rejects_empty_route(self):
        with self.assertRaises(ValueError):
            app.gpx_points([], 1.4)


class JloadTest(unittest.TestCase):
    def test_non_list_or_bad_items_become_empty(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        f = d / "bm.json"
        for text, want in (('{"a": 1}', []), ("壞掉", []), ('[1, {"name": "x"}, {"name": "家", "lat": 1, "lon": 2}]',
                                                        [{"name": "家", "lat": 1, "lon": 2}])):
            f.write_text(text, encoding="utf-8")
            self.assertEqual(app.jload(f), want, text)
        self.assertEqual(app.jload(d / "沒有.json"), [])


class CoordTest(unittest.TestCase):
    def test_accepts_numbers_in_range(self):
        self.assertEqual(app.coord({"lat": 25, "lon": 121.5}, "lat", "lon"), (25.0, 121.5))

    def test_rejects_bad_values(self):
        for lat, lon in (("25", 121), (True, 121), (None, 121), (91, 0), (0, -181), (float("nan"), 0)):
            with self.subTest(lat=lat, lon=lon), self.assertRaises(ValueError):
                app.coord({"lat": lat, "lon": lon}, "lat", "lon")


class ClearLocationTest(unittest.TestCase):
    def tearDown(self):
        app._tunnel.update(proc=None, host=None, port=None, step=None, mounted=False)

    def test_without_tunnel_is_not_reported_as_restored(self):
        # 原本回 ok，畫面顯示「已清除，恢復真實 GPS」，其實沒連線、什麼都沒送（12/10 r6）
        with mock.patch.object(app, "run") as run:
            r = app.clear_location()
        self.assertFalse(r["ok"])
        self.assertIn("請先連線", r["error"])
        run.assert_not_called()

    def test_failed_clear_is_reported(self):
        app._tunnel.update(host="fd00::1", port="51234")
        with mock.patch.object(app, "run", return_value=(1, "", "ConnectionResetError")):
            r = app.clear_location()
        self.assertFalse(r["ok"])
        self.assertIn("清除位置失敗", r["error"])
        self.assertIn("ConnectionResetError", r["detail"])

    def test_successful_clear(self):
        app._tunnel.update(host="fd00::1", port="51234")
        with mock.patch.object(app, "run", return_value=(0, "", "")) as run:
            self.assertEqual(app.clear_location(), {"ok": True})
        self.assertEqual(run.call_args.args[0][:4], ["developer", "dvt", "simulate-location", "clear"])


class SettingsTest(unittest.TestCase):
    def tearDown(self):
        app.SETTINGS.unlink(missing_ok=True)

    def test_missing_or_broken_file_uses_defaults(self):
        self.assertEqual(app.load_settings(), {"restore_on_exit": True})
        for text in ("{壞掉", "[]", '"x"', '{"restore_on_exit": "false"}', '{"restore_on_exit": 0}'):
            app.SETTINGS.write_text(text, encoding="utf-8")
            self.assertEqual(app.load_settings(), {"restore_on_exit": True}, text)

    def test_save_and_reload(self):
        self.assertEqual(app.save_settings({"restore_on_exit": False}),
                         {"ok": True, "settings": {"restore_on_exit": False}})
        self.assertEqual(app.load_settings(), {"restore_on_exit": False})

    def test_rejects_unknown_key_and_non_bool(self):
        for b in ({"other": True}, {"restore_on_exit": "no"}, {"restore_on_exit": 1}):
            with self.assertRaises(ValueError):
                app.save_settings(b)
        self.assertFalse(app.SETTINGS.exists())


@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE})
class ShutdownRestoreTest(unittest.TestCase):
    """關程式時恢復真實位置：預設開，關掉就不清；清除失敗也要把子程序收掉。"""

    def tearDown(self):
        # 類別上的 patch.dict 不涵蓋 tearDown：這裡也要用假 pymobiledevice3，關閉時的清除才不會去叫真的
        with mock.patch.dict(os.environ, {"PYTHONPATH": FAKE}):
            app.shutdown()
        app._last.update(lat=None, lon=None)
        app.SETTINGS.unlink(missing_ok=True)

    def connect_and_set(self):
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])
        return app._tunnel["proc"], app._sim["proc"]

    def clear_calls(self, run):
        return [c for c in run.call_args_list if c.args[0][:4] == ["developer", "dvt", "simulate-location", "clear"]]

    def test_default_clears_location_before_closing_tunnel(self):
        tunnel, sim = self.connect_and_set()
        seen = []
        real = app.run

        def spy(args, timeout=90, on_start=None):
            seen.append(app.proc_alive(tunnel))  # 清除時 tunnel 必須還活著，不然送不出去
            return real(args, timeout)

        with mock.patch.object(app, "run", side_effect=spy) as run:
            self.assertEqual(app.shutdown(), {"ok": True})
        self.assertEqual(len(self.clear_calls(run)), 1)
        self.assertEqual(seen, [True])
        self.assertIsNotNone(tunnel.poll())
        self.assertIsNotNone(sim.poll())

    def test_disabled_keeps_simulated_location(self):
        app.save_settings({"restore_on_exit": False})
        tunnel, sim = self.connect_and_set()
        with mock.patch.object(app, "run") as run:
            self.assertIsNone(app.shutdown())
        run.assert_not_called()
        self.assertIsNotNone(tunnel.poll())
        self.assertIsNotNone(sim.poll())

    def test_without_tunnel_nothing_to_clear(self):
        with mock.patch.object(app, "run") as run:
            self.assertIsNone(app.shutdown())
        run.assert_not_called()

    def test_failed_clear_still_stops_everything(self):
        tunnel, sim = self.connect_and_set()
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(app, "run", return_value=(1, "", "ConnectionResetError")), contextlib.redirect_stdout(out):
            r = app.shutdown()
        self.assertIn("關閉時恢復真實位置失敗", out.getvalue())
        self.assertFalse(r["ok"])
        self.assertIn("清除位置失敗", r["error"])
        self.assertIsNotNone(tunnel.poll())
        self.assertIsNotNone(sim.poll())
        self.assertIsNone(app._tunnel["proc"])
        self.assertFalse(app.tunnel_ready())


class TunnelLockTest(unittest.TestCase):
    def test_second_connect_while_connecting_is_rejected(self):
        self.assertTrue(app._tunnel_lock.acquire(blocking=False))
        try:
            with mock.patch.object(app, "device") as dev:
                r = app.start_tunnel()
        finally:
            app._tunnel_lock.release()
        self.assertFalse(r["ok"])
        self.assertIn("正在連線中", r["error"])
        dev.assert_not_called()  # 沒有開第二個 tunnel 流程

    def test_lock_released_after_failure(self):
        with mock.patch.object(app, "device", return_value=None):
            self.assertEqual(app.start_tunnel()["step"], "detect")
        self.assertFalse(app._tunnel_lock.locked())


class LocalOnlyHttpTest(unittest.TestCase):
    """伺服器以系統管理員執行：外部網頁（CSRF／DNS rebinding）不能操作它。"""

    @classmethod
    def setUpClass(cls):
        import tempfile
        import threading
        from http.server import ThreadingHTTPServer
        cls.tmp = Path(tempfile.mkdtemp())
        cls.patch = mock.patch.object(app, "BOOKMARKS", cls.tmp / "b.json")
        cls.patch.start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.patch.stop()

    def req(self, method, path, headers=None, body=None):
        import http.client
        import json
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        try:
            data = json.dumps(body).encode() if body is not None else None
            h = {"Content-Type": "application/json", **(headers or {})}
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"null")
        finally:
            c.close()

    def same_origin(self):
        return {"Origin": f"http://127.0.0.1:{self.srv.server_port}"}

    def test_post_without_origin_rejected(self):
        st, _ = self.req("POST", "/api/bookmarks/add", None, {"name": "無來源", "lat": 1, "lon": 1})
        self.assertEqual(st, 403)
        self.assertNotIn("無來源", [b["name"] for b in app.jload(app.BOOKMARKS)])

    def test_post_without_origin_but_same_origin_fetch_allowed(self):
        st, r = self.req("POST", "/api/bookmarks/add", {"Sec-Fetch-Site": "same-origin"},
                         {"name": "同源", "lat": 1, "lon": 1})
        self.assertEqual((st, r), (200, {"ok": True}))

    def test_get_page_without_origin_allowed(self):
        st, _ = self.req("GET", "/api/bookmarks")
        self.assertEqual(st, 200)

    def test_host_and_origin_case_insensitive(self):
        port = self.srv.server_port
        st, _ = self.req("POST", "/api/bookmarks/add", {"Host": f"LocalHost:{port}", "Origin": f"HTTP://LOCALHOST:{port}"},
                         {"name": "大寫", "lat": 1, "lon": 1})
        self.assertEqual(st, 200)

    def test_non_http_origin_rejected(self):
        st, _ = self.req("POST", "/api/bookmarks/add", {"Origin": f"https://127.0.0.1:{self.srv.server_port}"},
                         {"name": "y", "lat": 1, "lon": 1})
        self.assertEqual(st, 403)

    def test_bad_content_length_rejected(self):
        import http.client
        for n in ("-1", str(app.MAX_BODY + 1), "abc"):
            c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
            try:
                c.putrequest("POST", "/api/bookmarks/add")
                c.putheader("Origin", f"http://127.0.0.1:{self.srv.server_port}")
                c.putheader("Content-Length", n)
                c.endheaders()
                self.assertEqual(c.getresponse().status, 400, n)
            finally:
                c.close()

    def test_same_origin_post_allowed(self):
        port = self.srv.server_port
        st, r = self.req("POST", "/api/bookmarks/add", {"Origin": f"http://127.0.0.1:{port}"},
                         {"name": "家", "lat": 25.0, "lon": 121.5})
        self.assertEqual((st, r), (200, {"ok": True}))

    def test_cross_site_post_rejected(self):
        st, _ = self.req("POST", "/api/bookmarks/add", {"Origin": "https://evil.example"},
                         {"name": "x", "lat": 1, "lon": 1})
        self.assertEqual(st, 403)
        self.assertNotIn("x", [b["name"] for b in app.jload(app.BOOKMARKS)])

    def test_rebound_host_rejected(self):
        st, _ = self.req("GET", "/api/status", {"Host": f"attacker.example:{self.srv.server_port}"})
        self.assertEqual(st, 403)

    def test_bad_coordinates_return_error_not_saved(self):
        st, r = self.req("POST", "/api/bookmarks/add", self.same_origin(), {"name": "壞", "lat": "abc", "lon": 1})
        self.assertEqual(st, 400)
        self.assertFalse(r["ok"])
        self.assertNotIn("壞", [b["name"] for b in app.jload(app.BOOKMARKS)])

    def test_bookmark_name_must_be_text_and_is_trimmed(self):
        st, r = self.req("POST", "/api/bookmarks/add", self.same_origin(), {"name": 123, "lat": 1, "lon": 1})
        self.assertFalse(r["ok"])
        st, r = self.req("POST", "/api/bookmarks/add", self.same_origin(), {"name": "   ", "lat": 1, "lon": 1})
        self.assertFalse(r["ok"])
        st, r = self.req("POST", "/api/bookmarks/add", self.same_origin(),
                         {"name": "  公司  " + "長" * 200, "lat": 1, "lon": 1})
        self.assertTrue(r["ok"])
        names = [b["name"] for b in app.jload(app.BOOKMARKS)]
        self.assertNotIn(123, names)
        saved = [n for n in names if n.startswith("公司")]
        self.assertEqual(len(saved), 1)
        self.assertEqual(len(saved[0]), app.NAME_MAX)

    def test_settings_endpoint(self):
        st, r = self.req("GET", "/api/settings")
        self.assertEqual((st, r), (200, {"restore_on_exit": True}))
        st, r = self.req("POST", "/api/settings", self.same_origin(), {"restore_on_exit": False})
        self.assertEqual((st, r), (200, {"ok": True, "settings": {"restore_on_exit": False}}))
        st, r = self.req("POST", "/api/settings", self.same_origin(), {"restore_on_exit": "off"})
        self.assertFalse(r["ok"])
        st, _ = self.req("POST", "/api/settings", {"Origin": "https://evil.example"}, {"restore_on_exit": True})
        self.assertEqual(st, 403)
        self.assertEqual(self.req("GET", "/api/settings")[1], {"restore_on_exit": False})
        app.SETTINGS.unlink()

    def test_non_object_body_is_a_clear_error(self):
        st, r = self.req("POST", "/api/bookmarks/add", self.same_origin(), [1, 2, 3])
        self.assertEqual(st, 400)
        self.assertFalse(r["ok"])
        self.assertIn("JSON 物件", r["error"])

    def test_concurrent_bookmark_adds_are_all_kept(self):
        import threading
        names = [f"並行{i}" for i in range(12)]
        ts = [threading.Thread(target=self.req, args=("POST", "/api/bookmarks/add", self.same_origin(),
                                                      {"name": n, "lat": 1, "lon": 1})) for n in names]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        saved = {b["name"] for b in app.jload(app.BOOKMARKS)}
        self.assertTrue(set(names) <= saved, set(names) - saved)


class JsaveTest(unittest.TestCase):
    def test_failed_write_keeps_old_file(self):
        import tempfile
        f = Path(tempfile.mkdtemp()) / "bm.json"
        app.jsave(f, [{"name": "家", "lat": 1, "lon": 2}])
        # 孤立 surrogate 在寫檔途中才編碼失敗：原本直接 write_text 會先清空原檔，書籤全沒了
        with self.assertRaises(UnicodeEncodeError):
            app.jsave(f, [{"name": "\ud800", "lat": 1, "lon": 2}])
        self.assertEqual(app.jload(f), [{"name": "家", "lat": 1, "lon": 2}])
        self.assertEqual(list(f.parent.glob("*.tmp")), [])

    def test_label(self):
        self.assertEqual(app.label("  家 "), "家")
        self.assertEqual(app.label(None), "")
        self.assertEqual(app.label(5), "")
        self.assertEqual(len(app.label("x" * 500)), app.NAME_MAX)
        with self.assertRaises(ValueError):
            app.label(" ", required=True)
        with self.assertRaises(ValueError):
            app.label(["a"], required=True)


@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE})
class SimLifecycleWithFakeTest(unittest.TestCase):
    """模擬程序／tunnel 的生命週期：連點不留孤兒程序、關程式會收乾淨。"""

    def tearDown(self):
        # 類別上的 patch.dict 不涵蓋 tearDown：這裡也要用假 pymobiledevice3，關閉時的清除才不會去叫真的
        with mock.patch.dict(os.environ, {"PYTHONPATH": FAKE}):
            app.shutdown()
        app._last.update(lat=None, lon=None)

    def test_rapid_sets_leave_exactly_one_sim_process(self):
        import threading
        self.assertTrue(app.start_tunnel()["ok"])
        spawned, real = [], app._spawn_sim

        def spy(cmd):
            p = real(cmd)
            spawned.append(p)
            return p

        with mock.patch.object(app, "_spawn_sim", spy):
            ts = [threading.Thread(target=app.set_location, args=(LAT0 + i * 0.001, LON0)) for i in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(len(spawned), 4)
        alive = [p for p in spawned if p.poll() is None]
        self.assertEqual(alive, [app._sim["proc"]])

    def test_shutdown_stops_tunnel_and_sim(self):
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])
        tunnel, sim = app._tunnel["proc"], app._sim["proc"]
        app.shutdown()
        self.assertIsNotNone(tunnel.poll())
        self.assertIsNotNone(sim.poll())
        self.assertIsNone(app._tunnel["proc"])
        self.assertIsNone(app._sim["proc"])
        self.assertFalse(app.tunnel_ready())


if __name__ == "__main__":
    unittest.main()


# ───────── tunnel 斷線狀態機（假 pymobiledevice3，不接 iPhone）─────────
@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE})
class TunnelDropStateMachineTest(unittest.TestCase):
    """已連線 → tunnel 子程序自己結束（拔線／鎖定）→ 中斷狀態 → 重新連線 → 已連線。"""

    def setUp(self):
        import tempfile
        self.patches = [mock.patch.object(app, "ROUTE_GPX", Path(tempfile.mkdtemp()) / "route.gpx")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        import contextlib
        import io
        with mock.patch.dict(os.environ, {"PYTHONPATH": FAKE}), contextlib.redirect_stdout(io.StringIO()):
            app.shutdown()  # 斷線後關閉會印「恢復真實位置失敗」，那是預期行為（另有測試檢查）
        for p in self.patches:
            p.stop()
        app._last.update(lat=None, lon=None)
        app._dev["udid"] = None
        app.SETTINGS.unlink(missing_ok=True)

    def status(self):
        with mock.patch.object(app, "detect_devices", return_value=[]):  # 不要每次都去跑 usbmux list
            return app.status()

    def drop_tunnel(self):
        p = app._tunnel["proc"]
        p.kill()
        p.wait()
        return p

    def test_connected_then_dropped_state(self):
        self.assertTrue(app.start_tunnel()["ok"])
        st = self.status()
        self.assertTrue(st["tunnel_up"])
        self.assertIsNone(st["tunnel_lost"])
        self.assertIsNone(st["step"])
        self.drop_tunnel()
        st = self.status()
        self.assertFalse(st["tunnel_up"])
        self.assertIsNotNone(st["tunnel_lost"])
        self.assertIsNotNone(st["tunnel_lost"]["code"])
        self.assertTrue(st["tunnel_lost"]["hint"])
        self.assertIsNone(st["step"])
        # 斷線後所有會動手機的操作都要擋下，不能拿舊的 RSD 去跑
        self.assertEqual(app.set_location(LAT0, LON0), {"ok": False, "error": "請先連線手機"})
        self.assertEqual(app.play_route([(LAT0, LON0), (LAT1, LON0)], 1.4), {"ok": False, "error": "請先連線手機"})
        self.assertFalse(app.tunnel_ready())

    def test_reconnect_after_drop_builds_new_tunnel_and_clears_lost(self):
        self.assertTrue(app.start_tunnel()["ok"])
        old = self.drop_tunnel()
        with mock.patch.object(app.subprocess, "Popen", wraps=app.subprocess.Popen) as po:
            self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(any("start-tunnel" in c.args[0] for c in po.call_args_list))  # 不是沿用死掉的 tunnel
        self.assertIsNot(app._tunnel["proc"], old)
        st = self.status()
        self.assertTrue(st["tunnel_up"])
        self.assertIsNone(st["tunnel_lost"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])

    def test_reconnect_stops_sim_bound_to_old_tunnel(self):
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])
        stale = app._sim["proc"]
        self.drop_tunnel()
        self.assertTrue(self.status()["simulating"])  # 舊的模擬程序還在跑，但已經送不到手機
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertIsNotNone(stale.poll())  # 重連時收掉
        self.assertIsNone(app._sim["proc"])
        self.assertFalse(self.status()["simulating"])

    def test_mount_failure_then_tunnel_drop_rebuilds_tunnel(self):
        with mock.patch.dict(os.environ, {"FAKE_MOUNT": "fail"}):
            self.assertEqual(app.start_tunnel()["step"], "mount")
        old = self.drop_tunnel()
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertIsNot(app._tunnel["proc"], old)
        self.assertTrue(app.tunnel_ready())

    def test_select_device_blocked_while_connected_allowed_after_drop(self):
        with mock.patch.dict(os.environ, {"FAKE_DEVICES": "2"}):
            self.assertTrue(app.start_tunnel()["ok"])
            self.assertFalse(app.select_device("0000FAKE-2")["ok"])
            self.drop_tunnel()
            self.assertEqual(app.select_device("0000FAKE-2"), {"ok": True})
            self.assertTrue(app.start_tunnel()["ok"])
        self.assertEqual(app._tunnel["dev"]["udid"], "0000FAKE-2")

    def test_failed_reconnect_after_drop_reports_tunnel_step(self):
        self.assertTrue(app.start_tunnel()["ok"])
        self.drop_tunnel()
        with mock.patch.dict(os.environ, {"FAKE_TUNNEL": "fail"}):
            r = app.start_tunnel()
        self.assertEqual(r["step"], "tunnel")
        self.assertIn("開發者模式", r["error"])
        self.assertFalse(self.status()["tunnel_up"])
        self.assertFalse(app._tunnel_lock.locked())

    def test_device_unplugged_on_reconnect_is_detect_failure(self):
        self.assertTrue(app.start_tunnel()["ok"])
        self.drop_tunnel()
        with mock.patch.object(app, "detect_devices", return_value=[]):
            r = app.start_tunnel()
        self.assertEqual(r["step"], "detect")
        self.assertIn("未偵測到", r["error"])

    def test_unplugged_reconnect_still_stops_stale_sim(self):
        # 線拔掉後按連線：偵測會失敗，但綁在舊 tunnel 的模擬程序也要收掉，畫面不能一直顯示「模擬中」
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])
        stale = app._sim["proc"]
        self.drop_tunnel()
        with mock.patch.object(app, "detect_devices", return_value=[]):
            self.assertEqual(app.start_tunnel()["step"], "detect")
        self.assertIsNotNone(stale.poll())
        self.assertFalse(self.status()["simulating"])

    def test_connect_again_while_tunnel_alive_keeps_simulation(self):
        # tunnel 還活著時再按連線（例如重新掛載）：模擬程序還有效，不能被收掉
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])
        sim = app._sim["proc"]
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertIs(app._sim["proc"], sim)
        self.assertIsNone(sim.poll())
        self.assertTrue(self.status()["simulating"])

    def test_shutdown_after_drop_does_not_wait_on_clear(self):
        self.assertTrue(app.start_tunnel()["ok"])
        self.assertTrue(app.set_location(LAT0, LON0)["ok"])
        sim = app._sim["proc"]
        self.drop_tunnel()
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(app, "run") as run, contextlib.redirect_stdout(out):
            r = app.shutdown()
        run.assert_not_called()  # 死掉的 tunnel 送不出清除，不能去等 90 秒逾時
        self.assertFalse(r["ok"])
        self.assertIn("tunnel 已中斷", r["error"])
        self.assertIn("關閉時恢復真實位置失敗", out.getvalue())
        self.assertIsNotNone(sim.poll())
        self.assertIsNone(app._tunnel["proc"])
        self.assertIsNone(self.status()["tunnel_lost"])  # 關掉後不再顯示中斷

    def test_shutdown_after_drop_with_restore_off_is_silent(self):
        app.save_settings({"restore_on_exit": False})
        self.assertTrue(app.start_tunnel()["ok"])
        self.drop_tunnel()
        with mock.patch.object(app, "run") as run:
            self.assertIsNone(app.shutdown())
        run.assert_not_called()


# ───────── 本機 API 的 Origin／Host 邊界（CSRF、DNS rebinding）─────────
class OriginBoundaryHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        import threading
        from http.server import ThreadingHTTPServer
        cls.tmp = Path(tempfile.mkdtemp())
        cls.patches = [mock.patch.object(app, "BOOKMARKS", cls.tmp / "b.json"),
                       mock.patch.object(app, "RECENTS", cls.tmp / "r.json")]
        for p in cls.patches:
            p.start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for p in cls.patches:
            p.stop()

    def raw(self, method, path, headers, body=None, skip_host=False):
        """直接控制每個標頭（包含 Host 本身）；回傳 (狀態碼, 標頭 dict, 內容)"""
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            if not skip_host and "Host" not in headers:
                c.putheader("Host", f"127.0.0.1:{self.port}")
            for k, v in headers.items():
                c.putheader(k, v)
            data = body.encode() if body is not None else b""
            if method == "POST":
                c.putheader("Content-Type", "application/json")
                c.putheader("Content-Length", str(len(data)))
            c.endheaders(data if method == "POST" else None)
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()

    def post_bookmark(self, headers, name):
        import json
        return self.raw("POST", "/api/bookmarks/add", headers, json.dumps({"name": name, "lat": 1, "lon": 2}))

    def names(self):
        return [b["name"] for b in app.jload(app.BOOKMARKS)]

    def test_lookalike_origins_rejected(self):
        p = self.port
        for origin in ("null", f"http://127.0.0.1:{p}.evil.example", f"http://127.0.0.1:{p + 1}", f"http://localhost:{p + 1}",
                       f"https://127.0.0.1:{p}", f"http://evil@127.0.0.1:{p}", f"http://127.0.0.1", f"http://[::1]:{p}",
                       f"ws://127.0.0.1:{p}", f"file://127.0.0.1:{p}", "", f"http://0.0.0.0:{p}", f"http://127.0.0.2:{p}"):
            with self.subTest(origin=origin):
                st, _, _ = self.post_bookmark({"Origin": origin}, "壞來源")
                self.assertEqual(st, 403)
        self.assertNotIn("壞來源", self.names())

    def test_bad_host_rejected_even_from_same_origin(self):
        p = self.port
        for host in (f"evil.example:{p}", "127.0.0.1", f"127.0.0.1:{p + 1}", f"[::1]:{p}", f"127.0.0.1:{p}.evil.example",
                     f"0.0.0.0:{p}", ""):
            with self.subTest(host=host):
                st, _, _ = self.post_bookmark({"Host": host, "Origin": f"http://127.0.0.1:{p}"}, "壞主機")
                self.assertEqual(st, 403)
                st, _, _ = self.raw("GET", "/api/status", {"Host": host})
                self.assertEqual(st, 403)
        st, _, _ = self.raw("GET", "/api/status", {}, skip_host=True)  # 完全沒帶 Host
        self.assertEqual(st, 403)
        self.assertNotIn("壞主機", self.names())

    def test_cross_site_get_cannot_read_private_data(self):
        app.jsave(app.BOOKMARKS, [{"name": "私人地點", "lat": 1, "lon": 2}])
        for path in ("/api/bookmarks", "/api/settings", "/"):
            with self.subTest(path=path):
                st, _, body = self.raw("GET", path, {"Origin": "https://evil.example"})
                self.assertEqual(st, 403)
                self.assertNotIn("私人地點".encode(), body)

    def test_post_without_origin_needs_same_origin_fetch_metadata(self):
        for site in ("cross-site", "same-site", "none", "SAME-ORIGIN", ""):
            with self.subTest(site=site):
                st, _, _ = self.post_bookmark({"Sec-Fetch-Site": site}, "沒來源")
                self.assertEqual(st, 403)
        self.assertNotIn("沒來源", self.names())

    def test_no_cors_headers_and_preflight_not_granted(self):
        # 不能回 Access-Control-Allow-*：允許了等於讓任何網站讀 /api/status
        st, h, _ = self.raw("GET", "/api/status", {"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 200)
        self.assertFalse([k for k in h if k.startswith("access-control-")])
        st, h, _ = self.raw("OPTIONS", "/api/bookmarks/add", {"Origin": "https://evil.example",
                                                             "Access-Control-Request-Method": "POST"})
        self.assertNotEqual(st, 200)
        self.assertFalse([k for k in h if k.startswith("access-control-")])
        st, h, _ = self.raw("GET", "/api/status", {"Origin": "https://evil.example"})
        self.assertFalse([k for k in h if k.startswith("access-control-")])

    def test_allowed_origins_both_hostnames(self):
        p = self.port
        for host in (f"127.0.0.1:{p}", f"localhost:{p}"):
            for origin in (f"http://127.0.0.1:{p}", f"http://localhost:{p}"):
                with self.subTest(host=host, origin=origin):
                    name = f"ok {host} {origin}"
                    st, _, _ = self.post_bookmark({"Host": host, "Origin": origin}, name)
                    self.assertEqual(st, 200)
                    self.assertIn(name, self.names())

    def test_set_with_corrupt_recents_still_reports_success(self):
        """最近使用檔裡有手改壞的項目：位置已經設好，不能因為去重時 TypeError 回報失敗"""
        import json
        app.RECENTS.write_text(json.dumps([{"name": "壞", "lat": "25", "lon": 121}, {"name": "好", "lat": 1, "lon": 2}]),
                               encoding="utf-8")
        with mock.patch.object(app, "set_location", return_value={"ok": True, "confirmed": False}):
            st, _, body = self.raw("POST", "/api/set", {"Origin": f"http://127.0.0.1:{self.port}"},
                                   json.dumps({"lat": 25.0, "lon": 121.5, "label": "新"}))
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"], body)
        self.assertEqual([r["name"] for r in app.jload(app.RECENTS)], ["新", "好"])


# ───────── 設定檔／書籤檔損毀容錯 ─────────
class CorruptStateFilesTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = Path(tempfile.mkdtemp())
        self.patches = [mock.patch.object(app, "SETTINGS", self.d / "settings.json"),
                        mock.patch.object(app, "BOOKMARKS", self.d / "bookmarks.json")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def backups(self, name):
        return sorted(self.d.glob(name + ".corrupt-*"))

    def test_settings_with_bom_is_honoured(self):
        # Windows 記事本／PowerShell 5.1 存的 UTF-8 會帶 BOM：原本整份被當壞檔，關掉的選項默默變回預設
        app.SETTINGS.write_bytes(b'\xef\xbb\xbf{"restore_on_exit": false}')
        self.assertEqual(app.load_settings(), {"restore_on_exit": False})

    def test_settings_garbage_variants_fall_back_to_defaults(self):
        for raw in (b"", b"\x00\x01\x02", b"\xff\xfe{\x00", b'{"restore_on_exit": false', b"null", b"123",
                    b'{"restore_on_exit": null}', b'{"restore_on_exit": [false]}', b"NaN"):
            with self.subTest(raw=raw):
                app.SETTINGS.write_bytes(raw)
                self.assertEqual(app.load_settings(), {"restore_on_exit": True})

    def test_settings_unknown_keys_ignored_and_dropped_on_save(self):
        app.SETTINGS.write_text('{"restore_on_exit": false, "evil": "x"}', encoding="utf-8")
        self.assertEqual(app.load_settings(), {"restore_on_exit": False})
        app.save_settings({"restore_on_exit": True})
        import json
        self.assertEqual(json.loads(app.SETTINGS.read_text(encoding="utf-8")), {"restore_on_exit": True})

    def test_save_over_corrupt_settings_writes_clean_file(self):
        app.SETTINGS.write_bytes(b"\xff\xfe garbage")
        self.assertEqual(app.save_settings({"restore_on_exit": False})["settings"], {"restore_on_exit": False})
        self.assertEqual(app.load_settings(), {"restore_on_exit": False})

    def test_settings_path_is_directory(self):
        app.SETTINGS.mkdir()
        self.assertEqual(app.load_settings(), {"restore_on_exit": True})
        with self.assertRaises(OSError):  # 存不進去要報錯（HTTP 端會變成 ok:false），不能假裝成功
            app.save_settings({"restore_on_exit": False})
        self.assertTrue(app.SETTINGS.is_dir())

    def test_bookmarks_with_bom_are_read(self):
        app.BOOKMARKS.write_bytes('﻿[{"name": "家", "lat": 25.0, "lon": 121.5}]'.encode("utf-8"))
        self.assertEqual(app.jload(app.BOOKMARKS), [{"name": "家", "lat": 25.0, "lon": 121.5}])
        self.assertEqual(self.backups("bookmarks.json"), [])

    def test_bad_items_filtered(self):
        import json
        items = [{"name": "好", "lat": 25, "lon": 121.5}, {"name": 5, "lat": 1, "lon": 1}, {"name": "字串", "lat": "25", "lon": 1},
                 {"name": "布林", "lat": True, "lon": 1}, {"name": "超出", "lat": 91, "lon": 1}, {"name": "經度", "lat": 1, "lon": -181},
                 {"name": "空", "lat": None, "lon": 1}, "x", None]
        app.BOOKMARKS.write_text(json.dumps(items), encoding="utf-8")
        self.assertEqual(app.jload(app.BOOKMARKS), [{"name": "好", "lat": 25, "lon": 121.5}])
        app.BOOKMARKS.write_text('[{"name": "非數", "lat": NaN, "lon": 1}, {"name": "無限", "lat": 1, "lon": Infinity}]',
                                 encoding="utf-8")
        self.assertEqual(app.jload(app.BOOKMARKS), [])

    def test_corrupt_bookmarks_backed_up_once_before_overwrite(self):
        raw = b'[{"name": "\xe5\xae\xb6", "lat": 25, "lon": 121'  # 寫到一半斷掉
        app.BOOKMARKS.write_bytes(raw)
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertEqual(app.jload(app.BOOKMARKS), [])  # 網頁每次載入都會讀：同樣內容只備份一份
        baks = self.backups("bookmarks.json")
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_bytes(), raw)
        app.jsave(app.BOOKMARKS, [{"name": "新", "lat": 1, "lon": 2}])  # 之後存檔蓋掉原檔，備份還在
        self.assertEqual(baks[0].read_bytes(), raw)
        app.BOOKMARKS.write_bytes(b'{"not": "a list"}')  # 另一種壞法：另外備份
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertEqual(len(self.backups("bookmarks.json")), 2)

    def test_empty_or_missing_bookmarks_not_backed_up(self):
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        app.BOOKMARKS.write_bytes(b"   \n")
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertEqual(self.backups("bookmarks.json"), [])

    def test_invalid_utf8_bookmarks_backed_up(self):
        app.BOOKMARKS.write_bytes(b"\xff\xfe[\x00]\x00")  # UTF-16 存檔
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertEqual(len(self.backups("bookmarks.json")), 1)

    def test_backup_failure_does_not_break_load(self):
        app.BOOKMARKS.write_bytes(b"{broken")
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(app.os, "open", side_effect=OSError("disk full")), contextlib.redirect_stdout(out):
            self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertIn("備份讀不懂的 bookmarks.json 失敗", out.getvalue())
        self.assertEqual(self.backups("bookmarks.json"), [])

    # ── 12/10 第二輪複查：.corrupt-* 備份本身的競態、權限、半份檔、數量上限 ──
    def quiet(self):
        import contextlib
        import io
        self.out = io.StringIO()
        return contextlib.redirect_stdout(self.out)

    def test_partial_backup_write_is_removed_and_retried(self):
        raw = b"{broken partial"
        app.BOOKMARKS.write_bytes(raw)

        class Boom:
            def __init__(self, fd, mode):
                os.close(fd)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def write(self, b):
                raise OSError("disk full")

        with mock.patch.object(app.os, "fdopen", Boom), self.quiet():
            self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertIn("備份讀不懂的 bookmarks.json 失敗", self.out.getvalue())
        self.assertEqual(self.backups("bookmarks.json"), [])  # 不留半份，不然之後會以為已經備份過
        self.assertEqual(app.jload(app.BOOKMARKS), [])  # 空間恢復後再讀：這次備份成功
        self.assertEqual([b.read_bytes() for b in self.backups("bookmarks.json")], [raw])

    def test_existing_backup_name_is_never_overwritten(self):
        import hashlib
        raw = b"[{not json"
        bak = self.d / f"bookmarks.json.corrupt-{hashlib.sha1(raw).hexdigest()[:8]}"
        bak.write_bytes(b"user's own file")
        app.BOOKMARKS.write_bytes(raw)
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertEqual(bak.read_bytes(), b"user's own file")

    def test_backup_is_private_on_posix(self):
        app.BOOKMARKS.write_bytes(b"{secret places")
        app.jload(app.BOOKMARKS)
        (bak,) = self.backups("bookmarks.json")
        if os.name == "posix":  # Windows 沒有 0600 這種權限位元，靠使用者資料夾的 ACL
            self.assertEqual(bak.stat().st_mode & 0o777, 0o600)
        self.assertEqual(bak.read_bytes(), b"{secret places")

    def test_concurrent_readers_make_exactly_one_backup(self):
        import threading
        raw = b'[{"name": "x", "lat": 1, "lon":'
        app.BOOKMARKS.write_bytes(raw)
        errors, start = [], threading.Barrier(8)

        def read():
            try:
                start.wait()
                self.assertEqual(app.jload(app.BOOKMARKS), [])
            except Exception as e:  # 收集起來在主執行緒報錯，不吞掉
                errors.append(e)

        with self.quiet():
            ts = [threading.Thread(target=read) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(errors, [])
        self.assertEqual([b.read_bytes() for b in self.backups("bookmarks.json")], [raw])
        self.assertNotIn("失敗", self.out.getvalue())

    def test_backup_count_is_capped_per_file(self):
        for i in range(app.MAX_CORRUPT_BACKUPS):
            (self.d / f"bookmarks.json.corrupt-old{i}").write_bytes(b"x")
        (self.d / "other.json.corrupt-aaaa").write_bytes(b"x")  # 別的檔案的備份不算
        app.BOOKMARKS.write_bytes(b"{yet another broken")
        with self.quiet():
            self.assertEqual(app.jload(app.BOOKMARKS), [])
        self.assertEqual(len(self.backups("bookmarks.json")), app.MAX_CORRUPT_BACKUPS)
        self.assertIn("損毀備份已經有", self.out.getvalue())
        (self.d / "bookmarks.json.corrupt-old0").unlink()
        self.assertEqual(app.jload(app.BOOKMARKS), [])  # 使用者清掉一份後又能備份
        self.assertEqual(len(self.backups("bookmarks.json")), app.MAX_CORRUPT_BACKUPS)

    def test_partly_invalid_list_backed_up_before_save_drops_items(self):
        import json
        raw = json.dumps([{"name": "好", "lat": 1, "lon": 2}, {"name": "手改", "lat": "25.03", "lon": 121.5}],
                         ensure_ascii=False).encode("utf-8")
        app.BOOKMARKS.write_bytes(raw)
        self.assertEqual(app.jload(app.BOOKMARKS), [{"name": "好", "lat": 1, "lon": 2}])
        app.jsave(app.BOOKMARKS, app.jload(app.BOOKMARKS) + [{"name": "新", "lat": 3, "lon": 4}])
        self.assertEqual([b.read_bytes() for b in self.backups("bookmarks.json")], [raw])  # 被丟掉的那筆還找得回來
        app.jload(app.BOOKMARKS)  # 存回去的乾淨檔案不再備份
        self.assertEqual(len(self.backups("bookmarks.json")), 1)


class CoordBoundaryTest(unittest.TestCase):
    """2026-12-10 r2：經緯度邊界、NaN／Inf、極值、型別"""

    def test_exact_limits_and_negative_zero_accepted(self):
        for lat, lon in ((90, 180), (-90, -180), (0, 0), (-0.0, -0.0), (89.9999999, 179.9999999), (1e-300, -1e-300)):
            with self.subTest(lat=lat, lon=lon):
                got = app.coord({"lat": lat, "lon": lon}, "lat", "lon")
                self.assertEqual(got, (float(lat), float(lon)))
                self.assertTrue(all(isinstance(v, float) for v in got))

    def test_inf_nan_and_just_outside_rejected(self):
        inf = float("inf")
        for lat, lon in ((inf, 0), (-inf, 0), (0, inf), (0, float("nan")), (90.0000001, 0), (0, -180.0000001),
                         (10 ** 400, 0), ([25], 121), ({"v": 1}, 121), (25, None)):
            with self.subTest(lat=lat, lon=lon), self.assertRaises(ValueError):
                app.coord({"lat": lat, "lon": lon}, "lat", "lon")

    def test_missing_keys_rejected(self):
        with self.assertRaises(ValueError):
            app.coord({}, "lat", "lon")
        with self.assertRaises(ValueError):
            app.coord({"lat": 1}, "lat", "lon")

    def test_valid_item_matches_coord_limits(self):
        self.assertTrue(app._valid_item({"name": "極", "lat": -90, "lon": 180}))
        for bad in ({"name": "x", "lat": float("inf"), "lon": 0}, {"name": "x", "lat": 0, "lon": 180.1},
                    {"name": 1, "lat": 0, "lon": 0}, {"name": "x", "lat": True, "lon": 0}):
            self.assertFalse(app._valid_item(bad), bad)


class RouteMathBoundaryTest(unittest.TestCase):
    """路線模擬：跨換日線、極區、速度與點數上限"""

    def test_crossing_antimeridian_takes_short_way(self):
        route = [(0.0, 179.999), (0.0, -179.999)]  # 約 222 m
        pts, total, truncated = app.gpx_points(route, 1.4)
        self.assertAlmostEqual(total, 222.4, delta=1)
        self.assertFalse(truncated)
        self.assertEqual(pts[0], route[0])
        self.assertEqual(pts[-1], route[-1])
        for p in pts:
            self.assertTrue(-180 <= p[1] <= 180, p)
            self.assertTrue(abs(p[1]) > 179.99, p)  # 從不繞到 0 度附近
        self.assertLessEqual(len(pts), int(total / 1.4) + 2)

    def test_crossing_antimeridian_westward(self):
        route = [(10.0, -179.9995), (10.0, 179.9995)]
        pts, _, _ = app.gpx_points(route, 0.5)
        self.assertTrue(all(abs(p[1]) > 179.999 for p in pts), pts)

    def test_normal_route_unchanged_by_wrap_logic(self):
        route = [(LAT0, LON0), (LAT1, LON0 + 0.001)]
        pts, _, _ = app.gpx_points(route, 1.4)
        self.assertTrue(all(LON0 <= p[1] <= LON0 + 0.001 for p in pts))
        self.assertEqual(pts[-1], route[-1])

    def test_pole_route_finite(self):
        pts, total, _ = app.gpx_points([(89.999, 0.0), (89.999, 180.0)], 13.9)
        self.assertTrue(total > 0 and all(p[0] == p[0] and p[1] == p[1] for p in pts))

    def test_speed_floor_and_truncation(self):
        route = [(0.0, 0.0), (0.0, 0.001)]  # 約 111 m
        pts, total, _ = app.gpx_points(route, 0)  # 速度 0：步長至少 0.5 m，不會除以 0 或無限點
        self.assertLessEqual(len(pts), int(total / 0.5) + 2)
        far = [(0.0, 0.0), (0.0, 1.0)]  # 約 111 km，步行每秒一點 > 5000
        pts, _, truncated = app.gpx_points(far, 1.4)
        self.assertTrue(truncated)
        self.assertEqual(len(pts), app.MAX_GPX_POINTS + 1)

    def test_antipodal_route_no_math_domain_error(self):
        # 12/10 r3：對蹠點附近 haversine 的 h 會算成 1.0000000000000002；目前 sqrt 剛好捨回 1，再大一點 asin 就 domain error，所以夾住
        a, b = (79.0468493001319, -42.76647443224351), (-79.0468493001319, 137.2335255677565)
        pts, total, truncated = app.gpx_points([a, b], 13.9)
        self.assertAlmostEqual(total, 3.141592653589793 * 6371000, delta=1)  # 半圈地球
        self.assertTrue(truncated and all(-90 <= p[0] <= 90 and -180 <= p[1] <= 180 for p in pts))

    def test_bisect_interp_matches_linear_scan(self):
        # 12/10 r3：插值改用二分搜尋，結果要跟原本逐段找完全一樣（含相鄰同點、跨換日線）
        route = [(0.0, 179.9995), (0.0, 179.9995), (0.0, -179.9995), (0.0001, -179.999), (0.0001, -179.999), (0.0002, -179.998)]
        pts, total, _ = app.gpx_points(route, 1.4)
        self.assertEqual(pts[0], route[0])
        self.assertEqual(pts[-1], route[-1])
        self.assertTrue(all(abs(p[1]) >= 179.99 for p in pts))  # 走短邊，不繞地球
        for (la1, lo1), (la2, lo2) in zip(pts, pts[1:]):
            dlon = abs(lo2 - lo1)
            self.assertLess(min(dlon, 360 - dlon), 0.0001)  # 每秒一步，不會跳點

    def test_long_route_interp_is_fast(self):
        route = [(LAT0 + k * 1e-6, LON0) for k in range(60000)]  # 約 6.7 km、六萬個點（每 0.1 m 一點）：舊的逐段找要好幾秒
        t0 = time.time()
        pts, _, truncated = app.gpx_points(route, 1.4)
        self.assertFalse(truncated)
        self.assertEqual(pts[-1], route[-1])
        self.assertLess(time.time() - t0, 2.0)

    def test_duplicate_points_no_zero_division(self):
        pts, total, _ = app.gpx_points([(LAT0, LON0), (LAT0, LON0), (LAT1, LON0)], 1.4)
        self.assertGreater(total, 100)
        self.assertEqual(pts[-1], (LAT1, LON0))

    def test_gpx_uses_fixed_decimals_not_exponent(self):
        gpx = app.make_gpx([(0.00001, -0.00001)], mps=1.4)
        self.assertNotIn("e-", gpx)
        self.assertIn('lat="0.0000100" lon="-0.0000100"', gpx)
        self.assertEqual(trkpts(gpx)[0], (0.00001, -0.00001))


class RouteServiceValidationTest(unittest.TestCase):
    """路線服務回的點要驗證：壞點整條不用，換下一個服務／直線"""
    S, E = (LAT0, LON0), (LAT1, LON0)

    def run_with(self, answers):
        answers = list(answers)
        with mock.patch.object(app, "_curl_json", side_effect=lambda url, timeout=15: answers.pop(0)):
            return app.route_coords(self.S, self.E, "walk")

    def wrap(self, coords):
        return {"routes": [{"geometry": {"coordinates": coords}}]}

    def test_bad_points_fall_through(self):
        good = self.wrap([[LON0, LAT0], [LON0, LAT1]])
        for bad in ([[LON0, LAT0], ["121.5", LAT1]], [[LON0, LAT0], [None, None]], [[LON0, LAT0], [LON0, float("nan")]],
                    [[LON0, LAT0], [200, LAT1]], [[LON0, LAT0], [LON0]], [[LON0, LAT0], "x"]):
            with self.subTest(bad=bad):
                self.assertEqual(self.run_with([self.wrap(bad), good]), [(LAT0, LON0), (LAT1, LON0)])
                self.assertEqual(self.run_with([self.wrap(bad), self.wrap(bad)]), [self.S, self.E])

    def test_int_coords_become_floats(self):
        r = self.run_with([self.wrap([[121, 25], [122, 26]])])
        self.assertEqual(r, [(25.0, 121.0), (26.0, 122.0)])
        self.assertTrue(all(isinstance(v, float) for p in r for v in p))


@mock.patch.dict(os.environ, {"PYTHONPATH": FAKE})
class ApiParamBoundaryHttpTest(MovementWithFakeTest):
    """本機 HTTP API：參數型別錯誤回 ok:false、不改位置也不寫最近使用；body 邊界回 400"""
    # 只借用 MovementWithFakeTest 的伺服器／tearDown，不重跑它的測試
    test_nudge_set_skips_recents = test_route_without_start_or_last_position_errors = None
    test_set_then_route_from_last_position_then_stop = None

    def raw(self, path, data, headers=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        h = {"Host": f"127.0.0.1:{self.srv.server_port}", "Origin": f"http://127.0.0.1:{self.srv.server_port}",
             "Content-Type": "application/json"}
        h.update(headers or {})
        c.request("POST", path, body=data, headers=h)
        r = c.getresponse()
        import json
        out = r.status, json.loads(r.read() or b"{}")
        c.close()
        return out

    def test_set_rejects_bad_coords_without_side_effects(self):
        self.assertTrue(self.post("/api/start")["ok"])
        before = app.RECENTS.read_text(encoding="utf-8") if app.RECENTS.exists() else None
        for body in ({"lat": "25", "lon": 121}, {"lat": 91, "lon": 0}, {"lat": 0}, {"lat": True, "lon": 1}):
            with self.subTest(body=body):
                r = self.post("/api/set", body, expect=400)
                self.assertFalse(r["ok"])
                self.assertIn("座標", r["error"])
        # JSON 的 NaN／Infinity（json.loads 預設接受）也要擋
        for raw in (b'{"lat": NaN, "lon": 0}', b'{"lat": Infinity, "lon": 0}', b'{"lat": 0, "lon": -Infinity}'):
            st, r = self.raw("/api/set", raw)
            self.assertEqual(st, 400)
            self.assertFalse(r["ok"], raw)
        self.assertIsNone(app._last["lat"])
        after = app.RECENTS.read_text(encoding="utf-8") if app.RECENTS.exists() else None
        self.assertEqual(before, after)

    def test_route_bad_mode_falls_back_to_walk(self):
        self.assertTrue(self.post("/api/start")["ok"])
        self.post("/api/set", {"lat": LAT0, "lon": LON0})
        for mode in (["walk"], {"m": 1}, 5, "teleport", None):
            with self.subTest(mode=mode):
                r = self.post("/api/route", {"elat": LAT1, "elon": LON0, "mode": mode})
                self.assertTrue(r["ok"], r)
                self.assertGreaterEqual(r["duration_s"], 75)  # 111 m ÷ 1.4 m/s：步行速度
                app.stop_sim()
                app._last.update(lat=LAT0, lon=LON0)

    def test_route_partial_start_rejected(self):
        self.assertTrue(self.post("/api/start")["ok"])
        r = self.post("/api/route", {"slat": LAT0, "elat": LAT1, "elon": LON0}, expect=400)
        self.assertFalse(r["ok"])
        self.assertIn("座標", r["error"])

    def test_bookmark_add_boundaries(self):
        r = self.post("/api/bookmarks/add", {"name": "   ", "lat": 1, "lon": 1}, expect=400)
        self.assertFalse(r["ok"])
        r = self.post("/api/bookmarks/add", {"name": "x" * 500, "lat": -90, "lon": 180})
        self.assertTrue(r["ok"])
        import json
        bm = json.loads(app.BOOKMARKS.read_text(encoding="utf-8"))
        self.assertEqual(len(bm[-1]["name"]), app.NAME_MAX)
        self.post("/api/bookmarks/del", {"name": bm[-1]["name"]})

    def test_body_errors(self):
        st, r = self.raw("/api/set", b"[1, 2]")
        self.assertEqual(st, 400)
        self.assertFalse(r["ok"])
        st, r = self.raw("/api/set", b"\xff\xfe")  # 不是 UTF-8
        self.assertEqual(st, 400)
        self.assertFalse(r["ok"])
        st, r = self.raw("/api/set", b"{}", {"Content-Length": "-1"})
        self.assertEqual(st, 400)
        st, r = self.raw("/api/nope", b"{}")
        self.assertEqual(st, 404)

    def test_content_length_only_ascii_digits(self):
        # 12/10 r3：int() 會吃 "+2"、"1_0"，跟瀏覽器／代理的解讀不同；一律當成不合法的 body
        for cl, body in (("+2", b"{}"), ("1_0", b"{}        "), ("2 2", b"{}")):
            st, r = self.raw("/api/nope", body, {"Content-Length": cl})
            self.assertEqual(st, 400, cl)
        st, r = self.raw("/api/nope", b"{}", {"Content-Length": "2"})
        self.assertEqual(st, 404)
        st, r = self.raw("/api/nope", b"x" * 10, {"Content-Length": str(app.MAX_BODY + 1)})
        self.assertEqual(st, 400)


class R4EdgeTest(unittest.TestCase):
    """12/10 第四輪：GPX 合法 XML／ISO8601、路徑遍歷與非法方法、書籤名稱與刪除邊界（不接實機）"""

    @classmethod
    def setUpClass(cls):
        import tempfile
        import threading
        from http.server import ThreadingHTTPServer
        cls.tmp = Path(tempfile.mkdtemp())
        cls.patches = [mock.patch.object(app, "BOOKMARKS", cls.tmp / "b.json"),
                       mock.patch.object(app, "RECENTS", cls.tmp / "r.json")]
        for p in cls.patches:
            p.start()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        cls.port = cls.srv.server_port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for p in cls.patches:
            p.stop()

    def setUp(self):
        app.BOOKMARKS.unlink(missing_ok=True)

    def http(self, method, path, body=None, headers=None):
        import http.client
        import json
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            h = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json", **(headers or {})}
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
            r = c.getresponse()
            data = r.read()
            try:
                return r.status, json.loads(data or b"null")
            except ValueError:
                return r.status, data
        finally:
            c.close()

    # ── GPX ──
    def test_gpx_is_valid_xml_with_iso8601_utc_times(self):
        import xml.etree.ElementTree as ET
        from datetime import datetime, timezone
        gpx = app.make_gpx([(LAT0, LON0), (LAT1, LON0), (-33.8688, 151.2093)][:2], 1.4)
        root = ET.fromstring(gpx.encode("utf-8"))
        self.assertTrue(root.tag.endswith("gpx"))
        times = [e.text for e in root.iter() if e.tag.endswith("time")]
        self.assertGreater(len(times), 10)
        prev = None
        for t in times:
            self.assertRegex(t, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            d = datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            self.assertLess(abs(d.timestamp() - time.time()), 3600)
            self.assertTrue(prev is None or d >= prev)
            prev = d

    def test_gpx_extreme_coords_still_valid_xml(self):
        import xml.etree.ElementTree as ET
        gpx = app.make_gpx(None, 1.4, pts=[(-90.0, -180.0), (90.0, 180.0), (0.0000001, -0.0000001)])
        pts = [(float(e.get("lat")), float(e.get("lon"))) for e in ET.fromstring(gpx).iter() if e.tag.endswith("trkpt")]
        self.assertEqual(pts[0], (-90.0, -180.0))
        self.assertNotIn("e-", gpx)

    def test_bookmark_names_with_xml_specials_roundtrip_and_serialize(self):
        import json
        import xml.etree.ElementTree as ET
        names = ['<b>&"\'', "日本語・한국어・Ελληνικά 😀", "a\x00b\x1bc\nd\x7f\x85e", "​零寬"]
        for n in names:
            st, r = self.http("POST", "/api/bookmarks/add", {"name": n, "lat": 1, "lon": 2})
            self.assertEqual((st, r["ok"]), (200, True), n)
        st, r = self.http("GET", "/api/bookmarks")
        got = [b["name"] for b in r["bookmarks"]]
        self.assertEqual(got[:2], names[:2])
        self.assertEqual(got[2], "a b c d  e")  # 控制字元換成空白
        for g in got:
            self.assertFalse(any(ord(c) < 32 or 127 <= ord(c) < 160 for c in g), repr(g))
            el = ET.Element("name")
            el.text = g
            self.assertEqual(ET.fromstring(ET.tostring(el, encoding="unicode")).text, g)
        json.loads(app.BOOKMARKS.read_text(encoding="utf-8"))

    # ── 路徑遍歷／方法 ──
    def test_path_traversal_variants_are_404(self):
        for p in ("/../app.py", "/%2e%2e%2fapp.py", "/..%5capp.py", "/..\\app.py", "/static/../../app.py",
                  "//etc/passwd", "/index.html/../app.py", "/%2e%2e/%2e%2e/windows/win.ini", "/api/../app.py"):
            st, body = self.http("GET", p)
            self.assertEqual(st, 404, p)
            self.assertNotIn(b"import", body if isinstance(body, bytes) else b"", p)

    def test_empty_and_query_only_paths(self):
        st, _ = self.http("GET", "/?x=../../app.py")
        self.assertEqual(st, 200)  # 首頁；查詢字串不影響讀哪個檔
        st, _ = self.http("GET", "/index.html%00.py")
        self.assertEqual(st, 404)

    def test_huge_url_rejected(self):
        st, _ = self.http("GET", "/api/status?" + "a" * 70000)
        self.assertEqual(st, 414)

    def test_illegal_methods_not_implemented(self):
        for m in ("PUT", "DELETE", "PATCH", "TRACE", "OPTIONS", "FOO"):
            st, _ = self.http(m, "/api/bookmarks", {"name": "x"})
            self.assertEqual(st, 501, m)
        self.assertEqual(app.jload(app.BOOKMARKS), [])

    # ── 書籤持久化／錯誤碼 ──
    def test_bookmark_duplicate_blank_long_and_bad_types(self):
        ok = lambda b: self.http("POST", "/api/bookmarks/add", b)
        self.assertTrue(ok({"name": "家", "lat": 1, "lon": 1})[1]["ok"])
        self.assertTrue(ok({"name": " 家 ", "lat": 2, "lon": 2})[1]["ok"])  # 去空白後重名：覆蓋
        bm = app.jload(app.BOOKMARKS)
        self.assertEqual([(b["name"], b["lat"]) for b in bm], [("家", 2)])
        for bad in ({"name": "", "lat": 1, "lon": 1}, {"name": "\n\t\x00", "lat": 1, "lon": 1},
                    {"name": None, "lat": 1, "lon": 1}, {"name": 5, "lat": 1, "lon": 1},
                    {"name": "x", "lat": "1", "lon": 1}, {"name": "x", "lat": 91, "lon": 1}):
            st, r = ok(bad)
            self.assertEqual((st, r["ok"]), (400, False), bad)
            self.assertIsInstance(r["error"], str)
        long = "長" * (app.NAME_MAX - 1) + " " + "尾" * 10
        self.assertTrue(ok({"name": long, "lat": 1, "lon": 1})[1]["ok"])
        names = [b["name"] for b in app.jload(app.BOOKMARKS)]
        self.assertTrue(all(len(n) <= app.NAME_MAX and n == n.strip() for n in names), names)

    def test_delete_missing_reports_zero_and_keeps_file(self):
        self.http("POST", "/api/bookmarks/add", {"name": "留著", "lat": 1, "lon": 1})
        before = app.BOOKMARKS.stat().st_mtime_ns
        for name in ("沒有這個", None, 5, ["留著"]):
            st, r = self.http("POST", "/api/bookmarks/del", {"name": name})
            self.assertEqual((st, r), (200, {"ok": True, "removed": 0}), name)
        self.assertEqual(app.BOOKMARKS.stat().st_mtime_ns, before)
        st, r = self.http("POST", "/api/bookmarks/del", {"name": "留著"})
        self.assertEqual(r, {"ok": True, "removed": 1})
        self.assertEqual(app.jload(app.BOOKMARKS), [])

    def test_concurrent_add_and_delete_keep_file_valid(self):
        import json
        import threading
        errs = []

        def work(i):
            try:
                self.http("POST", "/api/bookmarks/add", {"name": f"n{i}", "lat": 1, "lon": 1})
                if i % 2:
                    self.http("POST", "/api/bookmarks/del", {"name": f"n{i}"})
                self.http("GET", "/api/bookmarks")
            except Exception as e:  # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=work, args=(i,)) for i in range(20)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [])
        names = sorted(b["name"] for b in json.loads(app.BOOKMARKS.read_text(encoding="utf-8")))
        self.assertEqual(names, sorted(f"n{i}" for i in range(0, 20, 2)))
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])

    def test_corrupt_file_recovers_on_next_add(self):
        app.BOOKMARKS.write_text('[{"name": "好", "lat": 1, "lon": 1}, 7, {"name": 1}', encoding="utf-8")
        st, r = self.http("GET", "/api/bookmarks")
        self.assertEqual(r["bookmarks"], [])
        self.assertTrue(self.http("POST", "/api/bookmarks/add", {"name": "新", "lat": 1, "lon": 1})[1]["ok"])
        self.assertEqual([b["name"] for b in app.jload(app.BOOKMARKS)], ["新"])
