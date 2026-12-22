"""2026-12-22 第八輪：點擊劫持、關閉競態、子程序樹、清除不佔鎖、斷線後的狀態、網頁顯示與實際不一致。
只用標準庫、不接手機、不連網；子程序都是假的 pymobiledevice3 或無害的 python -c。
執行：cd crossplatform && py -m unittest test_r8_burn -v"""
import http.client
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import app
from test_r6_edges import StateTest


class HttpTest(StateTest):
    """在隨機 port 開真的伺服器"""

    def setUp(self):
        super().setUp()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        p = mock.patch.object(app, "detect_devices", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def get(self, path, headers=None, method="GET", body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        self.addCleanup(c.close)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r.status, r.headers, r.read().decode("utf-8")


class EmbedTest(HttpTest):
    def test_page_cannot_be_embedded(self):
        for dest in ("iframe", "frame", "embed", "object", "fencedframe", "IFRAME"):
            with self.subTest(dest=dest):
                st, h, body = self.get("/", {"Sec-Fetch-Dest": dest, "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})
                self.assertEqual(st, 403)
                self.assertEqual(h["X-Frame-Options"], "DENY")
                self.assertEqual(h["Content-Security-Policy"], "frame-ancestors 'none'")
                self.assertNotIn("<html", body)

    def test_every_response_forbids_framing(self):
        for path in ("/", "/api/status", "/nope"):
            with self.subTest(path=path):
                _, h, _ = self.get(path)
                self.assertEqual(h["X-Frame-Options"], "DENY")
                self.assertEqual(h["Content-Security-Policy"], "frame-ancestors 'none'")

    def test_normal_page_open_still_works(self):
        # 直接輸入網址（none）和從別的網頁點連結過來（cross-site、整頁）都要能開
        for site in ("none", "cross-site"):
            with self.subTest(site=site):
                st, _, body = self.get("/", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": site, "Sec-Fetch-Mode": "navigate"})
                self.assertEqual(st, 200)
                self.assertIn("<html", body)

    def test_other_sites_cannot_trigger_api_get(self):
        with mock.patch.object(app, "geocode", return_value=[]) as geo:
            for site in ("cross-site", "same-site", "none", "", "bogus"):  # 僅允許 same-origin 或未帶標頭
                for path in ("/api/search?q=abc", "/api/status"):
                    with self.subTest(site=site, path=path):
                        st, _, _ = self.get(path, {"Sec-Fetch-Site": site, "Sec-Fetch-Dest": "image"})
                        self.assertEqual(st, 403)
            geo.assert_not_called()
            for h in ({"Sec-Fetch-Site": "same-origin"}, {}):  # 自己的頁面、curl
                self.assertEqual(self.get("/api/search?q=abc", h)[0], 200)

    def test_duplicate_sec_fetch_headers_rejected(self):
        import socket
        for hdr in ("Sec-Fetch-Dest: document\r\nSec-Fetch-Dest: iframe",
                    "Sec-Fetch-Site: same-origin\r\nSec-Fetch-Site: cross-site"):
            with self.subTest(hdr=hdr), socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=10) as s:
                req = (f"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:{self.srv.server_port}\r\n"
                       f"{hdr}\r\nConnection: close\r\n\r\n").encode("ascii")
                s.sendall(req)
                resp = s.recv(4096)
                self.assertTrue(resp.startswith(b"HTTP/1.0 403"), resp[:60])


if __name__ == "__main__":
    unittest.main()
