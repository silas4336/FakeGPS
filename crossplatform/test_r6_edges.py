"""2026-12-10 第六輪：HTTP 異常標頭、請求 body 編碼、畸形路線座標、GPX 檔頭；
Ctrl+C 關閉時恢復位置、手機名稱編碼、路線起點與取消、裝置偵測不重疊、網頁的失敗回報。
只用標準庫、不接手機、不連網（路線服務換成假資料），伺服器只開在 127.0.0.1 的隨機 port。
執行：cd crossplatform && py -m unittest test_r6_edges -v"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import app

HERE = Path(__file__).resolve().parent
FAKE = str(HERE / "devtools" / "fake_pmd3")
BODY = b'{"name":"n","lat":1,"lon":2}'


class HttpEdgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("BOOKMARKS", "RECENTS", "SETTINGS", "ROUTE_GPX"):
            p = mock.patch.object(app, name, Path(tmp.name) / name.lower())
            p.start()
            self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        self.srv.handle_error = lambda *a: self.crashes.append(a)  # 處理執行緒丟例外＝連線直接斷、沒有回應
        self.crashes = []
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.local = f"127.0.0.1:{self.srv.server_port}"

    def raw(self, headers, body=BODY, path="/api/bookmarks/add", method="POST", host=True, origin=True, length=True):
        """直接寫 socket：http.client 送不出重複或不合法的標頭。回 (狀態碼, JSON)"""
        h = list(headers)
        if host:
            h.insert(0, f"Host: {self.local}")
        if origin:
            h.append(f"Origin: http://{self.local}")
        if length:
            h.append(f"Content-Length: {len(body)}")
        with socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=10) as c:
            c.sendall("\r\n".join([f"{method} {path} HTTP/1.1", *h, "", ""]).encode("latin-1") + body)
            data = b""
            while chunk := c.recv(65536):
                data += chunk
        self.assertEqual(self.crashes, [])
        head, _, payload = data.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(payload)

    def saved(self):
        return [b["name"] for b in app.jload(app.BOOKMARKS)]

    def test_baseline_ok(self):
        self.assertEqual(self.raw([]), (200, {"ok": True}))
        self.assertEqual(self.saved(), ["n"])

    def test_malformed_origin_gets_403_not_dropped(self):
        for o in ("http://[::1", "http://[bad]", "null", "", f"http://{self.local}/x", f"http://u@{self.local}", "http://"):
            with self.subTest(origin=o):
                self.assertEqual(self.raw([f"Origin: {o}"], origin=False)[0], 403)
        self.assertEqual(self.saved(), [])

    def test_duplicate_host_or_origin_rejected(self):
        self.assertEqual(self.raw(["Host: evil.example"])[0], 403)
        self.assertEqual(self.raw([f"Origin: http://{self.local}", "Origin: http://evil.example"], origin=False)[0], 403)
        self.assertEqual(self.raw([], host=False)[0], 403)
        self.assertEqual(self.saved(), [])

    def test_ambiguous_or_huge_body_length_rejected(self):
        # 不送 body：伺服器沒讀就關連線，Windows 會把還沒讀的資料變成 RST
        for h in (["Content-Length: 0", "Content-Length: 2"], ["Transfer-Encoding: chunked"],
                  ["Content-Length: 0", "Transfer-Encoding: chunked"], ["Content-Length: " + "9" * 5000]):
            with self.subTest(h=[x[:40] for x in h]):
                self.assertEqual(self.raw(h, body=b"", length=False)[0], 400)

    def test_body_with_utf8_bom_accepted(self):
        self.assertEqual(self.raw([], b"\xef\xbb\xbf" + BODY), (200, {"ok": True}))
        self.assertEqual(self.saved(), ["n"])

    def test_undecodable_body_is_error_without_side_effects(self):
        for body in (b"\xff\xfe", BODY.decode().encode("utf-16"), b"\xef\xbb\xbf", b"[" * 50000):
            with self.subTest(body=body[:8]):
                st, r = self.raw([], body)
                self.assertEqual((st, r["ok"]), (200, False))
        self.assertEqual(self.saved(), [])

    def test_stalled_body_times_out(self):
        self.assertTrue(app.H.timeout)
        with mock.patch.object(app.H, "timeout", 0.3):
            st, r = self.raw([f"Content-Length: {len(BODY) + 20}"], length=False)
        self.assertEqual((st, r["ok"]), (200, False))
        self.assertEqual(self.saved(), [])

    def test_lone_surrogate_label_does_not_fail_a_successful_set(self):
        with mock.patch.object(app, "set_location", return_value={"ok": True}):
            st, r = self.raw([], b'{"label":"a\\ud800b","lat":1,"lon":2}', "/api/set")
        self.assertEqual((st, r), (200, {"ok": True}))
        self.assertEqual([x["name"] for x in app.jload(app.RECENTS)], ["a?b"])
        self.assertEqual(app.label("\U0001f600 家"), "\U0001f600 家")  # 正常 emoji 不動

    def test_lone_surrogate_already_in_file_still_readable(self):
        app.BOOKMARKS.write_text('[{"name":"a\\ud800","lat":1,"lon":2}]', encoding="utf-8")
        st, r = self.raw([], b"", "/api/bookmarks", "GET", length=False)
        self.assertEqual((st, r["bookmarks"][0]["name"]), (200, "a?"))


class RouteEdgeTest(unittest.TestCase):
    START, END = (25.0, 121.5), (25.01, 121.51)

    def route(self, coords):
        with mock.patch.object(app, "_curl_json", return_value={"routes": [{"geometry": {"coordinates": coords}}]}):
            return app.route_coords(self.START, self.END, "walk")

    def test_malformed_coordinates_fall_back_to_straight_line(self):
        ok = [121.5, 25.0]
        for bad in (None, 5, True, "ab", {"a": 1, "b": 2}, [], [ok], [ok, None], [ok, {}], [ok, [121.5]], [ok, ["121", 25]],
                    [ok, [float("inf"), 25]], [ok, [121, float("nan")]], [ok, [10 ** 400, 25]], [ok, [181, 25]], [ok, [True, 25]]):
            with self.subTest(bad=str(bad)[:40]):
                self.assertEqual(self.route(bad), [self.START, self.END])

    def test_elevation_column_ignored(self):
        self.assertEqual(self.route([[121.5, 25, 10.0], [121.6, 25.1, None]]), [(25.0, 121.5), (25.1, 121.6)])

    def test_gpx_file_has_no_bom_and_one_consistent_namespace(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(app, "ROUTE_GPX", Path(d) / "r.gpx"), \
                mock.patch.object(app, "_spawn_sim"), mock.patch.object(app, "tunnel_ready", return_value=True), \
                mock.patch.dict(app._tunnel, {"host": "h", "port": "1"}), mock.patch.dict(app._sim), \
                mock.patch.dict(app._last):
            self.assertTrue(app._play_route([self.START, self.END], 13.9)["ok"])
            raw = app.ROUTE_GPX.read_bytes()
        self.assertTrue(raw.startswith(b'<?xml version="1.0" encoding="UTF-8"?>'))
        root = ET.fromstring(raw)
        ns = root.tag[:-len("gpx")]  # 有沒有預設命名空間都行，但整份要一致，不然播放端找不到點
        self.assertEqual({e.tag for e in root.iter()}, {ns + t for t in ("gpx", "trk", "trkseg", "trkpt", "time")})
        self.assertGreater(len(root.findall(f"{ns}trk/{ns}trkseg/{ns}trkpt")), 2)


class FakeProc:
    """活著的假子程序；terminate 後就算結束"""
    def __init__(self):
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 1

    def wait(self, timeout=None):
        return self.returncode


class StateTest(unittest.TestCase):
    """會動到 app 全域狀態的測試：用假 pymobiledevice3，前後都還原"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for p in (mock.patch.object(app, "SETTINGS", self.tmp / "settings.json"),
                  mock.patch.object(app, "ROUTE_GPX", self.tmp / "route.gpx"),
                  mock.patch.object(app, "BOOKMARKS", self.tmp / "bookmarks.json"),
                  mock.patch.object(app, "RECENTS", self.tmp / "recents.json"),
                  mock.patch.dict(os.environ, {"PYTHONPATH": FAKE, "FAKE_LOG": str(self.tmp / "log")}),
                  mock.patch.dict(app._tunnel), mock.patch.dict(app._sim), mock.patch.dict(app._last),
                  mock.patch.dict(app._dev, {"list": [], "at": None, "udid": None}), mock.patch.dict(app._route)):
            p.start()
            self.addCleanup(p.stop)

    def calls(self):
        log = self.tmp / "log"
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def post(self, path, body):
        """不開伺服器，直接走 do_POST"""
        raw, out = json.dumps(body).encode(), []
        h = app.H.__new__(app.H)
        h.path, h._local_only, h._body_size = path, lambda: True, lambda: len(raw)
        h.rfile = mock.Mock(read=lambda n: raw)
        h._send = lambda code, b, ctype=None: out.append(b)
        h.do_POST()
        return out[0]


