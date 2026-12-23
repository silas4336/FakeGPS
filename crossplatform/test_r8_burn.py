"""2026-12-22 第八輪：點擊劫持、關閉競態、子程序樹、清除不佔鎖、斷線後的狀態、網頁顯示與實際不一致。
只用標準庫、不接手機、不連網；子程序都是假的 pymobiledevice3 或無害的 python -c。
執行：cd crossplatform && py -m unittest test_r8_burn -v"""
import ctypes
import http.client
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import app
from test_r6_edges import FakeProc, StateTest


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


def _win_pid_alive(pid):
    """回傳 Windows 上某個 PID 是否仍在執行中（不依賴外部工具）。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.GetExitCodeProcess.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_uint32(0)
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _wait_pid_gone(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _win_pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _win_pid_alive(pid)


# 模擬 PyInstaller --onefile：parent（bootloader）開一個長駐的孫程序（真正 python），把孫程序 PID 印出／寫檔
GRANDCHILD_SPAWNER = (
    "import subprocess, sys, time; "
    "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
    "open(sys.argv[1], 'w').write(str(gc.pid)) if len(sys.argv) > 1 else print(gc.pid, flush=True); "
    "time.sleep(60)"
)


class ProcessTreeTest(StateTest):
    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object / taskkill 程序樹測試")
    def test_kill_tree_with_job_kills_grandchild(self):
        pid_file = self.tmp / "gc1.pid"
        p = subprocess.Popen([sys.executable, "-c", GRANDCHILD_SPAWNER, str(pid_file)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(app._kill_tree, p)
        self.assertTrue(app._attach_job(p))
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text().strip():
            self.assertLess(time.monotonic(), deadline, "孫程序沒啟動")
            time.sleep(0.05)
        gc_pid = int(pid_file.read_text().strip())
        self.assertTrue(_win_pid_alive(gc_pid))
        app._kill_tree(p)
        self.assertIsNotNone(p.poll())
        self.assertTrue(_wait_pid_gone(gc_pid), f"孫程序 {gc_pid} 成了孤兒")

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object / taskkill 程序樹測試")
    def test_kill_tree_fallback_taskkill_kills_grandchild(self):
        pid_file = self.tmp / "gc2.pid"
        p = subprocess.Popen([sys.executable, "-c", GRANDCHILD_SPAWNER, str(pid_file)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(app._kill_tree, p)
        # 故意不呼叫 _attach_job：模擬 AssignProcessToJobObject 失敗時的 taskkill /T /F 降級路徑
        deadline = time.monotonic() + 10
        while not pid_file.exists() or not pid_file.read_text().strip():
            self.assertLess(time.monotonic(), deadline, "孫程序沒啟動")
            time.sleep(0.05)
        gc_pid = int(pid_file.read_text().strip())
        self.assertTrue(_win_pid_alive(gc_pid))
        app._kill_tree(p)
        self.assertIsNotNone(p.poll())
        self.assertTrue(_wait_pid_gone(gc_pid), f"taskkill 降級後孫程序 {gc_pid} 仍是孤兒")

    @unittest.skipUnless(sys.platform == "win32", "Windows Job Object 關主程序時自動收樹")
    def test_job_object_kills_tree_when_host_exits_abruptly(self):
        # 啟動中繼主程序：它把 child(+grandchild) 綁進 app._attach_job 後直接 os._exit(0)
        pids_file = self.tmp / "pids.txt"
        gc_file = self.tmp / "gc3.pid"
        host_code = (
            "import os, subprocess, sys, time\n"
            f"sys.path.insert(0, {str(Path(app.__file__).resolve().parent)!r})\n"
            "import app\n"
            f"p = subprocess.Popen([sys.executable, '-c', {GRANDCHILD_SPAWNER!r}, {str(gc_file)!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "if not app._attach_job(p): raise SystemExit(2)\n"
            "deadline = time.monotonic() + 10\n"
            f"while not os.path.exists({str(gc_file)!r}) or not open({str(gc_file)!r}).read().strip():\n"
            "    if time.monotonic() >= deadline: raise SystemExit(3)\n"
            "    time.sleep(0.05)\n"
            f"open({str(pids_file)!r}, 'w').write(f'{{p.pid}},' + open({str(gc_file)!r}).read().strip())\n"
            "os._exit(0)\n"
        )
        host = subprocess.run([sys.executable, "-c", host_code], capture_output=True, text=True, timeout=20)
        self.assertEqual(host.returncode, 0, host.stderr)
        c_pid, gc_pid = [int(x) for x in pids_file.read_text().strip().split(",")]
        self.assertTrue(_wait_pid_gone(c_pid), f"主程序結束後子程序 {c_pid} 還活著")
        self.assertTrue(_wait_pid_gone(gc_pid), f"主程序結束後孫程序 {gc_pid} 還活著")

    @unittest.skipUnless(sys.platform == "win32", "Windows run() 逾時收程序樹")
    def test_run_timeout_kills_grandchild(self):
        pid_file = self.tmp / "gc4.pid"
        with mock.patch.object(app, "PMD3", [sys.executable, "-c", GRANDCHILD_SPAWNER]):
            rc, _, err = app.run([str(pid_file)], timeout=1.5)
        self.assertNotEqual(rc, 0)
        self.assertIn("timed out", err)
        self.assertTrue(pid_file.exists() and pid_file.read_text().strip(), "孫程序沒來得及啟動")
        gc_pid = int(pid_file.read_text().strip())
        self.assertTrue(_wait_pid_gone(gc_pid), f"run() 逾時後孫程序 {gc_pid} 成了孤兒")

    def test_kill_tree_handles_fake_proc(self):
        fp = FakeProc()
        self.assertFalse(app._attach_job(fp))
        app._kill_tree(fp)
        self.assertIsNotNone(fp.poll())


class StatusAndGetErrorTest(HttpTest):
    def test_status_snapshot_survives_sim_cleared_mid_call(self):
        # 模擬舊版競態：proc_alive 剛判斷完活著，另一執行緒把 _sim["started"] 清成 None
        fp = FakeProc()
        app._sim.update(proc=fp, err=None, started=time.monotonic() - 5, duration=60, path=[(25.0, 121.5)])
        real_alive = app.proc_alive

        def clear_on_check(p):
            ok = real_alive(p)
            if p is fp:
                app._sim.update(proc=None, started=None, duration=None, path=None)
            return ok

        with mock.patch.object(app, "proc_alive", side_effect=clear_on_check):
            st = app.status()
        self.assertTrue(st["simulating"])
        self.assertIsInstance(st["route_elapsed"], int)
        self.assertEqual(st["route_duration"], 60)

    def test_status_concurrent_with_stop_sim_never_raises(self):
        stop = threading.Event()
        errors = []

        def toggle():
            while not stop.is_set():
                app._sim.update(proc=FakeProc(), err=None, started=time.monotonic() - 2, duration=30, path=[(25.0, 121.5)])
                app._sim.update(proc=None, err=None, started=None, duration=None, path=None)

        def poll():
            for _ in range(400):
                try:
                    st = app.status()
                    if not st["simulating"]:
                        self.assertIsNone(st["route_elapsed"])
                        self.assertIsNone(st["route_duration"])
                except Exception as e:
                    errors.append(e)

        t1 = threading.Thread(target=toggle)
        t2 = threading.Thread(target=poll)
        t1.start()
        t2.start()
        t2.join(10)
        stop.set()
        t1.join(5)
        self.assertEqual(errors, [])

    def test_do_get_internal_error_returns_500_json_without_dropping(self):
        import contextlib
        import io
        import json
        buf = io.StringIO()
        with mock.patch.object(app, "status", side_effect=RuntimeError("secret boom")), \
                contextlib.redirect_stderr(buf):
            st, h, body = self.get("/api/status")
        self.assertEqual(st, 500)
        self.assertEqual(h["X-Frame-Options"], "DENY")
        data = json.loads(body)
        self.assertEqual(data, {"ok": False, "error": "internal server error"})
        self.assertNotIn("secret boom", body)
        self.assertIn("RuntimeError: secret boom", buf.getvalue())


class ClearLockTest(StateTest):
    def test_clear_and_shutdown_do_not_hold_sim_lock_during_run(self):
        for fn_name in ("clear_location", "shutdown"):
            with self.subTest(fn=fn_name):
                app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)
                started, release = threading.Event(), threading.Event()
                seen_timeout = []

                def slow_run(args, timeout=90, on_start=None):
                    seen_timeout.append(timeout)
                    started.set()
                    release.wait(5)
                    return 0, "", ""

                res = {}
                with mock.patch.object(app, "run", side_effect=slow_run):
                    t = threading.Thread(target=lambda: res.update(r=getattr(app, fn_name)()))
                    t.start()
                    self.assertTrue(started.wait(5))
                    # 另一執行緒此時應可立即取得 _sim_lock（不能被阻塞）
                    got = app._sim_lock.acquire(blocking=False)
                    if got:
                        app._sim_lock.release()
                    release.set()
                    t.join(5)
                self.assertTrue(got, f"{fn_name} 執行 run() 期間仍佔著 _sim_lock")
                self.assertEqual(seen_timeout, [app.CLEAR_TIMEOUT])
                self.assertEqual(res["r"], {"ok": True})

    def test_clear_superseded_by_concurrent_operation(self):
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)

        def during_clear(args, timeout=90, on_start=None):
            app.bump_route_gen()  # 模擬清除期間使用者又送了 /api/set 或 /api/route
            return 0, "", ""

        with mock.patch.object(app, "run", side_effect=during_clear):
            r = app.clear_location()
        self.assertFalse(r["ok"])
        self.assertTrue(r.get("superseded"))


class ShutdownRaceTest(StateTest):
    def test_shutdown_between_popen_and_tunnel_update_kills_orphan(self):
        # 重現 F5 競態：Popen 剛建立完子程序、尚未寫進 _tunnel["proc"] 前，shutdown() 執行完畢
        spawned = []
        real_popen = app._POPEN_CLS

        def popen_with_shutdown(*a, **kw):
            p = real_popen(*a, **kw)
            if "start-tunnel" in a[0]:
                spawned.append(p)
                app.shutdown()  # 剛好落在 Popen 與 _tunnel.update 之間
            return p

        with mock.patch.object(app.subprocess, "Popen", side_effect=popen_with_shutdown):
            r = app.start_tunnel()
        self.assertFalse(r["ok"])
        self.assertIn("關閉", r["error"])
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "Popen 與 update 之間發生 shutdown 時留下了孤兒 tunnel")
        self.assertIsNone(app._tunnel["proc"])

    def test_start_tunnel_rejected_while_closing_is_set(self):
        app._closing.set()
        self.addCleanup(app._closing.clear)
        with mock.patch.object(app.subprocess, "Popen") as po:
            r = app.start_tunnel()
        self.assertFalse(r["ok"])
        self.assertIn("關閉", r["error"])
        po.assert_not_called()

    def test_shutdown_during_detect_prevents_tunnel_spawn(self):
        def detect_then_shutdown():
            app.shutdown()
            return [{"udid": "U1", "name": "iPhone", "version": "18"}]

        with mock.patch.object(app, "detect_devices", side_effect=detect_then_shutdown), \
                mock.patch.object(app.subprocess, "Popen") as po:
            r = app.start_tunnel()
        self.assertFalse(r["ok"])
        self.assertIn("關閉", r["error"])
        po.assert_not_called()


class DetectErrorTest(StateTest):
    def test_detect_devices_missing_pmd3_surfaces_hint_and_detail(self):
        with mock.patch.object(app, "run", return_value=(1, "", "ModuleNotFoundError: No module named 'pymobiledevice3'")):
            r = app.start_tunnel()
        self.assertFalse(r["ok"])
        self.assertEqual(r["step"], "detect")
        self.assertIn("找不到 pymobiledevice3", r["error"])
        self.assertIn("No module named 'pymobiledevice3'", r["detail"])

    def test_detect_devices_invalid_json_records_detail(self):
        with mock.patch.object(app, "run", return_value=(0, "not-json", "")):
            r = app.start_tunnel()
        self.assertFalse(r["ok"])
        self.assertEqual(r["step"], "detect")
        self.assertIn("解析失敗", r["detail"])


class ErrorVisibilityTest(HttpTest):
    def test_geocode_all_fail_returns_error_on_api_search(self):
        import json
        with mock.patch.object(app, "_curl_json", side_effect=RuntimeError("429 Too Many Requests")):
            st, _, body = self.get("/api/search?q=taipei")
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertFalse(d["ok"])
        self.assertEqual(d["results"], [])
        self.assertIn("429 Too Many Requests", d["error"])

    def test_geocode_partial_success_empty_is_not_error(self):
        import json
        # Photon 失敗、Nominatim 成功但無結果 → 正常空陣列，不報錯
        with mock.patch.object(app, "_curl_json", side_effect=[RuntimeError("down"), []]):
            st, _, body = self.get("/api/search?q=nowhere12345")
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        self.assertEqual(d["results"], [])

    def test_route_straight_fallback_flag_and_frontend_hint(self):
        import json
        import shutil
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)
        with mock.patch.object(app, "_curl_json", side_effect=RuntimeError("offline")), \
                mock.patch.object(app, "_spawn_sim", side_effect=lambda cmd: app._sim.update(proc=FakeProc())):
            st, _, body = self.get(
                "/api/route",
                headers={"Origin": f"http://127.0.0.1:{self.srv.server_port}", "Content-Type": "application/json"},
                method="POST",
                body=json.dumps({"slat": 25.0, "slon": 121.5, "elat": 25.001, "elon": 121.5}).encode(),
            )
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        self.assertEqual(d.get("fallback"), "straight")

        # 同步驗證前端 index.html 在收到 fallback:'straight' 時會在 route-meta 與 toast 顯示直線提示
        if shutil.which("node"):
            js = r"""
