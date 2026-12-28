"""2026-12-28 第十一輪：偵測失敗的原因、沒連線時的路線、使用者目錄、瀏覽器中途斷線、中文輸入法、地圖連結、操作回饋、鍵盤與螢幕報讀。
只用標準庫、不接手機、不連網；子程序都是假物件。執行：cd crossplatform && py -m unittest test_r11_edges -v"""
import contextlib
import io
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

import app
from test_r6_edges import FakeProc, StateTest
from test_r9_burn import PageCase


class DetectReasonTest(StateTest):
    """沒裝 pymobiledevice3（或 Apple 裝置 app）時偵測指令每次都失敗，畫面卻只說「插上 iPhone」；
    連線鈕因為「沒有手機」按不下去，按了才看得到的原因永遠看不到"""

    def test_status_says_why_detection_failed(self):
        with mock.patch.object(app, "run", return_value=(1, "", "Traceback…\nModuleNotFoundError: No module named 'pymobiledevice3'")):
            s = app.status()
        self.assertFalse(s["device_connected"])
        self.assertIn("pip install", s["device_error"]["hint"])
        self.assertIn("No module named", s["device_error"]["detail"])

    def test_unknown_failure_shows_its_last_line(self):
        with mock.patch.object(app, "run", return_value=(1, "", "INFO start\nBoomError: something new\n")):
            self.assertIn("BoomError: something new", app.status()["device_error"]["hint"])

    def test_missing_apple_usb_service(self):
        with mock.patch.object(app, "run", return_value=(1, "", "ERROR Failed to connect to usbmuxd socket. Make sure it's running.")):
            self.assertIn("Apple 裝置", app.status()["device_error"]["hint"])

    def test_no_phone_plugged_in_is_not_an_error(self):
        with mock.patch.object(app, "run", return_value=(0, "[]", "")):
            self.assertIsNone(app.status()["device_error"])

    def test_reason_goes_away_once_a_phone_is_found(self):
        with mock.patch.object(app, "run", return_value=(1, "", "boom")):
            self.assertIsNotNone(app.status()["device_error"])
        app._dev["at"] = time.monotonic() - app.DEVICE_TTL - 1
        out = json.dumps([{"Identifier": "U1", "DeviceName": "x", "ConnectionType": "USB"}])
        with mock.patch.object(app, "run", return_value=(0, out, "")):
            s = app.status()
        self.assertTrue(s["device_connected"])
        self.assertIsNone(s["device_error"])

    def test_reason_does_not_flicker_while_detecting_again(self):
        """每 15 秒重新偵測一次、每次要好幾秒：這段期間別的輪詢原本會看到「沒有錯誤」，提示一下有一下沒有"""
        with mock.patch.object(app, "run", return_value=(1, "", "boom")):
            app.status()
        seen = []

        def slow(args, **kw):
            seen.append(app._dev["err"])
            return 1, "", "boom"
        app._dev["at"] = time.monotonic() - app.DEVICE_TTL - 1
        with mock.patch.object(app, "run", side_effect=slow):
            app.status()
        self.assertEqual(seen, ["boom"])

    def test_entries_without_an_identifier_are_skipped(self):
        """沒有識別碼的項目連不了（--udid None 開不起子程序），畫面還會寫「手機：null」"""
        out = json.dumps([{"ConnectionType": "USB", "DeviceName": None}, {"Identifier": 5, "ConnectionType": "USB"}, "x",
                          {"Identifier": "U2", "DeviceName": 7, "ConnectionType": "USB"}])
        with mock.patch.object(app, "run", return_value=(0, out, "")):
            self.assertEqual(app.detect_devices(), [{"udid": "U2", "name": "U2", "version": None}])


class DetectReasonPageTest(PageCase):
    def test_page_shows_the_reason_and_lets_you_press_connect(self):
        r = self.page("""
  reply=p=>p==='/api/status'?{...ST,device_connected:false,device_name:null,tunnel_up:false,simulating:false,device_error:{hint:'找不到 pymobiledevice3',detail:'Traceback'}}:undefined;
  await pg.refresh();out.err=[els['#hint'].textContent,els['#hint'].title,els['#b-conn'].disabled];
  reply=p=>p==='/api/status'?{...ST,device_connected:false,device_name:null,tunnel_up:false,simulating:false,device_error:null}:undefined;
  await pg.refresh();out.none=[els['#hint'].textContent.includes('插上 iPhone'),els['#hint'].title,els['#b-conn'].disabled];""")
        self.assertIn("找不到 pymobiledevice3", r["err"][0])
        self.assertEqual(r["err"][1:], ["Traceback", False])
        self.assertEqual(r["none"], [True, "", True])


