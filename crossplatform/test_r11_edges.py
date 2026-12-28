"""2026-12-28 第十一輪：偵測失敗的原因、沒連線時的路線、使用者目錄、瀏覽器中途斷線、中文輸入法、地圖連結、操作回饋、鍵盤與螢幕報讀。
只用標準庫、不接手機、不連網；子程序都是假物件。執行：cd crossplatform && py -m unittest test_r11_edges -v"""
import json
import select
import socket
import threading
import time
import unittest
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


if __name__ == "__main__":
    unittest.main()
