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


if __name__ == "__main__":
    unittest.main()