class StateIsolationTest(StateTest):
    """StateTest 的子類別（含 test_r7_race）會送 /api/set、改書籤：所有狀態檔都要指到暫存資料夾，
    不能寫進使用者真的 ~/.fakegps（12/11 曾把假的「家 (1.5,2.5)」寫進 recents.json）"""

    def test_every_state_file_points_into_tmp(self):
        # 已知的四個，加上日後在 STATE_DIR 新增、卻沒在 StateTest patch 到的
        names = {"BOOKMARKS", "RECENTS", "SETTINGS", "ROUTE_GPX"} | {
            n for n, v in vars(app).items() if isinstance(v, Path) and v.parent == app.STATE_DIR}
        for n in sorted(names):
            with self.subTest(n):
                self.assertEqual(getattr(app, n).parent, self.tmp)

    def test_set_location_writes_recents_only_into_tmp(self):
        real = app.STATE_DIR / "recents.json"
        before = real.read_bytes() if real.exists() else None
        with mock.patch.object(app, "set_location", return_value={"ok": True}):
            self.assertTrue(self.post("/api/set", {"lat": 1.5, "lon": 2.5, "label": "隔離測試"})["ok"])
        self.assertEqual(real.read_bytes() if real.exists() else None, before)
        self.assertEqual([x["name"] for x in app.jload(app.RECENTS)], ["隔離測試"])


