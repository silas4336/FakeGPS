"""2026-12-28 第十一輪：偵測失敗的原因、沒連線時的路線、使用者目錄、瀏覽器中途斷線、中文輸入法、地圖連結、操作回饋、鍵盤與螢幕報讀。
只用標準庫、不接手機、不連網；子程序都是假物件。執行：cd crossplatform && py -m unittest test_r11_edges -v"""
import json
import time
import unittest
from unittest import mock

import app
from test_r6_edges import StateTest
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


if __name__ == "__main__":
    unittest.main()
