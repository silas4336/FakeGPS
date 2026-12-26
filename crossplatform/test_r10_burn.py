"""2026-12-26 第十輪：程式開兩次、按 X 關視窗、恢復真實位置說實話、過時的設定、換日線與極區路線、鍵盤操作。
只用標準庫、不接手機、不連網；子程序都是假的。執行：cd crossplatform && py -m unittest test_r10_burn -v"""
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import app
from test_r6_edges import FakeProc, StateTest
from test_r9_burn import PageCase

HERE = Path(__file__).resolve().parent


class SecondInstanceTest(unittest.TestCase):
    def test_second_copy_refuses_to_share_the_port(self):
        """Windows 上兩個 FakeGPS 會同時聽 8765，請求隨機落到其中一個"""
        first = app.Server(("127.0.0.1", 0), app.H)
        self.addCleanup(first.server_close)
        out = io.StringIO()
        with mock.patch.object(app, "PORT", first.server_address[1]), mock.patch.object(app.webbrowser, "open") as opened, \
                mock.patch.object(app.ThreadingHTTPServer, "serve_forever"), mock.patch.object(app, "shutdown"), \
                contextlib.redirect_stdout(out):
            self.assertEqual(app.main(), 1)
        self.assertIn("已經被佔用", out.getvalue())
        opened.assert_not_called()


# 在自己的（隱藏）主控台裡跑 main()，連線、設位置後關掉主控台視窗（跟使用者按右上角的 X 一樣）
CLOSE_CHILD = """
import ctypes, sys, threading
sys.path.insert(0, sys.argv[1])
import app
app.PORT, app.webbrowser.open = 0, lambda u: None
def go():
    app.start_tunnel(); app.set_location(25.0, 121.5)
    k, u = ctypes.windll.kernel32, ctypes.windll.user32
    k.GetConsoleWindow.restype = ctypes.c_void_p
    u.PostMessageW(ctypes.c_void_p(k.GetConsoleWindow()), 0x10, 0, 0)
threading.Thread(target=go, daemon=True).start()
app.main()
"""


@unittest.skipUnless(sys.platform == "win32", "Windows 主控台的關閉行為")
class CloseWindowTest(StateTest):
    def test_closing_the_window_restores_real_location(self):
        home = str(self.tmp)
        si = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
        p = subprocess.Popen([sys.executable, "-c", CLOSE_CHILD, str(HERE)], startupinfo=si,
                             env={**os.environ, "USERPROFILE": home, "HOME": home}, creationflags=subprocess.CREATE_NEW_CONSOLE)
        self.addCleanup(p.kill)
        p.wait(40)
        self.assertEqual(self.calls()[-1][:4], ["developer", "dvt", "simulate-location", "clear"])


class StaleSetTest(StateTest):
    def setUp(self):
        super().setUp()
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        self.addCleanup(app.stop_sim)

    def queued_set_then(self, action):
        """設定位置還在排隊（前一個操作佔著鎖）時又做了 action；回傳那次設定的結果"""
        out = []
        t = threading.Thread(target=lambda: out.append(self.post("/api/set", {"lat": 25.0, "lon": 121.5})))
        with app._sim_lock:
            before = app._route["gen"]
            t.start()
            while app._route["gen"] == before:
                time.sleep(0.01)
            action()
        t.join(10)
        return out[0]

    def test_set_still_waiting_when_clear_is_pressed_is_not_sent(self):
        for path in ("/api/clear", "/api/stop"):
            with self.subTest(path):
                r = self.queued_set_then(lambda: self.assertTrue(self.post(path, {})["ok"]))
                self.assertFalse(app.status()["simulating"], "清除之後，排隊中的設定又把手機拉回假位置")
                self.assertTrue(r.get("superseded"), r)
        self.assertFalse(app.RECENTS.exists())

    def test_last_of_several_clicks_wins(self):
        r = self.queued_set_then(lambda: self.assertTrue(self.post("/api/set", {"lat": 24.0, "lon": 120.0})["ok"]))
        self.assertEqual((app._last["lat"], r.get("superseded")), (24.0, True))


class StaleSetPageTest(PageCase):
    def test_skipped_set_is_not_shown_as_a_failure(self):
        r = self.page("""
  pg.pick(25,121.5,'家');reply=p=>p==='/api/set'?{ok:false,superseded:true,error:'x'}:undefined;await pg.refresh();
  document.querySelector('#toast').textContent='已清除';await els['#b-set'].onclick();await tick();pg.nudge(1,0);await tick();out.toast=els['#toast'].textContent;""")
        self.assertEqual(r["toast"], "已清除")