class RouteControlTest(StateTest):
    OLD = [(25.0, 121.5), (25.1, 121.5), (25.2, 121.5), (25.3, 121.5)]

    def setUp(self):
        super().setUp()
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        p = mock.patch.object(app, "_spawn_sim", side_effect=lambda cmd: app._sim.update(proc=FakeProc()))
        self.spawn = p.start()
        self.addCleanup(p.stop)

    def test_new_route_starts_where_the_running_one_is_now(self):
        app._sim.update(proc=FakeProc(), err=None, started=time.monotonic() - 1.2, duration=3, path=self.OLD)
        app._last.update(lat=25.3, lon=121.5)  # 路線一開始 _last 就是終點
        with mock.patch.object(app, "route_coords", side_effect=lambda s, e, m: [s, e]):
            r = self.post("/api/route", {"elat": 25.1, "elon": 121.6})
        self.assertTrue(r["ok"])
        self.assertEqual(r["path"][0], (25.1, 121.5))

    def test_finished_or_no_route_uses_last_position(self):
        app._last.update(lat=1.0, lon=2.0)
        self.assertEqual(app.current_pos(), (1.0, 2.0))
        app._sim.update(proc=FakeProc(), started=time.monotonic() - 999, duration=3, path=self.OLD)
        self.assertEqual(app.current_pos(), self.OLD[-1])

    def test_clear_or_stop_while_looking_up_cancels_the_route(self):
        for path in ("/api/clear", "/api/stop"):
            with self.subTest(path=path), mock.patch.object(app, "run", return_value=(0, "", "")):
                def slow(s, e, m):
                    self.assertTrue(self.post(path, {})["ok"])  # 查路線期間使用者按了清除／停止
                    return [s, e]
                with mock.patch.object(app, "route_coords", side_effect=slow):
                    r = self.post("/api/route", {"slat": 25.0, "slon": 121.5, "elat": 25.1, "elon": 121.6})
                self.assertFalse(r["ok"])
                self.spawn.assert_not_called()

    def test_clear_after_drop_fails_fast(self):
        app._tunnel["proc"].terminate()
        with mock.patch.object(app, "run") as run:
            r = app.clear_location()
        self.assertFalse(r["ok"])
        self.assertIn("重新連線", r["error"])
        run.assert_not_called()


