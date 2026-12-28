"""2026-12-10 第五輪：長時間路線精度、並發 HTTP 狀態一致性、設定／書籤 schema 演進相容性。
只用標準庫、不接手機、不開 pymobiledevice3（模擬子程序換成假的）、不連網（路線服務換成直線）。
執行：cd crossplatform && py -m unittest test_r5_stress -v"""
import http.client
import json
import math
import os
import re
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import app

_PATCHES = []


def setUpModule():
    # 所有狀態檔指到暫存資料夾：不讀也不寫使用者真正的 ~/.fakegps
    tmp = Path(tempfile.mkdtemp())
    for name, f in (("SETTINGS", "settings.json"), ("BOOKMARKS", "bookmarks.json"),
                    ("RECENTS", "recents.json"), ("ROUTE_GPX", "route.gpx")):
        p = mock.patch.object(app, name, tmp / f)
        p.start()
        _PATCHES.append(p)


def tearDownModule():
    for p in _PATCHES:
        p.stop()


def hav(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(h)))


def reset_files():
    for p in (app.SETTINGS, app.BOOKMARKS, app.RECENTS, app.ROUTE_GPX):
        for q in p.parent.glob(p.name + "*"):
            q.unlink()


# ───────── 長時間路線：精度漂移、累積誤差 ─────────
class LongRouteDriftTest(unittest.TestCase):
    # 赤道上經度線性內插就是大圓：可以拿 haversine 精確對答案
    DEG_PER_M = 1 / (2 * math.pi * 6371000 / 360)

    def equator(self, n, meters_each):
        d = meters_each * self.DEG_PER_M
        return [(0.0, k * d) for k in range(n)]

    def test_multi_hour_dense_route_truncates_without_drift(self):
        route = self.equator(50001, 0.5)  # 5 萬點、25 km：走路約 5 小時，超過 5000 點上限
        t0 = time.perf_counter()
        pts, total, truncated = app.gpx_points(route, 1.4)
        self.assertLess(time.perf_counter() - t0, 5.0)
        self.assertTrue(truncated)
        self.assertEqual(len(pts), app.MAX_GPX_POINTS + 1)
        self.assertAlmostEqual(total, 25000.0, delta=1e-6)
        # 第 k 點離起點剛好 k × 1.4 m：用乘法定位，不是一步一步累加，5000 步後也沒有漂移
        for k in (1, 10, 1000, 4999, 5000):
            self.assertAlmostEqual(hav(pts[0], pts[k]), k * 1.4, delta=1e-4, msg=k)
        gaps = [hav(a, b) for a, b in zip(pts, pts[1:])]
        self.assertLess(max(abs(g - 1.4) for g in gaps), 1e-4)
        self.assertNotEqual(pts[-1], route[-1])  # 截斷：沒走到終點，前端靠 truncated 提示

    def test_untruncated_long_route_ends_exactly_and_sums_to_total(self):
        route = [(25.0 + k * 0.000003, 121.5) for k in range(20000)]  # 往北 2 萬點、約 6.7 km，騎車
        pts, total, truncated = app.gpx_points(route, 5.5)
        self.assertFalse(truncated)
        self.assertEqual(pts[-1], route[-1])  # 終點一定送出
        self.assertEqual(pts[0], route[0])
        gaps = [hav(a, b) for a, b in zip(pts, pts[1:])]
        self.assertLessEqual(max(gaps), 5.5 + 1e-6)
        self.assertLess(abs(sum(gaps) - total) / total, 1e-9)
        self.assertTrue(all(b[0] >= a[0] for a, b in zip(pts, pts[1:])))  # 單調往前，不會倒退

    def test_cumulative_float_error_tiny_segments(self):
        route = [(0.0, k * 1e-7) for k in range(40001)]  # 4 萬段、每段約 1.1 cm
        _, total, _ = app.gpx_points(route, 1.4)
        self.assertLess(abs(total - hav(route[0], route[-1])) / total, 1e-9)

    def test_antimeridian_crossing_long_route(self):
        d = 2 * self.DEG_PER_M
        route = []
        for k in range(30000):  # 從 179.97 度往東跨過換日線，經度要繞回 -180..180
            lon = 179.97 + k * d
            route.append((0.0, lon - 360 if lon > 180 else lon))
        pts, total, truncated = app.gpx_points(route, 13.9)
        self.assertFalse(truncated)
        self.assertTrue(all(-180 <= p[1] <= 180 for p in pts))
        self.assertTrue(any(p[1] < 0 for p in pts) and any(p[1] > 0 for p in pts))
        gaps = [hav(a, b) for a, b in zip(pts, pts[1:])]
        self.assertLessEqual(max(gaps), 13.9 + 1e-4)  # 跨線那一步沒有繞地球一圈
        self.assertAlmostEqual(total, 29999 * 2, delta=1e-3)

    def test_many_duplicate_points_and_zero_length_segments(self):
        route = [(25.0, 121.5)] * 10000 + [(25.001, 121.5)] * 10000
        pts, total, truncated = app.gpx_points(route, 1.4)
        self.assertFalse(truncated)
        self.assertAlmostEqual(total, hav(route[0], route[-1]), delta=1e-6)
        self.assertEqual(pts[-1], (25.001, 121.5))
        self.assertTrue(all(not math.isnan(c) for p in pts for c in p))
        pts, total, truncated = app.gpx_points([(1.0, 2.0)] * 50000, 1.4)  # 5 萬個同一點：原地不動
        self.assertEqual((total, truncated), (0.0, False))
        self.assertTrue(1 <= len(pts) <= 2 and set(pts) == {(1.0, 2.0)})  # 不會因為 5 萬點而產生 5 萬步

    def test_high_latitude_spacing(self):
        route = [(89.9, -180 + k * 0.01) for k in range(36001)]  # 北極附近繞一圈，經度一步 0.01 度 ≈ 1.9 cm
        pts, total, _ = app.gpx_points(route, 1.4)
        gaps = [hav(a, b) for a, b in zip(pts, pts[1:])]
        self.assertLessEqual(max(gaps), 1.4 + 1e-3)
        self.assertTrue(all(-180 <= p[1] <= 180 and p[0] == 89.9 for p in pts))

    def test_max_length_gpx_timestamps_and_format(self):
        route = self.equator(20001, 1.0)
        pts, _, truncated = app.gpx_points(route, 1.4)
        self.assertTrue(truncated)
        gpx = app.make_gpx(route, 1.4, pts=pts)
        stamps = re.findall(r"<time>([^<]+)</time>", gpx)
        self.assertEqual(len(stamps), len(pts))
        secs = [time.mktime(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ")) for s in stamps]
        self.assertTrue(all(b - a == 1 for a, b in zip(secs, secs[1:])))  # 5001 點、每點 1 秒，不重複不跳
        self.assertNotRegex(gpx, r'(lat|lon)="[^"]*[eE]')
        self.assertTrue(all(re.fullmatch(r"-?\d+\.\d{7}", v) for v in re.findall(r'(?:lat|lon)="([^"]+)"', gpx)))


# ───────── 中途停止：系統時鐘跳動 ─────────
class FakeProc:
    registry = []

    def __init__(self, *a, **k):
        self.returncode = None
        FakeProc.registry.append(self)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


class RouteClockTest(unittest.TestCase):
    def tearDown(self):
        app._sim.update(proc=None, err=None, started=None, duration=None, path=None)
        app._last.update(lat=None, lon=None)

    def start_fake_route(self, n, elapsed):
        path = [(25.0 + k * 1e-5, 121.5) for k in range(n)]
        app._sim.update(proc=FakeProc(), err=None, started=time.monotonic() - elapsed, duration=n - 1, path=path)
        return path

    def test_route_index_clamped(self):
        now = time.monotonic()
        self.assertEqual(app.route_index(now + 100, 10), 0)  # 開始時間在「未來」：不能是負數
        self.assertEqual(app.route_index(now - 3.5, 10), 3)
        self.assertEqual(app.route_index(now - 10 ** 6, 10), 9)
        self.assertEqual(app.route_index(now, 1), 0)

    def test_stop_mid_route_ignores_wall_clock_jump_back(self):
        path = self.start_fake_route(100, elapsed=3.2)
        # 牆上時鐘往回跳一小時（校時）：原本 time.time() - started 是負數，path[-3600 → 夾到 99] 跳到終點附近
        with mock.patch.object(app.time, "time", return_value=time.time() - 3600):
            app.stop_sim()
        self.assertEqual((app._last["lat"], app._last["lon"]), path[3])
        self.assertIsNone(app._sim["proc"])

    def test_status_elapsed_never_negative(self):
        self.start_fake_route(100, elapsed=-5)
        with mock.patch.object(app, "tunnel_ready", return_value=False), mock.patch.object(app, "device", return_value=None), \
                mock.patch.object(app, "tunnel_lost", return_value=False):
            st = app.status()
        self.assertEqual(st["route_elapsed"], 0)
        self.assertEqual(st["route_duration"], 99)


# ───────── 並發 HTTP：讀寫交錯、切換路線／停止／書籤 ─────────
class ConcurrentHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fake_time = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
        fake_time.sleep = lambda s: None  # 只讓 app 不睡：_set_location 的 1 秒等待、jsave 重試

        def spawn(cmd):
            app._sim["proc"], app._sim["err"] = FakeProc(), None
            return app._sim["proc"]
        cls.patches = [mock.patch.object(app, "time", fake_time),
                       mock.patch.object(app, "_spawn_sim", spawn),
                       mock.patch.object(app, "route_coords",
                                         lambda s, e, m: [tuple(s), ((s[0] + e[0]) / 2, (s[1] + e[1]) / 2), tuple(e)])]
        for p in cls.patches:
            p.start()
        cls.srv = app.Server(("127.0.0.1", 0), app.H)  # 用程式真正的伺服器類別：連線排隊長度也一起測到
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for p in cls.patches:
            p.stop()

    def setUp(self):
        reset_files()
        FakeProc.registry.clear()
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port=1234, step="done", mounted=True)

    def tearDown(self):
        app.stop_sim()
        app._tunnel.update(proc=None, host=None, port=None, step=None, mounted=False)
        app._last.update(lat=None, lon=None)
        reset_files()

    def req(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(self.base + path, data=data, headers={"Origin": self.base, "Content-Type": "application/json"})
        with urllib.request.urlopen(r, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
            return json.load(resp)

    @staticmethod
    def ok_or_superseded(r):
        return r["ok"] is True or (r["ok"] is False and r.get("superseded") is True)

    def storm(self, jobs, threads=16):
        """jobs：可呼叫物件清單。全部跑完（或逾時當成死鎖）回傳錯誤清單"""
        errors, lock, it = [], threading.Lock(), iter(jobs)

        def worker():
            while True:
                with lock:
                    job = next(it, None)
                if job is None:
                    return
                try:
                    job()
                except Exception as e:  # 收集起來，最後一起斷言：不能讓單一執行緒的例外被吞掉
                    with lock:
                        errors.append(repr(e))
        ts = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        self.assertFalse(any(t.is_alive() for t in ts), "60 秒內沒跑完：疑似死鎖")
        return errors

    def assert_store_files_clean(self):
        for p in (app.BOOKMARKS, app.RECENTS, app.SETTINGS):
            if p.exists():
                json.loads(p.read_text(encoding="utf-8"))  # 一定是完整 JSON
        self.assertEqual(list(app.BOOKMARKS.parent.glob("*.tmp")), [])
        self.assertEqual(list(app.BOOKMARKS.parent.glob("*.corrupt-*")), [])  # 沒有任何一次讀到半份檔

    def test_concurrent_bookmark_adds_lose_nothing(self):
        jobs = [lambda i=i: self.assertEqual(self.req("/api/bookmarks/add", {"name": f"點{i}", "lat": 25 + i * 1e-4, "lon": 121.5}),
                                             {"ok": True}) for i in range(200)]
        self.assertEqual(self.storm(jobs), [])
        names = {b["name"] for b in self.req("/api/bookmarks")["bookmarks"]}
        self.assertEqual(names, {f"點{i}" for i in range(200)})
        self.assert_store_files_clean()

    def test_mixed_read_write_route_stop_storm(self):
        for i in range(20):
            self.req("/api/bookmarks/add", {"name": f"舊{i}", "lat": 24.0, "lon": 121.0 + i * 1e-3})
        jobs = []
        for i in range(60):
            lat = 25.0 + (i % 7) * 1e-3
            jobs += [
                lambda: self.req("/api/bookmarks"),
                lambda i=i: self.req("/api/bookmarks/add", {"name": f"新{i}", "lat": 25.0, "lon": 121.5}),
                lambda i=i: self.req("/api/bookmarks/del", {"name": f"舊{i % 20}"}),
                # 設定位置同樣可能在排隊時被別的操作取代（12/26 r10）；原本這裡只收 ok，機器忙的時候偶發失敗
                lambda lat=lat: self.assertTrue(self.ok_or_superseded(self.req("/api/set", {"lat": lat, "lon": 121.5, "label": "x"}))),
                # 查路線期間別的執行緒按了停止／設定／另一條路線：這條路線照設計不送出，但必須明講是被取代，
                # 不能是其他錯誤（12/10 r7：原本只寫 ok，停止剛好落在查路線中間時就偶發失敗）
                lambda lat=lat: self.assertTrue(self.ok_or_superseded(
                    self.req("/api/route", {"slat": lat, "slon": 121.5, "elat": lat + 0.002, "elon": 121.5, "mode": "walk"}))),
                lambda: self.assertEqual(self.req("/api/stop", {}), {"ok": True}),
                lambda: self.req("/api/status"),
                lambda i=i: self.assertTrue(self.req("/api/settings", {"restore_on_exit": i % 2 == 0})["ok"]),
                lambda: self.req("/api/settings"),
            ]
        self.assertEqual(self.storm(jobs, threads=24), [])
        # 模擬子程序：任何時刻最多一支活著，其他都被停掉（沒有孤兒一直搶著設位置）
        sims = [p for p in FakeProc.registry if p is not app._tunnel["proc"]]
        alive = [p for p in sims if p.poll() is None]
        self.assertLessEqual(len(alive), 1)
        if alive:
            self.assertIs(alive[0], app._sim["proc"])
        bm = self.req("/api/bookmarks")
        self.assertEqual({b["name"] for b in bm["bookmarks"]}, {f"新{i}" for i in range(60)})  # 舊的全刪、新的全在
        self.assertLessEqual(len(bm["recents"]), 12)
        self.assertIsInstance(app.load_settings()["restore_on_exit"], bool)
        self.assertIsNotNone(app._last["lat"])
        self.assert_store_files_clean()

    def test_route_switch_storm_keeps_sim_state_consistent(self):
        jobs = [lambda i=i: self.req("/api/route", {"slat": 25.0, "slon": 121.5, "elat": 25.0 + (i + 1) * 1e-4,
                                                     "elon": 121.5, "mode": ("walk", "bike", "drive")[i % 3]}) for i in range(90)]
        jobs += [lambda: self.req("/api/stop", {}) for _ in range(30)]
        self.assertEqual(self.storm(jobs), [])
        if app.proc_alive(app._sim["proc"]):  # 最後一個動作是路線：狀態整組一致
            self.assertEqual(app._sim["duration"], len(app._sim["path"]) - 1)
            self.assertIsNotNone(app._sim["started"])
        else:
            self.assertIsNone(app._sim["path"])
        gpx = app.ROUTE_GPX.read_text(encoding="utf-8")
        self.assertTrue(gpx.rstrip().endswith("</gpx>"))  # 不會被兩個請求寫成半份


class StoreFailureTest(unittest.TestCase):
    """檔案暫時讀不到／換不掉時：不可以把整份書籤蓋掉"""

    def setUp(self):
        reset_files()
        self.bm = [{"name": f"家{i}", "lat": 25.0, "lon": 121.0 + i} for i in range(3)]
        app.jsave(app.BOOKMARKS, self.bm)

    def tearDown(self):
        reset_files()

    def test_replace_permission_error_is_retried(self):
        real, calls = os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) <= 3:
                raise PermissionError(13, "被別的程序開著")
            return real(a, b)
        with mock.patch.object(app.os, "replace", flaky), mock.patch.object(app.time, "sleep"):
            app.jsave(app.BOOKMARKS, self.bm[:1])
        self.assertEqual(len(calls), 4)
        self.assertEqual(app.jload(app.BOOKMARKS), self.bm[:1])

    def test_replace_always_denied_keeps_old_file(self):
        with mock.patch.object(app.os, "replace", side_effect=PermissionError(13, "x")), mock.patch.object(app.time, "sleep"):
            with self.assertRaises(PermissionError):
                app.jsave(app.BOOKMARKS, [])
        self.assertEqual(app.jload(app.BOOKMARKS), self.bm)
        self.assertEqual(list(app.BOOKMARKS.parent.glob("*.tmp")), [])

    def test_transient_read_error_does_not_wipe_bookmarks(self):
        real = Path.read_bytes

        def denied(p):
            if p == app.BOOKMARKS:
                raise PermissionError(13, "防毒正在掃描")
            return real(p)
        import contextlib
        import io
        with mock.patch.object(Path, "read_bytes", denied), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(app.jload(app.BOOKMARKS), [])  # 顯示用：當成空的沒關係
            with self.assertRaises(PermissionError):
                app.jload(app.BOOKMARKS, strict=True)  # 要改寫的：一定要報錯
            r = self.call("/api/bookmarks/add", {"name": "新", "lat": 1, "lon": 2}, expect=500)
            self.assertFalse(r["ok"])
            r = self.call("/api/bookmarks/del", {"name": "家0"}, expect=500)
            self.assertFalse(r["ok"])
        self.assertEqual(app.jload(app.BOOKMARKS), self.bm)  # 原本 3 筆都還在
        self.assertEqual(app.jload(Path(tempfile.mkdtemp()) / "none.json", strict=True), [])  # 不存在仍是空清單

    def test_set_location_ok_even_if_recents_unreadable(self):
        app.jsave(app.RECENTS, [{"name": "舊", "lat": 1, "lon": 1}])
        real = Path.read_bytes

        def denied(p):
            if p == app.RECENTS:
                raise PermissionError(13, "x")
            return real(p)
        with mock.patch.object(app, "set_location", return_value={"ok": True, "confirmed": False}), \
                mock.patch.object(Path, "read_bytes", denied):
            r = self.call("/api/set", {"lat": 2, "lon": 2})
        self.assertTrue(r["ok"])
        self.assertIs(r["recents_saved"], False)
        self.assertEqual(app.jload(app.RECENTS), [{"name": "舊", "lat": 1, "lon": 1}])

    def test_settings_save_refuses_when_file_unreadable(self):
        app.SETTINGS.write_text('{"restore_on_exit": false}', encoding="utf-8")
        real = Path.read_bytes

        def denied(p):
            if p == Path(app.SETTINGS):
                raise PermissionError(13, "x")
            return real(p)
        with mock.patch.object(Path, "read_bytes", denied):
            self.assertEqual(app.load_settings(), {"restore_on_exit": True})  # 讀不到：顯示預設
            with self.assertRaises(PermissionError):
                app.save_settings({"restore_on_exit": True})
        self.assertEqual(app.SETTINGS.read_text(encoding="utf-8"), '{"restore_on_exit": false}')

    def call(self, path, body, expect=200):
        """不開伺服器，直接走 handler 的 do_POST（同一套 try/except 與鎖）"""
        h = app.H.__new__(app.H)
        raw = json.dumps(body).encode()
        h.command, h.path = "POST", path
        h.headers = http.client.HTTPMessage()  # 跟真的 handler 同型別（有 get_all）
        h.headers["Content-Length"] = str(len(raw))
        h.rfile = types.SimpleNamespace(read=lambda n: raw[:n])
        out = {}
        h._local_only = lambda: True
        h._send = lambda code, b, ctype="application/json": out.update(code=code, body=b)
        h.do_POST()
        self.assertEqual(out["code"], expect)
        return out["body"]


# ───────── schema 演進：舊版缺欄位、多餘欄位、型別錯、降級恢復 ─────────
class SchemaEvolutionTest(unittest.TestCase):
    def setUp(self):
        reset_files()

    def tearDown(self):
        reset_files()

    def backups(self, p):
        return sorted(p.parent.glob(p.name + ".corrupt-*"))

    def test_old_items_missing_fields_dropped_with_backup(self):
        raw = json.dumps([{"name": "家", "lat": 25, "lon": 121},  # 整數座標：合法
                          {"lat": 1, "lon": 2},  # 舊版沒有 name
                          {"name": "公司", "lat": 25.1},  # 缺 lon
                          {"name": "x", "lng": 121.0, "lat": 25.0}],  # 舊欄位名 lng
                         ensure_ascii=False).encode()
        app.BOOKMARKS.write_bytes(raw)
        self.assertEqual(app.jload(app.BOOKMARKS), [{"name": "家", "lat": 25, "lon": 121}])
        (bak,) = self.backups(app.BOOKMARKS)
        self.assertEqual(bak.read_bytes(), raw)  # 原檔一字不差留著，可以手動救回
        app.jload(app.BOOKMARKS)
        self.assertEqual(len(self.backups(app.BOOKMARKS)), 1)  # 同樣內容不重複備份

    def test_unknown_extra_fields_survive_round_trip(self):
        app.jsave(app.BOOKMARKS, [{"name": "家", "lat": 25.0, "lon": 121.5, "color": "red", "v": 2}])
        StoreFailureTest.call(self, "/api/bookmarks/add", {"name": "店", "lat": 24.0, "lon": 120.0})
        bm = app.jload(app.BOOKMARKS)
        self.assertEqual(bm[0], {"name": "家", "lat": 25.0, "lon": 121.5, "color": "red", "v": 2})  # 新版欄位不被舊版吃掉
        self.assertEqual(bm[1]["name"], "店")
        self.assertEqual(self.backups(app.BOOKMARKS), [])

    def test_wrong_types_dropped_and_recovered_on_next_save(self):
        raw = ('[{"name": "a", "lat": "25.0", "lon": 121}, {"name": "b", "lat": NaN, "lon": 1},'
               ' {"name": "c", "lat": Infinity, "lon": 1}, {"name": "d", "lat": true, "lon": 1},'
               ' {"name": 5, "lat": 1, "lon": 1}, {"name": "e", "lat": null, "lon": 1}, null, "x",'
               ' {"name": "ok", "lat": -90, "lon": 180}]').encode()
        app.BOOKMARKS.write_bytes(raw)
        self.assertEqual(app.jload(app.BOOKMARKS), [{"name": "ok", "lat": -90, "lon": 180}])
        StoreFailureTest.call(self, "/api/bookmarks/add", {"name": "新", "lat": 1.5, "lon": 2.5})
        text = app.BOOKMARKS.read_text(encoding="utf-8")
        self.assertNotIn("NaN", text)
        self.assertNotIn("Infinity", text)
        self.assertEqual([b["name"] for b in json.loads(text)], ["ok", "新"])
        (bak,) = self.backups(app.BOOKMARKS)
        self.assertEqual(bak.read_bytes(), raw)

    def test_future_wrapped_schema_is_backed_up_before_downgrade_overwrites(self):
        raw = json.dumps({"version": 3, "items": [{"name": "家", "lat": 25, "lon": 121}]}).encode()
        app.BOOKMARKS.write_bytes(raw)
        self.assertEqual(app.jload(app.BOOKMARKS), [])
        StoreFailureTest.call(self, "/api/bookmarks/add", {"name": "新", "lat": 1, "lon": 2})
        self.assertEqual([b["name"] for b in app.jload(app.BOOKMARKS)], ["新"])
        (bak,) = self.backups(app.BOOKMARKS)
        self.assertEqual(json.loads(bak.read_bytes())["items"][0]["name"], "家")  # 升回新版可以從備份救回

    def test_bom_crlf_and_empty_files(self):
        app.BOOKMARKS.write_bytes('﻿[\r\n {"name": "家", "lat": 1, "lon": 2}\r\n]\r\n'.encode("utf-8"))
        self.assertEqual(app.jload(app.BOOKMARKS), [{"name": "家", "lat": 1, "lon": 2}])
        for raw in (b"", b"   \r\n"):
            app.RECENTS.write_bytes(raw)
            self.assertEqual(app.jload(app.RECENTS), [])
        self.assertEqual(self.backups(app.RECENTS), [])  # 空檔不值得備份

    def test_recents_from_old_version_with_extra_and_missing_label(self):
        app.RECENTS.write_text(json.dumps([{"name": "", "lat": 1, "lon": 1, "ts": 123},
                                           {"lat": 2, "lon": 2}]), encoding="utf-8")
        with mock.patch.object(app, "set_location", return_value={"ok": True, "confirmed": False}):
            r = StoreFailureTest.call(self, "/api/set", {"lat": 3, "lon": 3})
        self.assertTrue(r["ok"])
        rec = app.jload(app.RECENTS)
        self.assertEqual([(x["lat"], x["lon"]) for x in rec], [(3, 3), (1, 1)])
        self.assertEqual(rec[1].get("ts"), 123)
        self.assertEqual(len(self.backups(app.RECENTS)), 1)  # 沒有 name 的舊項目丟掉前先備份

    def test_settings_schema_evolution(self):
        cases = [(b'{}', True),  # 舊版沒有這個欄位：預設
                 (b'{"restore_on_exit": false, "theme": "dark", "v": 2}', False),  # 多餘欄位：讀得懂已知的
                 (b'{"restore_on_exit": "false"}', True),  # 型別錯：預設
                 (b'{"restore_on_exit": null}', True),
                 (b'\xef\xbb\xbf{"restore_on_exit": false}', False)]
        for raw, want in cases:
            with self.subTest(raw=raw):
                app.SETTINGS.write_bytes(raw)
                self.assertEqual(app.load_settings(), {"restore_on_exit": want})
                self.assertEqual(self.backups(app.SETTINGS), [])

    def test_corrupt_settings_backed_up_then_clean_file_written(self):
        for raw in (b'{"restore_on_exit": fal', b'[true]', b'\xff\xfe'):
            with self.subTest(raw=raw):
                reset_files()
                app.SETTINGS.write_bytes(raw)
                self.assertEqual(app.load_settings(), {"restore_on_exit": True})
                app.load_settings()
                (bak,) = self.backups(app.SETTINGS)  # 讀很多次也只備份一份
                self.assertEqual(bak.read_bytes(), raw)
                app.save_settings({"restore_on_exit": False})
                self.assertEqual(json.loads(app.SETTINGS.read_text(encoding="utf-8")), {"restore_on_exit": False})
                self.assertEqual(self.backups(app.SETTINGS), [bak])


if __name__ == "__main__":
    unittest.main()