class HonestStateTest(StateTest):
    """送過模擬位置、還沒成功清除時，不能說「未模擬」"""

    def setUp(self):
        super().setUp()
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True, tail=[], dev={"name": "x", "udid": "A"})
        app._sim["unrestored"] = False  # 別的測試檔可能送過位置
        self.addCleanup(app.stop_sim)

    def test_only_a_successful_clear_counts_as_restored(self):
        self.assertFalse(app.status()["maybe_simulated"])
        self.assertTrue(app.set_location(25.0, 121.5)["ok"])
        self.assertFalse(app.status()["maybe_simulated"])  # 還在模擬：由 simulating 表示
        with mock.patch.object(app, "run", return_value=(1, "", "x")):
            self.assertFalse(app.clear_location()["ok"])
        st = app.status()
        self.assertEqual((st["simulating"], st["maybe_simulated"]), (False, True))
        with mock.patch.object(app, "run", return_value=(0, "", "")):
            self.assertTrue(app.clear_location()["ok"])
        self.assertFalse(app.status()["maybe_simulated"])

    def test_unplugged_then_cleared(self):
        app.set_location(25.0, 121.5)
        app._tunnel["proc"].returncode = 1  # 拔線
        self.assertFalse(app.clear_location()["ok"])
        self.assertTrue(app.status()["maybe_simulated"])


class HonestStatePageTest(PageCase):
    def test_failed_clear_is_not_shown_as_not_simulating(self):
        r = self.page("""
  reply=p=>p==='/api/status'?{...ST,simulating:false,maybe_simulated:true}:undefined;await pg.refresh();out.a=els['#t-sim'].textContent;
  reply=p=>p==='/api/status'?{...ST,simulating:false,maybe_simulated:false}:undefined;await pg.refresh();out.b=els['#t-sim'].textContent;""")
        self.assertIn("可能還停在模擬位置", r["a"])
        self.assertEqual(r["b"], "未模擬")


class TruncatedRouteTest(StateTest):
    def test_status_says_the_route_was_cut_short(self):
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        self.addCleanup(app.stop_sim)
        self.assertTrue(app.play_route([(25.0, 121.5), (26.0, 121.5)], 1.4)["truncated"])
        self.assertTrue(app.status()["route_truncated"])
        app.play_route([(25.0, 121.5), (25.001, 121.5)], 1.4)
        self.assertFalse(app.status()["route_truncated"])


class TruncatedRoutePageTest(PageCase):
    def test_cut_route_does_not_claim_arrival(self):
        """路線太長只模擬前 83 分鐘：手機停在半路，畫面卻說「已抵達終點」"""
        for cut in (True, False):
            for reload in (True, False):
                with self.subTest(cut=cut, reload=reload):
                    r = self.page("""
  const cut=%s,reload=%s;let now=1e12;Date.now=()=>now;pg.pick(25.1,121.6,'終點');
  reply=p=>p==='/api/route'?{...route,path:Array.from({length:1001},(_,i)=>[25+i/1e4,121.5]),truncated:cut}:p==='/api/status'?{...ST,route_duration:1000,route_elapsed:0,route_truncated:cut}:undefined;
  if(reload)await pg.refresh();else await els['#b-go'].onclick();await tick();now+=1001e3;ticks.at(-1)();
  out.meta=els['#route-meta'].textContent;out.running=pg.running();out.bar=els['#route-bar'].style.width;""" % (json.dumps(cut), json.dumps(reload)))
                    self.assertEqual("已抵達終點" in r["meta"], not cut, r["meta"])
                    self.assertEqual((r["running"], r["bar"]), (False, "100%"))


class PolarSpeedTest(unittest.TestCase):
    def test_straight_line_keeps_the_chosen_speed(self):
        """直線備援直接內插經緯度：極區每秒走的距離是選的速度的 1.6–2.3 倍，北緯 60 度快 9%"""
        for route in ([(89.9, 0), (89.9, 179)], [(90, 0), (89.9, 120)], [(-89.99, 10), (-89.98, -170)],
                      [(60, 0), (60, 90)], [(60, 170), (61, -170)], [(25, 121), (26, 122)],
                      [(0, 0), (0, 180)], [(89.9, 10), (-89.9, -170)], [(-30, 10), (30, -170)]):
            with self.subTest(route):
                pts, total, cut = app.gpx_points(route, 13.9)
                steps = [app._dist(a, b) for a, b in zip(pts, pts[1:])]
                self.assertLess(max(steps), 13.9 * 1.01)
                self.assertGreater(min(steps[:-1]), 13.9 * 0.99)
                self.assertTrue(all(abs(p[0]) <= 90 and abs(p[1]) <= 180 for p in pts))
                if not cut:
                    self.assertAlmostEqual(sum(steps), total, delta=1)