const fs=require('fs'),html=fs.readFileSync(process.argv[1],'utf8');
const src=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
const any=()=>new Proxy(function(){},{get:(t,k)=>k===Symbol.toPrimitive?()=>'1':k===Symbol.iterator?undefined:k in t?t[k]:(t[k]=any()),apply:()=>any(),set:(t,k,v)=>{t[k]=v;return true;}});
const els={},document={querySelector:s=>els[s]??=any(),querySelectorAll:()=>[],createElement:any,addEventListener(){},activeElement:any()};
const fetch=async(p)=>({json:async()=>p==='/api/route'?{ok:true,path:[[25,121.5],[25.001,121.5]],distance_m:111,duration_s:80,truncated:false,fallback:'straight'}:{bookmarks:[],recents:[]}});
const run=new Function('document','L','fetch','setInterval','setTimeout','clearTimeout','prompt','Option',src+';return {pick};');
(async()=>{
  const pg=run(document,any(),fetch,()=>0,()=>0,()=>0,()=>'',any());
  pg.pick(25.001,121.5,'終點');
  await els['#b-go'].onclick();
  console.log(JSON.stringify({meta:els['#route-meta'].textContent,toast:els['#toast'].textContent}));
  process.exit(0);
})().catch(e=>{console.error(e);process.exit(1);});
"""
            p = subprocess.run(["node", "-e", js, str(Path(app.__file__).resolve().parent / "index.html")],
                               capture_output=True, encoding="utf-8", timeout=20)
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertIn("改走直線", out["meta"])
            self.assertIn("改走直線", out["toast"])

    def test_do_post_distinguishes_value_error_400_and_internal_error_500(self):
        import contextlib
        import io
        import json
        origin = {"Origin": f"http://127.0.0.1:{self.srv.server_port}", "Content-Type": "application/json"}
        st, _, body = self.get("/api/set", origin, method="POST", body=b'{"lat":"bad","lon":0}')
        self.assertEqual(st, 400)
        self.assertFalse(json.loads(body)["ok"])

        buf = io.StringIO()
        with mock.patch.object(app, "start_tunnel", side_effect=KeyError("broken_key")), \
                contextlib.redirect_stderr(buf):
            st, _, body = self.get("/api/start", origin, method="POST", body=b"{}")
        self.assertEqual(st, 500)
        self.assertFalse(json.loads(body)["ok"])
        self.assertIn("KeyError", buf.getvalue())

    def test_wait_for_rsd_pump_exception_does_not_wait_full_timeout(self):
        class BrokenStdout:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                raise OSError("pipe broken")

        fake = mock.Mock(stdout=BrokenStdout())
        t0 = time.monotonic()
        rsd, lines, why = app.wait_for_rsd(fake, timeout=10)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertEqual((rsd, lines, why), (None, [], "exited"))


class RouteGpxOrderTest(StateTest):
    def test_play_route_stops_old_sim_before_writing_gpx(self):
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)
        old_proc = FakeProc()
        app._sim.update(proc=old_proc, err=None, started=time.monotonic(), duration=10, path=[(25.0, 121.5)])
        events = []
        real_stop = app.stop_sim
        real_write = app._write_text_atomic

        def spy_stop():
            events.append("stop")
            return real_stop()

        def spy_write(path, text):
            events.append(("write", old_proc.poll() is not None))
            return real_write(path, text)

        with mock.patch.object(app, "stop_sim", side_effect=spy_stop), \
                mock.patch.object(app, "_write_text_atomic", side_effect=spy_write), \
                mock.patch.object(app, "_spawn_sim", side_effect=lambda cmd: (events.append("spawn"), app._sim.update(proc=FakeProc()))):
            r = app.play_route([(25.0, 121.5), (25.001, 121.5)], 1.4)
        self.assertTrue(r["ok"])
        self.assertEqual(events, ["stop", ("write", True), "spawn"])
        self.assertEqual(list(app.ROUTE_GPX.parent.glob("*.tmp")), [])

    @unittest.skipUnless(sys.platform == "win32", "Windows 檔案佔用下先停舊 play 再寫 GPX")
    def test_play_route_overwrites_gpx_held_open_by_old_sim_process(self):
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)
        app.ROUTE_GPX.write_text("old", encoding="utf-8")
        # 啟動真實子程序開著 route.gpx（Windows 上未結束前 os.replace 會 PermissionError）
        ready = self.tmp / "held.ready"
        holder = subprocess.Popen(
            [sys.executable, "-c",
             f"import time; f = open({str(app.ROUTE_GPX)!r}, 'rb'); "
             f"open({str(ready)!r}, 'w').write('1'); time.sleep(60)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(app._kill_tree, holder)
        app._attach_job(holder)
        deadline = time.monotonic() + 10
        while not ready.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        app._sim.update(proc=holder, err=None, started=time.monotonic(), duration=10, path=[(25.0, 121.5)])
        with mock.patch.object(app, "_spawn_sim", side_effect=lambda cmd: app._sim.update(proc=FakeProc())):
            r = app.play_route([(25.0, 121.5), (25.001, 121.5)], 1.4)
        self.assertTrue(r["ok"])
        self.assertIsNotNone(holder.poll())
        self.assertIn("<gpx", app.ROUTE_GPX.read_text(encoding="utf-8"))

    def test_empty_route_does_not_stop_existing_sim(self):
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)
        old_proc = FakeProc()
        app._sim.update(proc=old_proc, err=None, started=time.monotonic(), duration=10, path=[(25.0, 121.5)])
        with self.assertRaises(ValueError):
            app.play_route([], 1.4)
        self.assertIsNone(old_proc.poll())


class DeepAuditTest(HttpTest):
    def test_spawn_sim_closes_tempfile_on_popen_error(self):
        opened = []
        real_tmp = app.tempfile.TemporaryFile

        def spy_tmp(*a, **kw):
            f = real_tmp(*a, **kw)
            opened.append(f)
            return f

        with mock.patch.object(app.tempfile, "TemporaryFile", side_effect=spy_tmp), \
                mock.patch.object(app.subprocess, "Popen", side_effect=FileNotFoundError("no binary")):
            with self.assertRaises(FileNotFoundError):
                app._spawn_sim(["nonexistent"])
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)

    def test_set_location_failure_closes_err_file_and_clears_sim(self):
        app._tunnel.update(proc=FakeProc(), host="fd00::1", port="51234", mounted=True)
        err_file = app.tempfile.TemporaryFile()
        err_file.write(b"ConnectionResetError\n")
        dead = FakeProc()
        dead.returncode = 1

        def fake_spawn(cmd):
            app._sim["proc"], app._sim["err"] = dead, err_file
            return dead

        with mock.patch.object(app, "_spawn_sim", side_effect=fake_spawn), \
                mock.patch.object(app.time, "sleep"):
            r = app.set_location(25.0, 121.5)
        self.assertFalse(r["ok"])
        self.assertIn("ConnectionResetError", r["detail"])
        self.assertTrue(err_file.closed)
        self.assertIsNone(app._sim["proc"])
        self.assertIsNone(app._sim["err"])

    def test_select_device_rejects_empty_or_non_str_udid(self):
        app._dev["list"] = [{"udid": None, "name": "broken", "version": "18"},
                            {"udid": "U1", "name": "ok", "version": "18"}]
        for bad in (None, "", 123, ["U1"]):
            with self.subTest(bad=bad):
                self.assertFalse(app.select_device(bad)["ok"])
        self.assertTrue(app.select_device("U1")["ok"])

    def test_geocode_filters_invalid_coords_and_caps_query_len(self):
        photon_resp = {"features": [
            {"geometry": {"coordinates": [float("nan"), 25.0]}, "properties": {"name": "bad1"}},
            {"geometry": {"coordinates": [200.0, 25.0]}, "properties": {"name": "bad2"}},
            {"geometry": {"coordinates": [121.5645, 25.0338]}, "properties": {"name": "101"}},
        ]}
        with mock.patch.object(app, "_curl_json", return_value=photon_resp):
            res = app.geocode("101")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["name"], "101")

        seen_q = []
        with mock.patch.object(app, "geocode", side_effect=lambda q: (seen_q.append(q), [])[1]):
            st, h, _ = self.get("/api/search?q=" + "a" * 500)
        self.assertEqual(st, 200)
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertEqual(len(seen_q[0]), 200)

    def test_gpx_points_rejects_nan_or_invalid_speed_interval(self):
        route = [(25.0, 121.5), (25.001, 121.5)]
        for mps, iv in ((float("nan"), 1.0), (float("inf"), 1.0), (-1.0, 1.0), (1.4, 0.0), (1.4, -1.0), (1.4, float("nan"))):
            with self.subTest(mps=mps, iv=iv), self.assertRaises(ValueError):
                app.gpx_points(route, mps, iv)

    def test_frontend_nudge_bounds_toast_timer_and_500_resilience(self):
        import json
        import shutil
        if not shutil.which("node"):
            self.skipTest("需要 node")
        js = r"""