class RouteRequestTest(StateTest):
    """按下「開始移動」之後、查路線服務之前就能知道不會成功的情況"""

    def setUp(self):
        super().setUp()
        self.asked = []

        def route_coords(s, e, m):
            self.asked.append((tuple(s), tuple(e)))
            return [tuple(s), tuple(e)]
        for p in (mock.patch.object(app, "route_coords", route_coords),
                  mock.patch.object(app, "_spawn_sim", lambda cmd: app._sim.update(proc=FakeProc()))):
            p.start()
            self.addCleanup(p.stop)

    def connect(self):
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="1", mounted=True)

    def test_not_connected_is_said_before_asking_the_route_service(self):
        """原本先查路線（服務慢的話最久 30 秒，起終點也送出去了）才說「請先連線手機」"""
        gen = app._route["gen"]
        r = self.post("/api/route", {"slat": 25, "slon": 121.5, "elat": 25.1, "elon": 121.5})
        self.assertFalse(r["ok"])
        self.assertIn("請先連線手機", r["error"])
        self.assertEqual(self.asked, [])
        self.assertEqual(app._route["gen"], gen)  # 什麼都沒做，不讓別的操作作廢

    def test_same_start_and_end(self):
        """設定位置之後沒選別的終點就按開始移動：原本停掉模擬、走一條 0 公尺的路線，馬上說「已抵達終點」；
        在離馬路遠的地方還會走去馬路再走回來"""
        self.connect()
        sim = FakeProc()
        app._sim.update(proc=sim)
        app._last.update(lat=25.0338, lon=121.5645)
        for body in ({}, {"slat": 25.0338, "slon": 121.5645}, {"slat": 25.033801, "slon": 121.564501}):
            with self.subTest(body):
                r = self.post("/api/route", {**body, "elat": 25.0338, "elon": 121.5645})
                self.assertFalse(r["ok"])
                self.assertIn("同一個地方", r["error"])
        self.assertEqual(self.asked, [])
        self.assertIs(app._sim["proc"], sim)
        self.assertIsNone(sim.poll())  # 正在模擬的位置沒有被停掉

    def test_same_place_written_on_both_sides_of_the_date_line(self):
        self.connect()
        r = self.post("/api/route", {"slat": 0, "slon": 180, "elat": 0, "elon": -180})
        self.assertIn("同一個地方", r["error"])

    def test_a_few_metres_apart_is_still_a_route(self):
        self.connect()
        r = self.post("/api/route", {"slat": 25, "slon": 121.5, "elat": 25.00003, "elon": 121.5})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["path"][-1], (25.00003, 121.5))


class ConnectionQueueTest(StateTest):
    def test_burst_of_connections_is_not_dropped(self):
        """標準庫預設只排 5 條連線：幾個分頁同時重新整理（每頁一次好幾個請求）時，排不進去的會被重設或卡一秒以上，
        網頁就閃一下「連不到 FakeGPS 程式」；壓力測試也因此偶發 ConnectionResetError"""
        srv = app.Server(("127.0.0.1", 0), app.H)
        self.addCleanup(srv.server_close)
        socks = []
        for _ in range(40):  # 還沒開始收連線（等於忙不過來）的時候先擠進來
            c = socket.socket()
            self.addCleanup(c.close)
            c.setblocking(False)
            c.connect_ex(("127.0.0.1", srv.server_port))
            socks.append(c)
        _, ready, _ = select.select([], socks, [], 0)
        deadline = time.monotonic() + 0.5
        while len(ready) < 40 and time.monotonic() < deadline:
            time.sleep(0.02)
            _, ready, _ = select.select([], socks, [], 0)
        self.assertEqual(len(ready), 40)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        req = f"GET /api/settings HTTP/1.0\r\nHost: 127.0.0.1:{srv.server_port}\r\n\r\n".encode()
        for c in socks:
            c.settimeout(5)
            c.sendall(req)
        for c in socks:
            self.assertIn(b" 200 ", c.recv(64))


class UserFolderTest(StateTest):
    def child(self, code, home):
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run([sys.executable, "-c", code], cwd=Path(app.__file__).parent, env=env,
                              capture_output=True, encoding="utf-8", timeout=30)

    def test_importing_does_not_touch_the_user_folder(self):
        """跑測試只要 import app 就在使用者目錄建了 .fakegps；要存檔時才建就好"""
        p = self.child("import app; print(app.load_settings(), app.jload(app.BOOKMARKS))", self.tmp)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_state_path_taken_by_a_file_does_not_stop_the_program(self):
        """.fakegps 是一個檔案（同步軟體、手誤）：原本 import 就 FileExistsError，視窗一閃就關。書籤存不了，但其他功能照用"""
        (self.tmp / ".fakegps").write_text("")
        p = self.child("import app; print(app.load_settings()['restore_on_exit'], app.jload(app.BOOKMARKS))", self.tmp)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "True []"), p.stderr)

    def test_folder_deleted_while_running(self):
        """程式開著時把 .fakegps 整個刪掉（想清空紀錄）：原本到重開程式前書籤都存不了，路線也走不了"""
        d = self.tmp / "gone" / ".fakegps"
        with mock.patch.multiple(app, BOOKMARKS=d / "bookmarks.json", RECENTS=d / "recents.json", SETTINGS=d / "settings.json",
                                 ROUTE_GPX=d / "route.gpx"):
            self.assertTrue(self.post("/api/bookmarks/add", {"name": "家", "lat": 25, "lon": 121.5})["ok"])
            shutil.rmtree(d)
            self.assertTrue(self.post("/api/settings", {"restore_on_exit": False})["ok"])
            shutil.rmtree(d)
            app._tunnel.update(proc=FakeProc(), host="fd00::1", port="1", mounted=True)
            with mock.patch.object(app, "_spawn_sim", lambda cmd: app._sim.update(proc=FakeProc())):
                self.assertTrue(app.play_route([(25, 121.5), (25.001, 121.5)], 1.4)["ok"])
            self.assertTrue((d / "route.gpx").exists())