class DateLineDrawTest(PageCase):
    def test_route_across_the_date_line_is_drawn_the_short_way(self):
        """179.9 → -179.9 只差 0.2 度，畫面上的路線卻橫越整張地圖，地圖也縮到最小"""
        r = self.page("""
  const L2=any();let line;const moves=[];L2.polyline=p=>{line=p;return any();};
  L2.circleMarker=()=>{const o=any();o.addTo=()=>({setLatLng:p=>moves.push(p),remove(){}});return o;};
  const p2=run(document,L2,fetch,f=>ticks.push(f),()=>0,()=>0,()=>'家',any());await tick();
  let now=1e12;Date.now=()=>now;p2.pick(0,-179.9,'終點');
  for(const path of [[[0,179.9],[0,-180],[0,-179.9]],[[0,-179.9],[0,180],[0,179.9]]]){
    reply=p=>p==='/api/route'?{...route,path,duration_s:2}:p==='/api/status'?{...ST,route_duration:2,route_elapsed:0}:undefined;
    await els['#b-go'].onclick();await tick();now+=2e3;ticks.at(-1)();
    (out.lines??=[]).push(line.map(p=>+p[1].toFixed(6)));(out.ends??=[]).push(+moves.at(-1)[1].toFixed(6));}""")
        self.assertEqual(r, {"lines": [[179.9, 180, 180.1], [-179.9, -180, -180.1]], "ends": [180.1, -180.1]})


class SnappedRouteTest(StateTest):
    def test_route_starts_and_ends_at_the_real_points(self):
        """路線服務把起終點移到最近的馬路：手機一開始就瞬移 550 公尺，走完停在離終點 550 公尺處卻說抵達"""
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        self.addCleanup(app.stop_sim)
        road = {"routes": [{"geometry": {"coordinates": [[121.5, 25.005], [121.51, 25.005]]}}]}
        for chosen in (True, False):
            with self.subTest(chosen=chosen), mock.patch.object(app, "_curl_json", return_value=road):
                app.stop_sim()
                app._last.update(lat=25.0, lon=121.5)
                r = self.post("/api/route", {"elat": 25.01, "elon": 121.51, "mode": "drive", **({"slat": 25.0, "slon": 121.5} if chosen else {})})
                self.assertTrue(r["ok"], r)
                self.assertEqual((r["path"][0], r["path"][-1]), ((25.0, 121.5), (25.01, 121.51)))
                self.assertLess(max(app._dist(a, b) for a, b in zip(r["path"], r["path"][1:])), 14)
                self.assertNotIn("fallback", r)


class RejectedRouteTest(StateTest):
    def test_rejected_request_does_not_cancel_a_route_being_looked_up(self):
        """別的分頁按了「開始移動」卻沒有起點（或座標不合法）：什麼都沒送，卻讓這條查到一半的路線作廢"""
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        self.addCleanup(app.stop_sim)
        app._last.update(lat=None, lon=None)
        for bad in ({"elat": 25.0, "elon": 121.5}, {"slat": 25.0, "slon": 121.5, "elat": 99, "elon": 0}):
            def lookup(s, e, m):
                self.assertFalse(self.post("/api/route", bad)["ok"])
                return [s, e]
            with self.subTest(bad), mock.patch.object(app, "route_coords", lookup):
                app.stop_sim()
                app._last.update(lat=None, lon=None)
                r = self.post("/api/route", {"slat": 25.0, "slon": 121.5, "elat": 25.001, "elon": 121.5})
                self.assertTrue(r["ok"], r)


class BookmarkOverwriteTest(PageCase):
    def test_asks_before_replacing_a_bookmark_at_another_place(self):
        """地圖點的位置預設名稱都是「地圖選點」：連存兩個，第一個默默不見"""
        r = self.page("""
  let asks=0,yes=false;globalThis.confirm=()=>{asks++;return yes;};out.r=[];
  reply=p=>p==='/api/bookmarks'?{bookmarks:[{name:'家',lat:25,lon:121.5}],recents:[]}:undefined;
  for(const [lat,ok] of [[26,false],[26,true],[25,false]]){asks=0;yes=ok;sent.length=0;pg.pick(lat,121.5,'家');await els['#b-star'].onclick();out.r.push([asks,sent.length]);}""")
        self.assertEqual(r["r"], [[1, 0], [1, 1], [0, 1]])


class TabReturnTest(PageCase):
    def test_settings_and_bookmarks_are_read_again_when_the_tab_is_shown(self):
        r = self.page("""
  const on={},gets=[];document.addEventListener=(k,f)=>{on[k]=f;};
  run(document,map0,(p,o)=>{gets.push(p);return fetch(p,o);},()=>0,()=>0,()=>0,()=>'家',any());await tick();
  reply=p=>p==='/api/settings'?{restore_on_exit:false}:undefined;
  gets.length=0;document.hidden=true;on.visibilitychange?.();await tick();out.hidden=gets.length;
  document.hidden=false;on.visibilitychange?.();await tick();out.gets=gets.sort();out.restore=els['#restore-exit'].checked;""")
        self.assertEqual(r, {"hidden": 0, "gets": ["/api/bookmarks", "/api/settings", "/api/status"], "restore": False})


if __name__ == "__main__":
    unittest.main()