const fs=require('fs'),html=fs.readFileSync(process.argv[1],'utf8');
const src=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
const any=()=>new Proxy(function(){},{get:(t,k)=>k===Symbol.toPrimitive?()=>'1':k===Symbol.iterator?undefined:k in t?t[k]:(t[k]=any()),apply:()=>any(),set:(t,k,v)=>{t[k]=v;return true;}});
const els={},document={querySelector:s=>els[s]??=any(),querySelectorAll:()=>[],createElement:any,addEventListener(){},activeElement:any()};
let cleared=0,tid=1;
const setTimeout_=()=>++tid, clearTimeout_=id=>{if(id)cleared++;};
let mode='ok';
const fetch=async(p)=>({json:async()=>{
  if(mode==='500')return {ok:false,error:'internal server error'};
  if(p==='/api/settings')return {restore_on_exit:true};
  if(p==='/api/bookmarks')return {bookmarks:[],recents:[]};
  return {os:'Windows',device_connected:false,devices:[],tunnel_up:false,simulating:false};
}});
const run=new Function('document','L','fetch','setInterval','setTimeout','clearTimeout','prompt','Option',
  src+';return {pick,nudge,toast,refresh,loadBM,loadSettings};');
(async()=>{
  const pg=run(document,any(),fetch,()=>0,setTimeout_,clearTimeout_,()=>'',any());
  els['#restore-exit'].checked=true;
  // 1. 極點與跨換日線 nudge 不得溢位或 NaN
  document.querySelector('#nudge-m').value='999999';
  pg.pick(90, 179.9999, 'pole');
  pg.nudge(1, 1);
  const lat1=parseFloat(els['#lat'].value), lon1=parseFloat(els['#lon'].value);
  document.querySelector('#nudge-m').value='-100';
  pg.pick(-90, -179.9999, 'spole');
  pg.nudge(-1, -1);
  const lat2=parseFloat(els['#lat'].value), lon2=parseFloat(els['#lon'].value);
  // 2. 連續 toast 應清除舊 timer
  pg.toast('a'); pg.toast('b');
  // 3. 500 JSON 不應丟 TypeError 或洗掉 restore-exit
  mode='500';
  await pg.refresh();
  await pg.loadBM();
  await pg.loadSettings();
  await new Promise(r=>setImmediate(r));
  console.log(JSON.stringify({lat1,lon1,lat2,lon2,cleared,checked:els['#restore-exit'].checked,hint:els['#hint'].textContent}));
  process.exit(0);
})().catch(e=>{console.error(e);process.exit(1);});
"""
        p = subprocess.run(["node", "-e", js, str(Path(app.__file__).resolve().parent / "index.html")],
                           capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertTrue(-90 <= out["lat1"] <= 90 and -180 <= out["lon1"] <= 180, out)
        self.assertTrue(-90 <= out["lat2"] <= 90 and -180 <= out["lon2"] <= 180, out)
        self.assertGreaterEqual(out["cleared"], 1)
        self.assertTrue(out["checked"])
        self.assertIn("伺服器內部錯誤", out["hint"])


if __name__ == "__main__":
    unittest.main()