class FakeServerTest(unittest.TestCase):
    def test_trying_the_page_without_a_phone_leaves_the_user_folder_alone(self):
        """devtools/fake_server.py 說不碰 ~/.fakegps，但設定檔漏了改路徑：勾一下「關閉程式時恢復」就寫進真的設定"""
        with tempfile.TemporaryDirectory() as home, socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()
            env = {**os.environ, "HOME": home, "USERPROFILE": home, "TMPDIR": home, "TEMP": home, "TMP": home,
                   "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
            p = subprocess.Popen([sys.executable, str(Path(app.__file__).parent / "devtools" / "fake_server.py"), str(port)],
                                 env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                base = f"http://127.0.0.1:{port}"
                for path, body in (("/api/settings", {"restore_on_exit": False}), ("/api/bookmarks/add", {"name": "家", "lat": 1, "lon": 2})):
                    for _ in range(100):  # 等它開始聽
                        try:
                            req = urllib.request.Request(base + path, json.dumps(body).encode(), {"Origin": base})
                            with urllib.request.urlopen(req, timeout=5) as r:
                                self.assertTrue(json.load(r)["ok"])
                            break
                        except urllib.error.URLError:
                            time.sleep(0.05)
                    else:
                        self.fail("伺服器沒起來")
            finally:
                p.terminate()
                p.wait(10)
            self.assertFalse((Path(home) / ".fakegps").exists())


class HangUpTest(StateTest):
    """瀏覽器關分頁、重新整理時，還沒回完的請求會斷線：不是程式錯誤，視窗裡原本會印出兩大段 traceback"""

    def run_request(self, h, path, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        h.path, h._local_only, h._body_size = path, lambda: True, lambda: len(raw)
        h.rfile = mock.Mock(read=lambda n: raw)
        h.close_connection = False
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            (h.do_GET if body is None else h.do_POST)()
        self.assertEqual(err.getvalue(), "")
        self.assertTrue(h.close_connection)

    def test_browser_gone_before_the_answer(self):
        for exc in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            for path, body in (("/api/status", None), ("/", None), ("/api/stop", {})):
                with self.subTest(exc=exc.__name__, path=path), mock.patch.object(app, "status", return_value={}):
                    h, sent = app.H.__new__(app.H), []

                    def send(code, b, ctype=None):
                        sent.append(code)
                        raise exc
                    h._send = send
                    self.run_request(h, path, body)
                    self.assertEqual(sent, [200])  # 不再試著回 500 給已經不在的瀏覽器

    def test_position_already_sent_is_still_remembered(self):
        """位置送出後瀏覽器才斷線：照樣記進最近使用"""
        h = app.H.__new__(app.H)
        h._send = mock.Mock(side_effect=BrokenPipeError)
        with mock.patch.object(app, "set_location", return_value={"ok": True}):
            self.run_request(h, "/api/set", {"lat": 1, "lon": 2, "label": "家"})
        self.assertEqual([x["name"] for x in app.jload(app.RECENTS)], ["家"])


    def test_gone_even_before_the_request_line(self):
        """瀏覽器預先開的連線被重設（Windows 上很常見）：發生在 do_GET 之前，要在伺服器這層擋；其他例外照樣印"""
        srv = app.Server(("127.0.0.1", 0), app.H)
        self.addCleanup(srv.server_close)
        for exc, quiet in ((ConnectionResetError(), True), (BrokenPipeError(), True), (ValueError("bug"), False)):
            err = io.StringIO()
            with self.subTest(exc), contextlib.redirect_stderr(err):
                try:
                    raise exc
                except Exception:
                    srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(err.getvalue() == "", quiet)


# 在自己的終端機裡跑 main()，連線、設位置，好了就寫下 tunnel 的 pid（macOS／Linux 版；Windows 版在 test_r6、test_r10）
TERMINAL_CHILD = """
import fcntl, sys, termios, threading
sys.path.insert(0, sys.argv[1])
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
import app
app.PORT, app.webbrowser.open = 0, lambda u: None
def go():
    app.start_tunnel(); app.set_location(25.0, 121.5)
    app._write_text_atomic(sys.argv[2], str(app._tunnel["proc"].pid))
clear = app._clear_location
def slow_clear(*a):  # 等一下再清除：跟真的一樣，這時候 tunnel 還要活著才送得到手機
    p = app._tunnel["proc"]
    app.time.sleep(0.5)
    app._write_text_atomic(sys.argv[2] + ".alive", str(p.poll() is None))
    return clear(*a)
app._clear_location = slow_clear
threading.Thread(target=go, daemon=True).start()
app.main()
"""


@unittest.skipIf(sys.platform == "win32", "macOS／Linux 終端機的關閉行為")
class TerminalCloseTest(StateTest):
    """在終端機按 Ctrl+C 會送給同一組的所有程序：tunnel 比主程式先死，「關閉程式時恢復真實位置」送不出去，手機停在假位置。
    關掉終端機視窗（SIGHUP）、系統關機或 kill（SIGTERM）則是主程式直接結束，什麼都沒收"""

    def close_with(self, how):
        import pty
        master, slave = pty.openpty()
        ready = self.tmp / "tunnel.pid"
        p = subprocess.Popen([sys.executable, "-c", TERMINAL_CHILD, str(Path(app.__file__).parent), str(ready)],
                             stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                             env={**os.environ, "HOME": str(self.tmp)})
        os.close(slave)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        tunnel = int(ready.read_text())
        if how == "ctrl-c":
            os.write(master, b"\x03")
        elif how == "close":
            os.close(master)
        else:
            p.terminate()
        p.wait(20)
        if how != "close":
            os.close(master)
        try:
            os.kill(tunnel, signal.SIGKILL)
            left = True
        except ProcessLookupError:
            left = False
        alive = ready.with_name(ready.name + ".alive")
        return self.calls()[-1][:4], alive.exists() and alive.read_text(), left

    def test_real_location_is_restored(self):
        for how in ("ctrl-c", "close", "kill"):
            with self.subTest(how):
                for n in ("tunnel.pid", "tunnel.pid.alive"):
                    (self.tmp / n).unlink(missing_ok=True)
                last, alive, left = self.close_with(how)
                self.assertEqual(alive, "True", "清除的時候 tunnel 已經不在了")
                self.assertEqual(last, ["developer", "dvt", "simulate-location", "clear"])
                self.assertFalse(left, "tunnel 還留在背景")


    def test_nohup_is_respected(self):
        """用 nohup 開的（SIGHUP 本來就忽略）是要讓它在關掉終端機後繼續跑"""
        for s in (signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, s, signal.getsignal(s))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        app._on_terminal_close()
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        with self.assertRaises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)  # 第二次不再打斷正在恢復的位置


class ConnectCrashTest(StateTest):
    def test_unexpected_error_while_connecting_is_a_normal_failure(self):
        """開子程序本身失敗（防毒擋下、檔案被刪）：原本回 500，畫面三個步驟全灰、狀態永遠停在「② 建立 tunnel」"""
        dev = {"udid": "U1", "name": "x", "version": None}
        with mock.patch.object(app, "detect_devices", return_value=[dev]), \
                mock.patch.object(app.subprocess, "Popen", side_effect=PermissionError(13, "Access is denied")), \
                contextlib.redirect_stderr(io.StringIO()):
            r = app.start_tunnel()
        self.assertFalse(r["ok"])
        self.assertEqual(r["step"], "tunnel")
        self.assertIn("權限不足", r["error"])
        self.assertIn("PermissionError", r["detail"])
        self.assertIsNone(app._tunnel["step"])
        self.assertFalse(app._tunnel_lock.locked())


# 另開一頁，留住各元素用 addEventListener 掛的函式（on['#q'].input）和 setTimeout 排的工作（timers）
PAGE2 = """
  const on={},timers=[];const spy=s=>{const e=document.querySelector(s);e.addEventListener=(t,f)=>{(on[s]??={})[t]=f;};return e;};['#q','#lat','#lon'].forEach(spy);
  const p2=run(document,map0,fetch,()=>0,(f,ms)=>{timers.push({f,ms});return timers.length;},()=>0,()=>'家',any());await tick();
  const flush=async()=>{for(const t of timers.splice(0))t.f();await tick();};
"""


class ChineseInputTest(PageCase):
    def test_search_waits_until_the_word_is_finished(self):
        """注音／拼音選字前也會觸發 input：原本把「ㄊㄞˊㄅㄟˇ」這種組字中的內容送去查地名"""
        r = self.page(PAGE2 + """
  const asked=[];reply=p=>{if(p.startsWith('/api/search')){asked.push(decodeURIComponent(p.split('q=')[1]));return {ok:true,results:[]};}};
  els['#q'].value='ㄊㄞˊㄅㄟˇ';on['#q'].input({isComposing:true});await flush();out.mid=asked.slice();
  els['#q'].value='台北';on['#q'].compositionend?.({});await flush();out.done=asked.slice();
  els['#q'].value='台北1';on['#q'].input({isComposing:false});await flush();out.plain=asked.slice();""")
        self.assertEqual(r, {"mid": [], "done": ["台北"], "plain": ["台北", "台北1"]})

    def test_enter_searches_at_once_but_not_while_choosing_characters(self):
        r = self.page(PAGE2 + """
  const asked=[];reply=p=>{if(p.startsWith('/api/search'))asked.push(p);};els['#q'].value='東京駅';
  const key=on['#q'].keydown||(()=>{});out.n=[];
  for(const e of [{key:'Enter',isComposing:true},{key:'Enter',keyCode:229},{key:'a'},{key:'Enter'}]){key({preventDefault(){},...e});await tick();out.n.push(asked.length);}""")
        self.assertEqual(r["n"], [0, 0, 0, 1])

    def test_enter_in_a_coordinate_box_sets_the_location(self):
        r = self.page(PAGE2 + """
  const key=on['#lon']?.keydown||(()=>{});els['#lat'].value='25.5';els['#lon'].value='121.5';sent.length=0;out.r=[];
  for(const e of [{key:'5'},{key:'Enter',isComposing:true},{key:'Enter'}]){key({preventDefault(){},...e});await tick();out.r.push(sent.filter(x=>x.p==='/api/set').length);}""")
        self.assertEqual(r["r"], [0, 0, 1])


class MapLinkTest(PageCase):
    GOOD = [
        ("https://maps.apple.com/place?address=Taipei&coordinate=25.0338,121.5645&name=101", 25.0338, 121.5645),
        ("https://maps.apple.com/?ll=25.0338,121.5645&q=101", 25.0338, 121.5645),
        ("https://www.openstreetmap.org/?mlat=-33.8568&mlon=151.2153#map=17/1/2", -33.8568, 151.2153),
        ("https://www.openstreetmap.org/#map=17/25.0338/121.5645", 25.0338, 121.5645),
        ("geo:25.0338,121.5645?z=15", 25.0338, 121.5645),
        ("geo:0,0?q=25.0338,121.5645(101)", 25.0338, 121.5645),
        ("GEO:-33.8568,151.2153", -33.8568, 151.2153),
        ("台北101 https://www.google.com/maps/@25.0338,121.5645,15z", 25.0338, 121.5645),
    ]

    def test_links_shared_from_other_maps(self):
        r = self.page("""
  document.querySelector('#lat');document.querySelector('#lon');
  for(const a of %s){sent.length=0;els['#lat'].value=a;els['#lon'].value='';await els['#b-set'].onclick();await tick();
    const s=sent.find(x=>x.p==='/api/set');(out.r??=[]).push(s?[s.body.lat,s.body.lon]:null);}""" % json.dumps([g[0] for g in self.GOOD]))["r"]
        for (url, lat, lon), got in zip(self.GOOD, r):
            with self.subTest(url):
                self.assertEqual(got, [lat, lon])

    def test_link_without_coordinates_is_explained_and_not_sent_anywhere(self):
        """手機分享出來的是短網址，裡面沒有座標：原本整串網址拿去當地名查，什麼都沒出現、也沒說為什麼"""
        r = self.page("""
  const asked=[];document.querySelector('#toast');document.querySelector('#lat');document.querySelector('#lon');reply=p=>{asked.push(p);};out.r=[];
  for(const u of ['https://maps.app.goo.gl/AbCd123','台北101 https://maps.app.goo.gl/AbCd123','geo:0,0?q=Taipei','https://www.google.com/maps/dir/A/B/@25.03,121.56,15z']){
    asked.length=0;els['#q'].value=u;els['#toast'].textContent='';await pg.doSearch();const a=els['#toast'].textContent;
    els['#lat'].value=u;els['#lon'].value='';els['#toast'].textContent='';await els['#b-set'].onclick();out.r.push([asked.slice(),a.includes('短網址'),els['#toast'].textContent.includes('短網址')]);}""")
        self.assertEqual(r["r"], [[[], True, True]] * 4)


class SearchMessageTest(PageCase):
    def test_says_searching_and_nothing_found(self):
        """服務慢或查不到時，搜尋框下面原本一片空白，分不出是還在查、沒結果還是壞了"""
        r = self.page("""
  const box=document.querySelector('#results');let shown='';box.replaceChildren=(...n)=>{shown=n.map(e=>e.textContent).join('|');};
  Object.defineProperty(box,'innerHTML',{set(v){if(!v)shown='';},get:()=>shown});
  els['#q'].value='沒有這個地方';reply=p=>p.startsWith('/api/search')?'wait':undefined;
  const s=pg.doSearch();await tick();out.busy=shown;pend[0].res({ok:true,results:[]});await s;out.none=shown;
  els['#q'].value='x';await pg.doSearch();out.cleared=shown;""")
        self.assertIn("搜尋中", r["busy"])
        self.assertIn("沒有這個地方", r["none"])
        self.assertEqual(r["cleared"], "")


class ButtonFeedbackTest(PageCase):
    """查路線最久 30 秒、清除最久 15 秒、設定要 1 秒以上：按下去畫面完全沒反應，不知道有沒有按到"""

    def test_buttons_say_they_are_working(self):
        r = self.page("""
  pg.pick(25,121.5,'家');const txt=b=>String(els[b].textContent);out.r=[];
  for(const [b,p] of [['#b-go','/api/route'],['#b-clear','/api/clear'],['#b-set','/api/set']]){
    pend.length=0;reply=q=>q===p?'wait':undefined;const c=els[b].onclick();await tick();const busy=txt(b);
    pend[0].res(p==='/api/route'?route:{ok:true});await c;await tick();out.r.push([busy,txt(b)]);}""")
        self.assertEqual(r["r"], [["查路線中…", "▶ 開始移動"], ["清除中…", "清除"], ["送出中…", "✅ 設定"]])

    def test_label_goes_back_when_another_button_takes_over(self):
        """查路線查到一半改按清除：「查路線中…」要馬上收掉；較舊的回應晚到也不能動到新的狀態"""
        r = self.page("""
  pg.pick(25,121.5,'家');const txt=b=>String(els[b].textContent);reply=q=>['/api/route','/api/clear'].includes(q)?'wait':undefined;
  const a=els['#b-go'].onclick();await tick();const b=els['#b-clear'].onclick();await tick();out.now=[txt('#b-go'),txt('#b-clear')];
  pend[0].res({ok:false,superseded:true,error:'x'});await a;await tick();out.late=[txt('#b-go'),txt('#b-clear')];
  pend[1].res({ok:true});await b;await tick();out.end=[txt('#b-go'),txt('#b-clear')];
  reply=q=>q==='/api/route'?new Error('down'):undefined;await els['#b-go'].onclick();out.down=txt('#b-go');""")
        self.assertEqual(r, {"now": ["▶ 開始移動", "清除中…"], "late": ["▶ 開始移動", "清除中…"], "end": ["▶ 開始移動", "清除"], "down": "▶ 開始移動"})

    def test_replaced_clear_is_not_shown_as_a_failure(self):
        """按了清除馬上又設定新位置（或連按兩次清除）：原本跳紅色「清除結果已過時」，其實照使用者最後按的在做"""
        r = self.page("""
  document.querySelector('#toast').textContent='';reply=p=>p==='/api/clear'?{ok:false,superseded:true,error:'清除結果已過時'}:undefined;
  await els['#b-clear'].onclick();out.toast=els['#toast'].textContent;""")
        self.assertEqual(r["toast"], "")


class MessageTest(PageCase):
    def test_long_messages_stay_long_enough_to_read(self):
        """原本不管多長一律 2.6 秒：「請到設定 → 隱私權與安全性 → …」這種 60 字的錯誤還沒看完就消失"""
        r = self.page(PAGE2 + """
  p2.pick(25,121.5,'家');const say=async m=>{reply=p=>p==='/api/set'?{ok:false,error:m}:undefined;timers.length=0;await els['#b-set'].onclick();return timers.at(-1).ms;};
  out.short=await say('x');out.long=await say('字'.repeat(60));out.huge=await say('字'.repeat(900));""")
        self.assertGreaterEqual(r["short"], 2600)
        self.assertGreaterEqual(r["long"], 7000)
        self.assertLessEqual(r["huge"], 15000)

    def test_route_messages_use_the_words_on_the_buttons(self):
        """原本顯示「已送出路線（walk）」"""
        r = self.page("""
  pg.pick(25.1,121.6,'終點');out.r=[];
  for(const x of [{},{fallback:'straight'}]){reply=p=>p==='/api/route'?{...route,...x}:undefined;await els['#b-go'].onclick();out.r.push(els['#toast'].textContent);}""")
        for m in r["r"]:
            self.assertIn("步行", m)
            self.assertNotIn("walk", m)
        self.assertIn("沒有路", r["r"][1])  # 離島之間本來就沒有路，不一定是服務連不上


class SameNameChipTest(PageCase):
    def test_points_picked_on_the_map_can_be_told_apart(self):
        """在地圖上點的位置都叫「地圖選點」：最近使用一整排長得一模一樣"""
        r = self.page("""
  reply=p=>p==='/api/bookmarks'?{bookmarks:[],recents:[{name:'地圖選點',lat:25.03381,lon:121.56452},{name:'拖曳',lat:-1,lon:2},{name:'家',lat:3,lon:4},{name:'',lat:5,lon:6}]}:undefined;
  made.length=0;await pg.loadBM();out.t=made.map(e=>String(e.textContent)).filter(t=>t.includes('📍'));""")
        self.assertEqual(r["t"], ["📍 地圖選點 25.0338,121.5645", "📍 拖曳 -1.0000,2.0000", "📍 家", "📍 5.000,6.000"])


class RouteStartTest(PageCase):
    def test_start_point_can_go_back_to_the_current_position(self):
        """「設為起點」按過一次就改不回來：之後每條路線都從那個舊起點出發，手機先瞬移回去，只能重新整理網頁"""
        r = self.page("""
  const go=async()=>{sent.length=0;await els['#b-go'].onclick();const b=sent.find(x=>x.p==='/api/route').body;return [b.slat,b.slon];};
  reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,last:{lat:1,lon:2}}:undefined;
  pg.pick(25,121.5,'A');await els['#b-start'].onclick();out.shown=els['#b-start-x'].hidden;
  pg.pick(25.1,121.6,'B');out.fixed=await go();
  await els['#b-start-x'].onclick();await tick();out.hidden=els['#b-start-x'].hidden;out.text=els['#s-start'].textContent;out.back=await go();""")
        self.assertEqual(r, {"shown": False, "fixed": [25, 121.5], "hidden": True, "text": "最近設定的位置", "back": [None, None]})


class Outline(HTMLParser):
    """把 index.html 的靜態部分讀成元素清單：每個元素有標籤、屬性、裡面的文字、包著它的元素"""
    VOID = {"meta", "link", "input", "br", "img"}

    def __init__(self, html):
        super().__init__()
        self.all, self.open = [], []
        self.feed(html[:html.rindex("<script>")])

    def handle_starttag(self, tag, attrs):
        e = {"tag": tag, "a": dict(attrs), "text": "", "in": list(self.open)}
        self.all.append(e)
        if tag not in self.VOID:
            self.open.append(e)

    def handle_endtag(self, tag):
        while self.open and self.open.pop()["tag"] != tag:
            pass

    def handle_data(self, data):
        for e in self.open:
            e["text"] += data


class AccessibleMarkupTest(unittest.TestCase):
    """螢幕報讀和鍵盤使用者：每個控制項要有名字，狀態變化要念得出來，字要看得清楚"""

    @classmethod
    def setUpClass(cls):
        cls.html = (Path(app.__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
        cls.els = Outline(cls.html).all
        cls.id = {e["a"]["id"]: e for e in cls.els if "id" in e["a"]}

    def test_ids_are_unique(self):
        ids = [e["a"]["id"] for e in self.els if "id" in e["a"]]
        self.assertEqual(sorted(ids), sorted(set(ids)))

    def test_every_control_has_a_name(self):
        """placeholder 一打字就不見，不算名字；只有「⭐」「▲」的按鈕，念出來聽不懂"""
        labelled = {e["a"].get("for") for e in self.els if e["tag"] == "label"}
        for e in self.els:
            if e["tag"] not in ("button", "input", "select"):
                continue
            with self.subTest(e["a"]):
                words = re.sub(r"[^\w]", "", e["text"]) if e["tag"] == "button" else ""
                wrapped = any(p["tag"] == "label" and p["text"].strip() for p in e["in"])
                self.assertTrue(e["a"].get("aria-label") or words or wrapped or e["a"].get("id") in labelled)

    def test_messages_are_announced(self):
        for i, role in (("toast", "status"), ("hint", "status"), ("err", "alert"), ("bm-warn", "status")):
            with self.subTest(i):
                self.assertEqual(self.id[i]["a"].get("role"), role)
        bar = self.id["route-prog"]["a"]
        self.assertEqual((bar["role"], bar["aria-valuemin"], bar["aria-valuemax"]), ("progressbar", "0", "100"))
        self.assertTrue(bar["aria-label"])

    def test_text_contrast(self):
        """WCAG AA：4.5。面板是半透明的，底下是白色地圖時最難讀"""
        var = dict(re.findall(r"--(\w+):(#[0-9a-f]+)", self.html))

        def rgb(h):
            return [int(h[i:i + 2], 16) for i in (1, 3, 5)]

        def lum(c):
            v = [x / 255 for x in c]
            v = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
            return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]

        def contrast(a, b):
            hi, lo = sorted((lum(a), lum(b)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)
        alpha = int(var["panel"][7:9], 16) / 255
        panel = [round(x * alpha + 255 * (1 - alpha)) for x in rgb(var["panel"])]
        white = [255] * 3
        for name, fg, bg in (("說明文字", rgb(var["dim"]), panel), ("內文", rgb(var["txt"]), panel), ("連結鈕", rgb(var["link"]), panel),
                             ("按鈕", white, rgb(var["btn"])), ("失敗的步驟", white, rgb(var["bad"]))):
            with self.subTest(name):
                self.assertGreaterEqual(contrast(fg, bg), 4.5)

    def test_motion_can_be_turned_off(self):
        self.assertIn("prefers-reduced-motion", self.html)


class KeyboardTest(PageCase):
    def test_bookmarks_and_results_are_real_buttons(self):
        """書籤、最近使用、搜尋結果原本是 span／div：Tab 跳不到、按 Enter 沒反應，只有滑鼠能用"""
        r = self.page("""
  document.createElement=t=>{const e=any();e.tag=t;e.setAttribute=(k,v)=>{e[k]=v;};made.push(e);return e;};
  reply=p=>p==='/api/bookmarks'?{bookmarks:[{name:'家',lat:1,lon:2}],recents:[]}:p.startsWith('/api/search')?{ok:true,results:[{name:'東京',lat:35,lon:139}]}:undefined;
  made.length=0;await pg.loadBM();const [nm,x]=made.filter(e=>e.tag==='button');out.nm=nm&&nm.textContent;out.x=x&&x['aria-label'];
  sent.length=0;await nm.onclick();out.toast=els['#toast'].textContent;await x.onclick();out.sent=sent.map(s=>s.p);await tick();
  els['#q'].value='東京';made.length=0;await pg.doSearch();const b=made.filter(e=>e.tag==='button');out.res=b.length;b[0].onclick();out.p=pg.getPicked();""")
        self.assertEqual(r["nm"], "📍 家")
        self.assertIn("刪除", r["x"])
        self.assertIn("家", r["x"])
        self.assertEqual(r["sent"], ["/api/set", "/api/bookmarks/del"])
        self.assertEqual(r["toast"], "已送出：家")
        self.assertEqual((r["res"], r["p"]), (1, [35, 139]))

    def test_focus_stays_on_the_chip_after_the_list_is_redrawn(self):
        """按完書籤清單會重畫：焦點原本就跟著舊的那顆不見，用鍵盤的人被丟回頁首"""
        r = self.page("""
  let got=[];document.createElement=t=>{const e=any();e.focus=()=>got.push(e.textContent);return e;};
  reply=p=>p==='/api/bookmarks'?{bookmarks:[{name:'公司',lat:1,lon:2},{name:'家',lat:3,lon:4}],recents:[]}:undefined;
  document.querySelector('#rc').contains=()=>false;document.querySelector('#bm').contains=()=>true;
  document.activeElement={tagName:'BUTTON',textContent:'📍 家'};await pg.loadBM();out.a=got.slice();
  got=[];els['#bm'].contains=()=>false;await pg.loadBM();out.b=got;""")
        self.assertEqual(r, {"a": ["📍 家"], "b": []})

    def test_speed_buttons_say_which_one_is_on(self):
        r = self.page("""
  const bs=['walk','bike','drive'].map(m=>{const e=any();e.dataset={m};e.setAttribute=(k,v)=>{e[k]=v;};return e;});
  document.querySelectorAll=s=>s==='#speed button'?bs:[];run(document,map0,fetch,()=>0,()=>0,()=>0,()=>'家',any());
  bs[2].onclick();out.p=bs.map(b=>String(b['aria-pressed']));""")
        self.assertEqual(r["p"], ["false", "false", "true"])

    def test_unchanged_hint_is_not_written_again(self):
        """每 4 秒問一次狀態：內容沒變也重寫的話，螢幕報讀會一直重念同一句"""
        r = self.page("""
  let text='',n=0;Object.defineProperty(document.querySelector('#hint'),'textContent',{get:()=>text,set:v=>{text=v;n++;}});
  await pg.refresh();await pg.refresh();await pg.refresh();out.r=[n,text];""")
        self.assertEqual(r["r"][0], 1)
        self.assertIn("可以設定位置", r["r"][1])

    def test_progress_is_exposed(self):
        r = self.page("""
  let now=null;document.querySelector('#route-prog').setAttribute=(k,v)=>{if(k==='aria-valuenow')now=v;};
  reply=p=>p==='/api/route'?route:undefined;pg.pick(25.1,121.6,'x');await els['#b-go'].onclick();out.now=now;""")
        self.assertEqual(r["now"], 0)


class WhereIsThePhoneTest(StateTest):
    """status 的 position：現在手機應該在哪裡。last 在路線一開始就是終點，不能拿來畫"""

    def test_position_follows_the_route(self):
        path = [(25 + i / 1000, 121.5) for i in range(11)]
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        app._last.update(lat=path[-1][0], lon=path[-1][1])
        app._sim.update(proc=FakeProc(), started=time.monotonic() - 4.5, duration=10, path=path)
        s = app.status()
        self.assertEqual(s["position"], {"lat": path[4][0], "lon": 121.5})
        self.assertEqual(s["last"]["lat"], path[-1][0])

    def test_fixed_position_and_nothing_sent_yet(self):
        self.assertIsNone(app.status()["position"])
        app._last.update(lat=1.5, lon=2.5)
        self.assertEqual(app.status()["position"], {"lat": 1.5, "lon": 2.5})


class WhereIsThePhonePageTest(PageCase):
    """重新整理或開第二個分頁：地圖停在台北 101，搖桿說「先選一個點」，看不出手機被放在哪裡"""

    def test_reload_while_simulating_selects_the_current_position(self):
        r = self.page("""
  const at={lat:35.1,lon:139.2},go=async(st,lat='')=>{els['#lat'].value=lat;els['#lon'].value='';sent.length=0;
    reply=p=>p==='/api/status'?{...ST,...st}:undefined;const p2=run(document,any(),fetch,()=>0,()=>0,()=>0,()=>'家',any());await tick();return p2;};
  document.querySelector('#lat');document.querySelector('#lon');
  let p=await go({position:at,last:at});out.sim=p.getPicked();p.nudge(1,0);await tick();out.nudged=sent.filter(x=>x.p==='/api/set').length;out.start=sent[0]&&Math.abs(sent[0].body.lat-35.1)<0.001;
  p=await go({position:at,last:at},'25');out.typing=p.getPicked();
  p=await go({position:at,last:at,simulating:false});out.off=p.getPicked();
  p=await go({position:null});out.none=p.getPicked();
  p=await go({position:at,last:at,route_duration:9,route_elapsed:9});out.arrived=p.getPicked();""")
        self.assertEqual(r.pop("arrived"), [35.1, 139.2])  # 別的分頁開始的路線已經走完，停在終點
        self.assertEqual(r, {"sim": [35.1, 139.2], "nudged": 1, "start": True, "typing": None, "off": None, "none": None})

    def test_taken_over_route_shows_a_moving_dot(self):
        r = self.page("""
  const dots=[],m=any();m.circleMarker=ll=>{const o={at:ll,addTo:()=>o,setLatLng:p=>{o.at=p;return o;},remove(){o.gone=true;}};dots.push(o);return o;};
  let i=0;reply=p=>p==='/api/status'?{...ST,route_duration:100,route_elapsed:10+i,position:{lat:25+i,lon:121.5}}:undefined;
  const p2=run(document,m,fetch,()=>0,()=>0,()=>0,()=>'家',any());await tick();out.first=dots.map(d=>d.at);out.picked=p2.getPicked();
  i=2;await p2.refresh();out.moved=dots.map(d=>d.at);""")
        self.assertEqual(r, {"first": [[25, 121.5]], "picked": None, "moved": [[27, 121.5]]})

    def test_route_started_here_keeps_its_own_smooth_dot(self):
        r = self.page("""
  const dots=[],m=any();m.circleMarker=ll=>{const o={n:0,addTo:()=>o,setLatLng(){o.n++;return o;},remove(){}};dots.push(o);return o;};
  reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000,route_elapsed:0,position:{lat:25,lon:121.5}}:undefined;
  const p2=run(document,m,fetch,()=>0,()=>0,()=>0,()=>'家',any());p2.pick(25.1,121.6,'x');await els['#b-go'].onclick();await tick();await p2.refresh();out.r=dots.map(d=>d.n);""")
        self.assertEqual(r["r"], [0])


if __name__ == "__main__":
    unittest.main()