class DeviceDetectTest(StateTest):
    def test_emoji_and_chinese_device_name(self):
        # 照 pymobiledevice3 11.59.0：__main__ 把輸出改成 backslashreplace，print_json 用 ensure_ascii=False
        name = "小明的 iPhone \U0001f4f1"
        script = self.tmp / "fake.py"
        script.write_text("import json, sys\nsys.stdout.reconfigure(errors='backslashreplace')\n"
                          f"print(json.dumps([{{'Identifier': 'X', 'DeviceName': {ascii(name)}}}], ensure_ascii=False))",
                          encoding="utf-8")
        for enc in ("cp950", "utf-8"):  # 使用者環境的編碼不該影響結果
            with self.subTest(enc=enc), mock.patch.object(app, "PMD3", [sys.executable, str(script)]), \
                    mock.patch.dict(os.environ, {"PYTHONIOENCODING": enc}):
                self.assertEqual([d["name"] for d in app.detect_devices()], [name])

    def test_slow_detection_does_not_pile_up(self):
        started, go, n = threading.Event(), threading.Event(), []

        def slow():
            n.append(1)
            started.set()
            go.wait(10)
            return [{"udid": "A", "name": "a", "version": "1"}]
        with mock.patch.object(app, "detect_devices", side_effect=slow):
            first = threading.Thread(target=app.device)
            first.start()
            self.assertTrue(started.wait(5))
            polls = [threading.Thread(target=app.device) for _ in range(5)]
            for t in polls:
                t.start()
            for t in polls:
                t.join(2)
            stuck = sum(t.is_alive() for t in polls)
            go.set()
            for t in (first, *polls):
                t.join(5)
            self.assertEqual((len(n), stuck), (1, 0))
            self.assertEqual(app.device()["udid"], "A")


# 在自己的主控台裡跑 main()，連線、設位置後對整個主控台送 Ctrl+C（跟使用者在視窗按的一樣）
CTRL_C_CHILD = """
import ctypes, sys, threading
sys.path.insert(0, sys.argv[1])
import app
app.PORT, app.webbrowser.open = 0, lambda u: None
def go():
    app.start_tunnel(); app.set_location(25.0, 121.5)
    ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0)
ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
threading.Thread(target=go, daemon=True).start()
app.main()
"""


class ShutdownTest(StateTest):
    @unittest.skipUnless(sys.platform == "win32", "Windows 主控台的 Ctrl+C 行為")
    def test_ctrl_c_restores_real_location(self):
        home = str(self.tmp)  # ~/.fakegps 也指到暫存資料夾
        p = subprocess.Popen([sys.executable, "-c", CTRL_C_CHILD, str(HERE)], stdout=subprocess.DEVNULL,
                             env={**os.environ, "USERPROFILE": home, "HOME": home}, creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(p.kill)
        self.assertEqual(p.wait(60), 0)
        self.assertEqual(self.calls()[-1][:4], ["developer", "dvt", "simulate-location", "clear"])

    def test_second_ctrl_c_while_restoring_still_closes_tunnel(self):
        tunnel = FakeProc()
        app._tunnel.update(proc=tunnel, host="h", port="1", mounted=True)
        with mock.patch.object(app, "run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            app.shutdown()
        self.assertIsNotNone(tunnel.poll())
        self.assertIsNone(app._tunnel["host"])

    def test_shutdown_while_connecting_does_not_start_the_fallback_tunnel(self):
        app._tunnel.update(proc=None, host=None, port=None, mounted=False)
        out = {}
        with mock.patch.dict(os.environ, {"FAKE_TUNNEL": "hang"}):
            t = threading.Thread(target=lambda: out.update(app.start_tunnel()))
            t.start()
            deadline = time.monotonic() + 15
            while not any(c[1:2] == ["start-tunnel"] for c in self.calls()) and time.monotonic() < deadline:
                time.sleep(0.05)
            app.shutdown()
            t.join(3)
            hung = t.is_alive()
            if hung:  # 修補前：第二種 tunnel 已經開起來了，收掉再判定失敗
                app.shutdown()
                t.join(40)
        self.assertEqual([c[0] for c in self.calls() if c[1:2] == ["start-tunnel"]], ["lockdown"])
        self.assertFalse(hung)
        self.assertFalse(out["ok"])


# 用 node 跑 index.html 裡的程式：DOM、地圖都是什麼都吞的假物件，只看 toast 和送出的請求
PAGE_HARNESS = """
const fs=require('fs'),html=fs.readFileSync(process.argv[1],'utf8');
const src=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
const any=()=>new Proxy(function(){},{get:(t,k)=>k===Symbol.toPrimitive?()=>'1':k===Symbol.iterator?undefined:k in t?t[k]:(t[k]=any()),apply:()=>any(),set:(t,k,v)=>{t[k]=v;return true;}});
const els={},document={querySelector:s=>els[s]??=any(),querySelectorAll:()=>[],createElement:any,addEventListener(){}, activeElement:any()};
let reply=()=>({bookmarks:[],recents:[]}),sent=[];
const fetch=async(p,o)=>{if(o&&o.body)sent.push(p);const r=reply(p,o);if(r instanceof Error)throw r;return {json:async()=>r};};
const run=new Function('document','L','fetch','setInterval','setTimeout','clearTimeout','prompt','Option',
  src+';return {sendNudge,star:()=>$("#b-star").onclick(),pick,toast:()=>$("#toast").textContent};');
(async()=>{
  const pg=run(document,any(),fetch,()=>0,()=>0,()=>0,()=>'家',any());
  pg.pick(25,121.5,'家');els['#lat'].value='25';els['#lon'].value='121.5';
  reply=p=>p==='/api/bookmarks/add'?{ok:false,error:'disk'}:{bookmarks:[],recents:[]};
  await pg.star();const star=pg.toast();
  reply=()=>new Error('down');await pg.sendNudge([1,2]).catch(()=>{});
  sent=[];reply=()=>({ok:true});await pg.sendNudge([1,2]);
  console.log(JSON.stringify({star,sent}));process.exit(0);
})().catch(e=>{console.error(e);process.exit(1);});
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能跑網頁程式")
class PageTest(unittest.TestCase):
    def test_failures_are_shown_and_joystick_recovers(self):
        p = subprocess.run(["node", "-e", PAGE_HARNESS, str(HERE / "index.html")], capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertEqual(r["star"], "書籤沒存成：disk")  # 原本不看結果，一律顯示「已加書籤」
        self.assertEqual(r["sent"], ["/api/set"])  # 斷線過一次之後搖桿還能送


if __name__ == "__main__":
    unittest.main()
