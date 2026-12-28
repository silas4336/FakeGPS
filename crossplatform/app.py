#!/usr/bin/env python3
"""FakeGPS — cross-platform (Windows / Linux / macOS) backend.

本機 HTTP 伺服器 + 瀏覽器前端，包裝 pymobiledevice3 的 iOS 位置模擬功能。
與 macOS 原生 Swift 版共用同一套裝置邏輯，但 UI 走網頁、可在 Windows 執行。

必須以「管理員 / root」權限執行（tunnel 需要建立網路介面）：
  Windows: 用 run.bat（會自動以系統管理員身分重啟）
  macOS/Linux: sudo python3 app.py
"""
import collections
import ctypes
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import time
import traceback
import urllib.parse
import weakref
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import asin, atan2, cos, degrees, hypot, radians, sin, sqrt
from pathlib import Path

# ── frozen-exe 自我分派 ──
# 被 PyInstaller 凍成單一 .exe 後，sys.executable 是 FakeGPS.exe 而非 python，
# 無法用 `-m pymobiledevice3` 呼叫子程序。解法：凍結時以 sentinel 重新呼叫自己，
# 在這裡轉去執行內建的 pymobiledevice3 CLI（等同 python -m pymobiledevice3）。
if getattr(sys, "frozen", False) and len(sys.argv) > 1 and sys.argv[1] == "__pmd3__":
    import runpy
    sys.argv = ["pymobiledevice3", *sys.argv[2:]]
    for _s in (sys.stdout, sys.stderr):  # 凍結的 exe 不看 PYTHONIOENCODING，在這裡改（原因見 child_env）
        if _s is not None:
            _s.reconfigure(encoding="utf-8")
    runpy.run_module("pymobiledevice3", run_name="__main__", alter_sys=True)
    sys.exit(0)

PORT = 8765
# frozen onefile 時，打包進去的資源（index.html）會解壓到 sys._MEIPASS
APP_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
STATE_DIR = Path.home() / ".fakegps"  # 存檔時才建（_write_text_atomic）：只是 import（跑測試）不動使用者目錄
BOOKMARKS = STATE_DIR / "bookmarks.json"
RECENTS = STATE_DIR / "recents.json"
ROUTE_GPX = STATE_DIR / "route.gpx"
SETTINGS = STATE_DIR / "settings.json"
SETTINGS_DEFAULT = {"restore_on_exit": True}  # 關程式時清掉模擬位置，手機回到真實 GPS
IS_WIN = platform.system() == "Windows"
# pymobiledevice3 子程序呼叫前綴：script 走 `-m`，frozen .exe 走自我分派 sentinel
PMD3 = ([sys.executable, "__pmd3__"] if getattr(sys, "frozen", False)
        else [sys.executable, "-m", "pymobiledevice3"])

# 執行期狀態
_tunnel = {"proc": None, "host": None, "port": None, "step": None, "tail": None, "mounted": False}
MAX_BODY = 64 * 1024  # POST body 上限（書籤／路線都很小）
_sim = {"proc": None, "err": None, "started": None, "duration": None}
_last = {"lat": None, "lon": None}  # 最近一次送出的位置，路線的預設起點
# 模擬子程序的鎖：伺服器是 ThreadingHTTPServer，搖桿連按時兩個 /api/set 會同時 stop_sim → spawn，
# 後到的覆蓋 _sim["proc"]，先開的那支 `simulate-location set` 變成孤兒、一直搶著設位置
_sim_lock = threading.RLock()
_store_lock = threading.Lock()  # 書籤／最近使用「讀 → 改 → 寫」不能交錯，不然會蓋掉別人剛存的
NAME_MAX = 80
# pymobiledevice3 子程序各自用隱藏的主控台：共用 FakeGPS 視窗的話，按 X 關視窗時 tunnel 會跟著先死，
# 「關閉程式時恢復真實位置」就送不出去；只設 CREATE_NEW_PROCESS_GROUP 擋得住 Ctrl+C、擋不住關視窗
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# macOS／Linux 的同一件事：在終端機按 Ctrl+C、關掉終端機視窗時，訊號會送給同一組的所有程序，
# tunnel 比主程式先死，位置就恢復不了。各自開一個 session，只有主程式收得到，由 shutdown() 照順序收
OWN_SESSION = not IS_WIN


# ───────── shell & process tree ─────────
_POPEN_CLS = subprocess.Popen
_proc_jobs = {}  # id(proc) -> (job_handle, finalizer)
_proc_jobs_lock = threading.Lock()

if IS_WIN:
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _JOB_KILL_ON_CLOSE = 0x2000
    _JOB_EXTENDED_LIMIT_INFO = 9
    _PROC_ASSIGN_ACCESS = 0x0101  # PROCESS_SET_QUOTA | PROCESS_TERMINATE


def _close_job_handle(job):
    if IS_WIN and job:
        _k32.CloseHandle(job)


def _attach_job(proc):
    """Windows 上替子程序建專屬 Job Object（JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE）：
    PyInstaller --onefile 會先起 bootloader 再開真 Python 孫程序，單靠 terminate() 只殺 bootloader 會留孤兒；
    綁上 Job 後，TerminateJobObject 或主程式意外關閉時，整棵程序樹都會被作業系統一起收掉。"""
    if not IS_WIN or not isinstance(proc, _POPEN_CLS):
        return False
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return False
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        return False
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
    if not _k32.SetInformationJobObject(job, _JOB_EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info)):
        _k32.CloseHandle(job)
        return False
    hproc = _k32.OpenProcess(_PROC_ASSIGN_ACCESS, False, pid)
    if not hproc:
        _k32.CloseHandle(job)
        return False
    try:
        ok = bool(_k32.AssignProcessToJobObject(job, hproc))
    finally:
        _k32.CloseHandle(hproc)
    if not ok:
        _k32.CloseHandle(job)
        return False
    fin = weakref.finalize(proc, _close_job_handle, job)
    with _proc_jobs_lock:
        _proc_jobs[id(proc)] = (job, fin)
    return True


def _pop_job(proc):
    with _proc_jobs_lock:
        entry = _proc_jobs.pop(id(proc), None)
    if entry is None:
        return None
    job, fin = entry
    fin.detach()
    return job


def _release_job(proc):
    job = _pop_job(proc)
    if job:
        _close_job_handle(job)


def _close_pipes(proc):
    for s in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
        if s is not None and not getattr(s, "closed", False):
            s.close()


def _kill_tree(proc, timeout=5):
    """收掉子程序（含其衍生的整個程序樹），並釋放 Job handle。"""
    if proc is None:
        return
    job = _pop_job(proc)
    try:
        if job:
            if IS_WIN:
                _k32.TerminateJobObject(job, 1)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if proc_alive(proc):
                    proc.kill()
                    proc.wait()
            return
        if proc_alive(proc):
            # Windows 且沒有 Job（Assign 失敗等降級路徑）：先用 taskkill /T /F 收整棵樹，再保底 terminate/kill
            pid = getattr(proc, "pid", None)
            if IS_WIN and isinstance(proc, _POPEN_CLS) and isinstance(pid, int) and pid > 0:
                taskkill = shutil.which("taskkill")
                if taskkill:
                    try:
                        subprocess.run(
                            [taskkill, "/T", "/F", "/PID", str(pid)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        proc.kill()
            if proc_alive(proc):
                proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    finally:
        if job:
            _close_job_handle(job)


def child_env():
    """pymobiledevice3 子程序一律輸出 UTF-8。繁中 Windows 預設 cp950：手機名稱有 emoji 時會被寫成 \\U0001f4f1，
    不是合法 JSON，detect_devices 解不開，畫面永遠是「未偵測到手機」（12/10 r6）"""
    return {**os.environ, "PYTHONIOENCODING": "utf-8"}


def run(args, timeout=90, on_start=None):
    """on_start(proc)：子程序一開就呼叫，讓別的執行緒有機會中途收掉它"""
    proc = None
    try:
        proc = subprocess.Popen(pmd3(*args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", env=child_env(), creationflags=NO_WINDOW,
                                start_new_session=OWN_SESSION)
        _attach_job(proc)
        if on_start:
            on_start(proc)
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        return 1, "", f"Command timed out after {timeout} seconds"
    except Exception as e:  # noqa: BLE001
        if proc is not None:
            _kill_tree(proc)
        return 1, "", str(e)
    except BaseException:
        if proc is not None:
            _kill_tree(proc)
        raise
    finally:
        if proc is not None:
            _close_pipes(proc)
            _release_job(proc)


def detect_devices():
    """用 usbmux list（跨平台，免 libimobiledevice）列出裝置；有 USB 的只列 USB。
    失敗時將錯誤原因記到 _dev["err"]，避免 _start_tunnel 把缺套件／錯誤一律包成「未偵測到 iPhone」（F6）。"""
    rc, out, err = run(["usbmux", "list"])
    if rc != 0:
        _dev["err"] = (err or out).strip() or f"usbmux list 失敗（exit {rc}）"
        return []
    try:
        devs = json.loads(out)
    except Exception as e:  # noqa: BLE001
        _dev["err"] = f"usbmux list 輸出解析失敗：{e}"
        return []
    if not isinstance(devs, list):
        _dev["err"] = "usbmux list 回傳非清單資料"
        return []
    _dev["err"] = None
    # 沒有識別碼的項目連不了：`--udid None` 開不起子程序，畫面還會寫「手機：null」
    devs = [d for d in devs if isinstance(d, dict) and isinstance(d.get("Identifier"), str) and d["Identifier"]]
    usb = [d for d in devs if d.get("ConnectionType") == "USB"] or devs
    return [{"udid": d["Identifier"], "name": _text(d.get("DeviceName")) or d["Identifier"],
             "version": _text(d.get("ProductVersion"))} for d in usb]


def _text(v):
    return v if isinstance(v, str) and v else None


def device_error():
    """偵測指令本身失敗（沒裝 pymobiledevice3、Apple 的 USB 服務沒開…）的原因；正常執行、只是沒接手機時是 None。
    沒有手機時連線鈕按不下去，不從 status 帶出去的話，畫面永遠只說「插上 iPhone」"""
    err = _dev["err"]
    if not err or _dev["list"]:
        return None
    return {"hint": hint_for(err, "偵測手機時出錯：" + err.splitlines()[-1].strip()[:200]), "detail": err}


DEVICE_TTL = 15  # 秒；status 輪詢最多這麼久才重跑一次 usbmux list
_dev = {"list": [], "at": None, "udid": None, "err": None}  # udid：使用者選的裝置，None＝第一台
_dev_lock = threading.Lock()


def device(fresh=False):
    """回傳選定（或第一台）裝置。快取偵測結果，避免每次輪詢都開一個 pymobiledevice3 子程序。
    同時只讓一個請求去偵測，其他輪詢先用舊結果：連線中每 0.7 秒輪詢一次，偵測慢或卡住（最久 90 秒）時
    原本每次輪詢都再開一個子程序，越疊越多"""
    if fresh or ((_dev["at"] is None or time.monotonic() - _dev["at"] > DEVICE_TTL) and not _dev_lock.locked()):
        with _dev_lock:
            if fresh or _dev["at"] is None or time.monotonic() - _dev["at"] > DEVICE_TTL:
                # err 由 detect_devices 在有結果時才改：先清掉的話，偵測那幾秒其他輪詢會以為沒有錯誤
                _dev.update(list=detect_devices(), at=time.monotonic())
    devs = _dev["list"]
    return next((d for d in devs if d["udid"] == _dev["udid"]), devs[0] if devs else None)


def tunnel_ready():
    """tunnel 活著而且 DDI 掛好了才算可設位置。只看 tunnel 的話，掛載失敗時畫面會顯示已連線、
    連線鈕被停用，使用者沒辦法照提示「再按一次連線重試」"""
    tun = dict(_tunnel)
    return bool(proc_alive(tun["proc"]) and tun["host"] and tun["mounted"])


def tunnel_suspect():
    """tunnel 程序還活著，但剛才的設定／清除／重新掛載失敗：手機睡著或換過 USB 埠時，程序不一定會自己結束。
    原本提示「請重新連線」，連線鈕卻因為「已連線」按不下去，只能重開程式。記的是哪一支程序，換了新 tunnel 就不算"""
    tun = dict(_tunnel)
    return proc_alive(tun["proc"]) and tun.get("bad") is tun["proc"]


def select_device(udid):
    tun = dict(_tunnel)
    if proc_alive(tun["proc"]) and tun["host"]:
        return {"ok": False, "error": "已連線中，無法切換裝置（請重新啟動程式後再選）"}
    if not isinstance(udid, str) or not udid or not any(d["udid"] == udid for d in _dev["list"]):
        return {"ok": False, "error": "找不到這台裝置"}
    _dev["udid"] = udid
    return {"ok": True}


def proc_alive(p):
    return p is not None and p.poll() is None


# ───────── geocode（curl，Win10+/mac/linux 都有）─────────
def _curl_json(url, timeout=15):
    curl = shutil.which("curl") or shutil.which("curl.exe")
    if curl:
        # 回應是 UTF-8（中文路名、地名）；不指定的話繁中 Windows 用 cp950 解，失敗後路線會退回直線
        p = subprocess.run([curl, "-fsS", "-A", "FakeGPS", url], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip() or "curl failed")
        return json.loads(p.stdout)
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "FakeGPS"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def geocode(q, limit=8):
    enc = urllib.parse.quote(q)
    results, seen, errs = [], set(), []
    try:
        d = _curl_json(f"https://photon.komoot.io/api/?q={enc}&limit={limit}&lang=default")
        for f in d.get("features", []):
            c = f["geometry"]["coordinates"]
            if not _valid_lonlat(c):
                continue
            lat, lon = float(c[1]), float(c[0])
            pr = f.get("properties", {})
            name = pr.get("name") or ""
            parts = [pr.get(k) for k in ("street", "city", "state", "country") if pr.get(k)]
            label = " · ".join([x for x in [name, ", ".join(parts)] if x]) or name
            key = (round(lat, 4), round(lon, 4))
            if key in seen:
                continue
            seen.add(key)
            results.append({"name": name or label, "label": label, "lat": lat, "lon": lon})
    except Exception as e:  # noqa: BLE001
        errs.append(f"Photon: {e}")
    if not results:
        try:
            d = _curl_json(f"https://nominatim.openstreetmap.org/search?q={enc}&format=json&limit={limit}")
            for r in d:
                lat, lon = float(r["lat"]), float(r["lon"])
                if not (_num(lat, 90) and _num(lon, 180)):
                    continue
                results.append({"name": r["display_name"].split(",")[0], "label": r["display_name"],
                                "lat": lat, "lon": lon})
        except Exception as e:  # noqa: BLE001
            errs.append(f"Nominatim: {e}")
    if not results and len(errs) == 2:
        raise RuntimeError("; ".join(errs))
    return results[:limit]


# ───────── route（OSRM 真實道路，失敗則直線）─────────
# 公開的 router.project-osrm.org 只有開車：網址寫 foot 也照樣回開車路線（2026-11-21 實測，距離、時間跟 driving 一模一樣）。
# 步行／騎車改走 FOSSGIS 的 routing.openstreetmap.de（各自有 foot／bike／car），失敗再退回 OSRM，最後才走直線
ROUTERS = {"walk": "routed-foot", "bike": "routed-bike", "drive": "routed-car"}


class _RouteList(list):
    """保持與 list 完全相容，同時附帶 fallback 標記（例如退回直線時為 'straight'）。"""
    def __init__(self, items, fallback=None):
        super().__init__(items)
        self.fallback = fallback


def route_coords(start, end, mode):
    pair = f"{start[1]},{start[0]};{end[1]},{end[0]}?overview=full&geometries=geojson"
    urls = [f"https://routing.openstreetmap.de/{ROUTERS.get(mode, 'routed-foot')}/route/v1/driving/{pair}",
            f"https://router.project-osrm.org/route/v1/driving/{pair}"]
    for url in urls:
        try:
            coords = _curl_json(url)["routes"][0]["geometry"]["coordinates"]  # [lon,lat]
        except Exception:  # noqa: BLE001  服務掛了／格式不對：換下一個
            continue
        # 空路線送進 gpx_points 會 IndexError；不是清單（null）或有壞點（字串、null、NaN、超出範圍）整條不用，換下一個
        if isinstance(coords, list) and len(coords) >= 2 and all(_valid_lonlat(c) for c in coords):
            return _RouteList([(float(c[1]), float(c[0])) for c in coords], fallback=None)
    return _RouteList([tuple(start), tuple(end)], fallback="straight")


def _valid_lonlat(c):
    """路線服務回的一個點 [lon, lat]：兩個數字都在範圍內（NaN、布林、字串都不收）"""
    return (isinstance(c, (list, tuple)) and len(c) >= 2
            and _num(c[0], 180) and _num(c[1], 90))


def _dist(a, b):
    """兩點 (lat, lon) 的距離，公尺"""
    la1, lo1, la2, lo2 = map(radians, [a[0], a[1], b[0], b[1]])
    h = sin((la2-la1)/2)**2 + cos(la1)*cos(la2)*sin((lo2-lo1)/2)**2
    # 接近對蹠點時浮點誤差會讓 h 略大於 1（實測 1.0000000000000002）；再大一點 asin 就 math domain error，夾在 [0, 1]（12/10 r3）
    return 2 * 6371000 * asin(min(1.0, sqrt(max(0.0, h))))


def _great_circle(a, b, f):
    """大圓上從 a 到 b 的 f（0–1）處。經緯度直接內插的話，走的路比 _dist 算的長：北緯 60 度快 9%，極區附近快一倍以上"""
    (la1, lo1), (la2, lo2) = (map(radians, p) for p in (a, b))
    d = _dist(a, b) / 6371000
    if sin(d) < 1e-12:  # 同一點，或正好在地球兩端：大圓有無限多條，走經過北極的那條
        up = a[0] + degrees(d) * f
        return (up, a[1]) if up <= 90 else (180 - up, b[1])
    p, q = sin((1-f)*d) / sin(d), sin(f*d) / sin(d)
    x = p*cos(la1)*cos(lo1) + q*cos(la2)*cos(lo2)
    y = p*cos(la1)*sin(lo1) + q*cos(la2)*sin(lo2)
    z = p*sin(la1) + q*sin(la2)
    return degrees(atan2(z, hypot(x, y))), degrees(atan2(y, x))


def _reach_ends(coords, start, end):
    """路線服務會把起點、終點移到最近的馬路上（在海邊、山裡、校園內可能差幾百公尺到幾十公里）：
    把真正的起終點接回去。不接的話手機一開始就瞬移到馬路上，走完停在離終點一段距離的地方卻說「已抵達終點」"""
    head = [tuple(start)] if _dist(start, coords[0]) > 1 else []
    tail = [tuple(end)] if _dist(coords[-1], end) > 1 else []
    return [*head, *coords, *tail]


def _join_route(coords, start, now):
    """查路線的期間手機又從 start 走到 now：讓新路線從 now 接上，不要瞬間跳回 start。
    只在新路線開頭（離起點不超過已走距離的 2 倍）找最近的點接：後段可能又繞回附近，從那裡接會漏掉整圈"""
    if len(coords) <= 2:
        return [now, coords[-1]]
    limit, gone, best = 2 * _dist(start, now), 0.0, 0
    for i in range(1, len(coords) - 1):
        gone += _dist(coords[i-1], coords[i])
        if gone > limit:
            break
        if _dist(coords[i], now) < _dist(coords[best], now):
            best = i
    # 最近的點在身後（下一段是往前走的）就直接去下一個點，不折回去
    if _dist(now, coords[best+1]) < _dist(coords[best], coords[best+1]):
        best += 1
    return [now, *coords[best:]]


MAX_GPX_POINTS = 5000


def gpx_points(route, mps, interval=1.0):
    """沿路線每 interval 秒取一點。回傳 (點列, 路線總長 m, 是否因點數上限被截斷)。"""
    if not route:
        raise ValueError("路線沒有任何點")
    if not _num(mps, 1e6) or mps < 0 or not _num(interval, 1e6) or interval <= 0:
        raise ValueError("速度或間隔不合法")
    from bisect import bisect_left
    cum = [0.0]
    for i in range(1, len(route)):
        cum.append(cum[-1] + _dist(route[i-1], route[i]))
    total = cum[-1] if cum else 0
    step = max(mps * interval, 0.5)

    def interp(t):
        if t <= 0:
            return tuple(route[0])
        if t >= total:
            return tuple(route[-1])
        # 第一個 cum[i] >= t 的 i（i >= 1）；原本逐段線性找，長路線（上萬點 × 5000 步）要跑好幾秒
        i = min(bisect_left(cum, t, 1), len(cum) - 1)
        seg = cum[i] - cum[i-1]
        f = (t - cum[i-1]) / seg if seg > 0 else 0
        a, b = route[i-1], route[i]
        # 經度走短邊：179.9 → -179.9 只差 0.2 度，原本線性內插會繞地球大半圈（距離卻用 haversine 算短邊）
        dlon = b[1] - a[1]
        if dlon > 180:
            dlon -= 360
        elif dlon < -180:
            dlon += 360
        if abs(dlon) > 1:  # 跨很多經度的長段（直線備援）走大圓，跟 _dist 量的是同一條；短段兩者差不到千分之一
            return _great_circle(a, b, f)
        lon = a[1] + dlon * f
        if lon > 180:
            lon -= 360
        elif lon < -180:
            lon += 360
        return (a[0] + (b[0]-a[0])*f, lon)

    # ponytail: 沿用原本 5000 點上限（每秒一點 ≈ 83 分鐘），超過就截斷並回報給前端
    n = int(total / step)
    truncated = n > MAX_GPX_POINTS
    n = min(n, MAX_GPX_POINTS)
    pts = [interp(k * step) for k in range(max(n, 1) + 1)]
    if not truncated and pts[-1] != tuple(route[-1]):
        pts.append(tuple(route[-1]))  # 原本停在離終點不到一步處，終點從未送出
    return pts, total, truncated


def make_gpx(route, mps, interval=1.0, pts=None):
    if pts is None:
        pts = gpx_points(route, mps, interval)[0]
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<gpx version="1.1" creator="FakeGPS">', "<trk><trkseg>"]
    base = time.time()
    for k, c in enumerate(pts):
        t = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(base + k * interval))
        # 固定小數（7 位 ≈ 1 cm）：repr 在 0 附近會寫成 1e-05，GPX 的 xsd:decimal 不允許指數表示法
        lines.append(f'<trkpt lat="{c[0]:.7f}" lon="{c[1]:.7f}"><time>{t}</time></trkpt>')
    lines += ["</trkseg></trk>", "</gpx>"]
    return "\n".join(lines)


# ───────── 裝置動作 ─────────
def pmd3(*args):
    return [*PMD3, *args]


def _device_cmds(host, port, lat=None, lon=None, gpx=None):
    """組出 tunnel 建好後的 mount / set / play 指令。集中在這裡方便測參數順序。"""
    rsd = ["--rsd", host, str(port)]
    sim = ["developer", "dvt", "simulate-location"]
    return {
        "mount": pmd3("mounter", "auto-mount", *rsd),
        # --rsd 必須在 `--` 之前，否則被當成位置參數
        "set": pmd3(*sim, "set", *rsd, "--", str(lat), str(lon)),
        "play": pmd3(*sim, "play", str(gpx), *rsd),
    }


def rsd_args(tail):
    return ["developer", "dvt", "simulate-location", *tail, "--rsd", _tunnel["host"], str(_tunnel["port"])]


def _tunnel_cmds(udid):
    """不同 iOS 版本需要不同 tunnel 指令，依序嘗試。

    iOS 17.4+（含 iOS 18 / 26+）實測必須用 `lockdown start-tunnel`；舊的
    `remote start-tunnel -t usb` 在新版裝置會回 "No tunnel services discovered /
    Device is not connected"，完全建不起來（已在 Windows 11 + iPhone iOS 27 實測）。
    保留 remote 方式當作較舊 iOS 的 fallback。"""
    return [
        ["lockdown", "start-tunnel", "--udid", udid, "--script-mode"],
        ["remote", "start-tunnel", "-t", "usb", "--udid", udid, "-p", "tcp", "--script-mode"],
    ]


TUNNEL_TIMEOUT = 30
TUNNEL_TAIL = 30  # tunnel 建好後保留最後幾行輸出，中途斷線時顯示原因

# (輸出關鍵字, 可行動的提示)；依序比對，第一個命中者勝
_HINTS = [
    (("developer mode", "developermode"), "iPhone 尚未開啟開發者模式：設定 → 隱私權與安全性 → 開發者模式，開啟後重新開機"),
    (("access is denied", "winerror 5", "permission denied", "administrator", "requires root", "sudo"), "權限不足：請用 run.bat（會自動以系統管理員身分執行）或在系統管理員終端機啟動"),
    (("pairing", "not paired", "trust"), "iPhone 未信任這台電腦：解鎖手機，在跳出的「信任這部電腦？」點信任"),
    (("wintun", "tun device", "tun interface"), "缺少 TUN 驅動：lockdown tunnel 需要 Wintun，請確認已安裝並以系統管理員執行"),
    (("no module named", "modulenotfound"), "找不到 pymobiledevice3：執行 py -m pip install -r crossplatform/requirements.txt"),
    (("usbmuxd",), "連不到 Apple 的 USB 服務：Windows 請安裝並開啟「Apple 裝置」app（或 iTunes），Linux 請啟動 usbmuxd"),
]


def hint_for(output, fallback):
    low = output.lower()
    for keys, hint in _HINTS:
        if any(k in low for k in keys):
            return hint
    return fallback


def wait_for_rsd(proc, timeout, tail=None):
    """在背景執行緒讀 stdout，主執行緒用 queue.get(timeout) 等，讓期限真的生效。

    回傳 (rsd 或 None, 讀到的所有行, 失敗原因 "timeout"/"exited"/None)。
    tail（deque）：找到 rsd 之後的輸出照樣讀掉，最後幾行留在這裡；tunnel 中途斷掉時才查得到原因。
    """
    q, waiting = queue.Queue(), threading.Event()
    waiting.set()

    def pump():
        try:
            with proc.stdout:  # 讀到 EOF 就關掉 pipe，tunnel 子程序結束後不留未關閉的檔案
                for line in proc.stdout:
                    if waiting.is_set():
                        q.put(line)
                    elif tail is not None:
                        tail.append(line.rstrip())
        except Exception as e:  # noqa: BLE001
            if tail is not None:
                tail.append(f"讀取 tunnel 輸出失敗：{e}")
        finally:
            q.put(None)

    threading.Thread(target=pump, daemon=True).start()
    lines, deadline = [], time.monotonic() + timeout
    try:
        while True:
            try:
                line = q.get(timeout=max(deadline - time.monotonic(), 0))
            except queue.Empty:
                return None, lines, "timeout"
            if line is None:
                return None, lines, "exited"
            lines.append(line.rstrip())
            m = re.match(r"^([0-9a-fA-F:.]+)\s+(\d+)$", line.strip())
            if m:
                return (m.group(1), m.group(2)), lines, None
    finally:
        waiting.clear()  # 之後的輸出照樣被讀掉（避免 pipe 塞住），但不再累積


def _fail(step, error, detail=""):
    _tunnel["step"] = None
    return {"ok": False, "step": step, "error": error, "detail": detail}


_tunnel_lock = threading.Lock()
_closing = threading.Event()  # shutdown 執行中設起，防 _start_tunnel 在關閉競態中留下孤兒 tunnel（F5）
_closing_lock = threading.Lock()
_shutdown_gen = 0
_shutdown_active = 0


def _is_aborted(sgen):
    return _closing.is_set() or _shutdown_gen != sgen


def start_tunnel():
    # 連線按鈕連按或兩個分頁同時按，會各開一個 tunnel 子程序互相覆蓋；同一時間只讓一個進行
    if not _tunnel_lock.acquire(blocking=False):
        return {"ok": False, "step": _tunnel["step"], "error": "正在連線中，請等這次完成"}
    try:
        return _start_tunnel()
    except Exception as e:  # noqa: BLE001  開子程序本身失敗（防毒擋下、檔案被刪）：照一般失敗回報，不然畫面的步驟永遠停在半路
        traceback.print_exc()
        return _fail(_tunnel["step"] or "detect", "連線時出錯：" + hint_for(str(e), str(e)), traceback.format_exc())
    finally:
        _tunnel_lock.release()


def _start_tunnel():
    with _closing_lock:
        if _closing.is_set():
            return _fail("detect", "程式正在關閉，已取消連線")
        sgen = _shutdown_gen
        stale = _tunnel["proc"] if tunnel_suspect() else None
        if stale:
            _tunnel.update(proc=None, host=None, port=None, mounted=False)
    if stale:  # 送不到手機的舊 tunnel：收掉重建，不能沿用
        _kill_tree(stale)
    if not (proc_alive(_tunnel["proc"]) and _tunnel["host"]):
        # 舊 tunnel 斷了（拔線、鎖定）：還掛著的模擬程序綁的是舊的 RSD 位址，已經送不到手機，
        # 不收掉的話畫面會一直顯示「模擬中」，下次 stop 也只是收一支早就沒用的程序。
        # 要在偵測裝置之前收：線拔掉時偵測會失敗，收晚了畫面就一直卡在「模擬中」
        stop_sim()
    _tunnel["step"] = "detect"
    dev = device(fresh=True)
    if _is_aborted(sgen):
        return _fail("detect", "程式正在關閉，已取消連線")
    if not dev:
        det_err = _dev.get("err") or ""
        fallback = "未偵測到 iPhone（請插上 USB、解鎖、信任；Windows 需安裝 Apple 裝置 app）"
        msg = hint_for(det_err, fallback) if det_err else fallback
        return _fail("detect", msg, det_err)

    reused = _tunnel["proc"]
    if not (proc_alive(_tunnel["proc"]) and _tunnel["host"]):  # 偵測裝置期間才斷的也算：再收一次（沒在跑就什麼都不做）
        stop_sim()
        _tunnel["step"] = "tunnel"
        outputs, why = [], None
        for cmd in _tunnel_cmds(dev["udid"]):
            with _closing_lock:
                if _is_aborted(sgen):
                    return _fail("tunnel", "程式正在關閉，已取消連線")
            # 自己一個 process group：Windows 按 Ctrl+C 會送給同一個主控台的所有程序，tunnel 會比 shutdown() 先死，
            # 「關閉時恢復真實位置」就送不出去，手機一直停在假位置（12/10 r6 實測）
            proc = subprocess.Popen(pmd3(*cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    encoding="utf-8", errors="replace", env=child_env(),
                                    creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | NO_WINDOW,
                                    start_new_session=OWN_SESSION)
            _attach_job(proc)
            with _closing_lock:
                if _is_aborted(sgen):
                    aborted = True
                else:
                    aborted = False
                    _tunnel.update(proc=proc, host=None, mounted=False, tail=collections.deque(maxlen=TUNNEL_TAIL))
            if aborted:
                _kill_tree(proc)
                _close_pipes(proc)
                return _fail("tunnel", "程式正在關閉，已取消連線")
            rsd, lines, why = wait_for_rsd(proc, TUNNEL_TIMEOUT, _tunnel["tail"])
            if rsd:
                with _closing_lock:
                    if _is_aborted(sgen) or _tunnel["proc"] is not proc:
                        aborted = True
                    else:
                        aborted = False
                        _tunnel["host"], _tunnel["port"], _tunnel["dev"] = *rsd, dev
                if aborted:
                    _kill_tree(proc)
                    _close_pipes(proc)
                    return _fail("tunnel", "程式正在關閉，已取消連線")
                break
            _kill_tree(proc)
            if proc.poll() is None:
                proc.wait()  # 收掉子程序，不留殭屍
            if _is_aborted(sgen) or _tunnel["proc"] is not proc:  # 連線中途關程式：shutdown() 收掉的，不能再開下一種，會變成孤兒
                return _fail("tunnel", "程式正在關閉，已取消連線")
            outputs.append("$ pymobiledevice3 " + " ".join(cmd) + "\n" + "\n".join(lines))
        if not rsd:
            out = "\n\n".join(outputs)
            if why == "timeout":
                msg = f"tunnel 建立逾時（每種方式 {TUNNEL_TIMEOUT} 秒）：" + hint_for(
                    out, "確認手機已解鎖並信任、Windows 以系統管理員執行、已裝 Apple 裝置 app")
            else:
                msg = "tunnel 建立失敗（lockdown 與 remote 都試過）：" + hint_for(out, "請展開下方完整輸出查看原因")
            return _fail("tunnel", msg, out)

    if _is_aborted(sgen):
        return _fail("mount", "程式正在關閉，已取消連線")
    _tunnel["step"], _tunnel["mounted"] = "mount", False
    rc, out, err = run(_device_cmds(_tunnel["host"], _tunnel["port"])["mount"][len(pmd3()):])
    if _is_aborted(sgen):
        return _fail("mount", "程式正在關閉，已取消連線")
    if rc != 0:
        detail = (out + err).strip()
        if _tunnel["proc"] is reused:  # 沿用舊 tunnel 重掛還是失敗：下次按連線就整條重建
            _tunnel["bad"] = reused
        return _fail("mount", "tunnel 已建立，但掛載開發者映像（DDI）失敗：" + hint_for(
            detail, "確認開發者模式已開啟、手機已解鎖；可再按一次連線重試"), detail)
    _tunnel["step"], _tunnel["mounted"] = None, True
    return {"ok": True, "rsd": f'{_tunnel["host"]} {_tunnel["port"]}'}


CLOSING = "程式正在關閉，位置沒有送出"  # 關閉時正在恢復真實位置，不能再把手機拉回假位置


def set_location(lat, lon, gen=None):
    """gen：這次操作的號碼；排隊等鎖的期間又有新的操作（清除、停止、另一個位置）就不送。
    鎖不照先後給：連點時最後送到手機的可能是較早按的那個，按了清除之後排隊中的設定還會把手機拉回假位置"""
    with _sim_lock:
        if gen is not None and gen != _route["gen"]:
            return {"ok": False, "superseded": True, "error": "這個位置還沒送出就有新的操作，已略過"}
        return _set_location(lat, lon)


def _set_location(lat, lon):
    if not tunnel_ready():
        return {"ok": False, "error": "請先連線手機"}
    if _closing.is_set():
        return {"ok": False, "error": CLOSING}
    _void_clear()
    stop_sim()
    proc = _spawn_sim(_device_cmds(_tunnel["host"], _tunnel["port"], lat=lat, lon=lon)["set"])
    time.sleep(1.0)
    if proc.poll() is not None and proc.returncode != 0:
        detail = _sim_error()
        _stop_sim()  # 立刻關閉暫存錯誤檔並釋放 Job handle，不留已死的 proc 在 _sim 裡
        _tunnel["bad"] = _tunnel["proc"]
        return {"ok": False, "error": "設定失敗，tunnel 可能已斷：" + hint_for(detail, "請重新連線"), "detail": detail}
    _last.update(lat=lat, lon=lon)
    _sim["unrestored"] = True
    _tunnel["bad"] = None
    # 1 秒內沒報錯只代表指令已送出；無法從手機端回讀位置確認
    return {"ok": True, "confirmed": False}


def _spawn_sim(cmd):
    err = tempfile.TemporaryFile()  # 不用 PIPE：長駐程序輸出多時 pipe 會塞住
    try:
        # 自己的 stdin，一直開著不寫：pymobiledevice3 送完位置後等「按 Enter 結束」。原本共用主控台的 stdin，
        # 使用者在 FakeGPS 視窗按一下 Enter（或 stdin 是空的）模擬就默默結束，手機回到真實位置
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err, env=child_env(), creationflags=NO_WINDOW,
                                start_new_session=OWN_SESSION)
    except BaseException:
        err.close()
        raise
    _attach_job(proc)
    _sim["proc"], _sim["err"] = proc, err
    return _sim["proc"]


def _sim_error():
    if not _sim["err"]:
        return ""
    _sim["err"].seek(0)
    return _sim["err"].read().decode("utf-8", "replace").strip()


_route = {"gen": 0}  # 按停止／清除就加一：查路線最久要 30 秒，這段期間按了清除，查完不能再開始移動
_gen_lock = threading.Lock()


def bump_route_gen():
    """有新的位置操作（停止、清除、設定位置、另一條路線）就加一，回傳新值。
    += 不是原子操作：ThreadingHTTPServer 同時兩個請求可能拿到同一個號碼（12/10 r7）"""
    with _gen_lock:
        _route["gen"] += 1
        return _route["gen"]


def play_route(coords, mps, gen=None, start=None):
    """gen：開始查路線時的 _route["gen"]；查完已經變了就不送。
    start：起點是「現在的位置」時傳入查路線前的位置；舊路線還在走，查完時手機已經不在那裡了"""
    with _sim_lock:
        if gen is not None and gen != _route["gen"]:
            return {"ok": False, "superseded": True,
                    "error": "查路線期間有新的操作（停止、清除、設定位置或另一條路線），這條路線沒有送出"}
        now = current_pos() if start else None
        if now and now[0] is not None and now != start:
            coords = _join_route(coords, start, now)
        return _play_route(coords, mps)


def _play_route(coords, mps):
    if not tunnel_ready():
        return {"ok": False, "error": "請先連線手機"}
    if _closing.is_set():
        return {"ok": False, "error": CLOSING}
    pts, total, truncated = gpx_points(coords, mps)
    gpx = make_gpx(coords, mps, pts=pts)
    # 先停掉舊 play 程序再原子寫入 route.gpx：Windows 上舊程序還開著檔時寫入可能被拒（F8）
    _void_clear()
    stop_sim()
    _write_text_atomic(ROUTE_GPX, gpx)
    _spawn_sim(_device_cmds(_tunnel["host"], _tunnel["port"], gpx=ROUTE_GPX)["play"])
    # monotonic：系統校時（NTP、手動改時間）往回跳時，原本 time.time() 相減會變負數，
    # 中途停下取 path[負數] 會跳到終點附近，status 的已走秒數也會是負的（12/10 r5）
    _sim.update(started=time.monotonic(), duration=len(pts) - 1, path=pts, unrestored=True, truncated=truncated)
    _last.update(lat=pts[-1][0], lon=pts[-1][1])
    _tunnel["bad"] = None  # 新的一次重新算；真的送不到的話 _note_interrupted 會再記
    return {"ok": True, "path": pts, "distance_m": round(total), "duration_s": len(pts) - 1,
            "truncated": truncated}


def route_index(started, n):
    """路線開始後走到第幾個點（每秒一點），夾在 [0, n-1]"""
    return max(0, min(int(time.monotonic() - started), n - 1))


def _note_interrupted():
    """路線走到一半斷線、或模擬程序自己出錯結束：把最近位置停在當下走到的點，並留下原因給畫面顯示。
    _last 在路線一開始就寫成終點，不停住的話，重新連線後的下一條路線會先瞬移到沒走到的終點。
    鎖被佔著（設定位置要等 1 秒以上）就跳過，下次再看：狀態輪詢不能跟著卡住"""
    if not _sim_lock.acquire(blocking=False):
        return
    try:
        p = _sim["proc"]
        if p is None:
            return
        crashed = p.poll() is not None and p.returncode != 0
        if _sim.get("path") and (crashed or tunnel_lost()):
            pt = _sim["path"][route_index(_sim["started"], len(_sim["path"]))]
            _last.update(lat=pt[0], lon=pt[1])
            _sim.update(started=None, duration=None, path=None)
        if crashed and not _sim.get("failed"):
            detail = _sim_error()
            _tunnel["bad"] = _tunnel["proc"]
            _sim["failed"] = {"code": p.returncode, "detail": detail,
                              "hint": hint_for(detail, "位置可能沒有送到手機，請再試一次；還是不行就按「連線手機」重新連線")}
    finally:
        _sim_lock.release()


def current_pos():
    """路線的預設起點：路線播放中是現在走到的點。_last 在路線一開始就寫成終點，
    直接拿來用的話，走到一半改去別處會先瞬移到舊終點再出發"""
    _note_interrupted()
    sim = dict(_sim)
    if sim.get("path") and proc_alive(sim["proc"]):
        return tuple(sim["path"][route_index(sim["started"], len(sim["path"]))])
    return _last["lat"], _last["lon"]


def stop_sim():
    with _sim_lock:
        _stop_sim()


def _stop_sim():
    _note_interrupted()  # 已經斷線或當掉的路線：位置停在那時候，不是現在才算
    p = _sim["proc"]
    if proc_alive(p):
        _kill_tree(p)
        if _sim.get("path"):  # 路線中途停下：最近位置是當下走到的點，不是終點
            pt = _sim["path"][route_index(_sim["started"], len(_sim["path"]))]
            _last.update(lat=pt[0], lon=pt[1])
    elif p is not None:
        _release_job(p)
    if p is not None:
        _close_pipes(p)
    if _sim["err"]:
        _sim["err"].close()
    _sim.update(proc=None, err=None, started=None, duration=None, path=None, failed=None)


_clear = {"proc": None, "void": 0}  # 正在跑的清除指令；void：新的設定／路線讓之前的清除作廢，加一


def _void_clear():
    """要送新位置了（呼叫者拿著 _sim_lock）：還在跑的清除先收掉。它比較晚送到手機的話，會把剛設好的位置清掉"""
    _clear["void"] += 1
    p = _clear["proc"]
    if proc_alive(p):
        _kill_tree(p)


CLEAR_TIMEOUT = 15  # 秒；手機卡住時清除不該佔太久（原本用 run 預設 90 秒且鎖住 _sim_lock）


def clear_location():
    gen = bump_route_gen()
    return _clear_location(gen=gen)


def _clear_location(gen=None):
    # 只在鎖裡停掉舊模擬與取 RSD 快照；耗時的子程序移到鎖外，避免 /api/set、/api/stop、shutdown 全部卡住（F4）
    with _sim_lock:
        _stop_sim()
        tun = dict(_tunnel)
        if not tun["host"]:  # 原本回 ok，畫面顯示「已恢復真實 GPS」，其實什麼都沒送（手機可能還停在上次的假位置）
            return {"ok": False, "error": "還沒連線手機，沒辦法清除：請先連線再按一次"}
        if tunnel_lost():  # 送不到手機；照樣跑會等 run() 逾時
            return {"ok": False, "error": "清除位置失敗，連線已中斷：請重新連線後再清除"}
        args = ["developer", "dvt", "simulate-location", "clear", "--rsd", tun["host"], str(tun["port"])]
        void = _clear["void"]

    def started(proc):
        _clear["proc"] = proc
        if _clear["void"] != void:  # 放掉鎖到子程序開起來之間，新位置已經送出
            _kill_tree(proc)

    rc, out, err = run(args, timeout=CLEAR_TIMEOUT, on_start=started)
    if rc == 0:
        with _sim_lock:
            if _clear["void"] == void:  # 清除期間沒有再送新位置：手機確定回到真實位置了
                _sim["unrestored"] = False
    if gen is not None and _route["gen"] != gen:
        return {"ok": False, "superseded": True, "error": "清除期間有新的操作（設定位置、路線或停止），清除結果已過時"}
    if rc != 0:  # 原本不看結果一律回 ok，手機其實還停在假位置
        detail = (out + err).strip()
        if _tunnel["proc"] is tun["proc"]:
            _tunnel["bad"] = tun["proc"]
        return {"ok": False, "error": "清除位置失敗，tunnel 可能已斷：" + hint_for(detail, "請重新連線後再清除"),
                "detail": detail}
    _tunnel["bad"] = None
    return {"ok": True}


def tunnel_lost():
    """tunnel 建好過、之後子程序自己結束（拔線、手機鎖定、pymobiledevice3 當掉）：回傳結束碼和最後幾行輸出；否則 None。
    原本這段輸出讀完就丟，畫面只會從「已連線」變回「未連線」，查不到為什麼斷"""
    tun = dict(_tunnel)
    p = tun["proc"]
    if not tun["host"] or p is None or p.poll() is None:
        return None
    detail = "\n".join(list(tun["tail"] or []))
    return {"code": p.returncode, "detail": detail, "hint": hint_for(detail, "USB 可能鬆了或手機鎖定了，請重新連線")}


def shutdown(final=False):
    """關伺服器時收掉子程序。原本 Ctrl+C 後 tunnel（佔著 TUN 介面）和模擬程序都還在背景跑，
    下次開程式連線會撞到舊的 tunnel，只能去工作管理員砍。
    設定 restore_on_exit 開著（預設）時，先趁 tunnel 還在清掉模擬位置；不然關程式後手機會一直停在假位置。
    回傳清除結果（沒清就是 None），清除失敗只印出來，照樣把子程序收掉；tunnel 已經斷了就不送清除，直接回報失敗。"""
    global _shutdown_gen, _shutdown_active
    with _closing_lock:
        _shutdown_gen += 1
        _shutdown_active += 1
        _closing.set()
    restored = None
    try:
        bump_route_gen()
        with _sim_lock:
            tun = dict(_tunnel)
            restore = bool(load_settings()["restore_on_exit"] and tun["host"])
            can_clear = restore and proc_alive(tun["proc"])
            if not can_clear:
                _stop_sim()
        if can_clear:
            restored = _clear_location()
        elif restore:  # tunnel 已經斷了：清除指令送不到手機，照樣跑只會等 run() 逾時才失敗
            restored = {"ok": False, "error": "tunnel 已中斷，沒辦法恢復真實位置：重新連線後按清除，或重開手機的定位 app"}
        if restored and not restored["ok"]:
            print("關閉時恢復真實位置失敗：" + restored["error"])
    finally:  # 恢復到一半又按一次 Ctrl+C 也要收掉 tunnel：它收不到 Ctrl+C，不收就一直留在背景
        with _closing_lock:
            p = _tunnel["proc"]
            # 先清掉紀錄再收：連線中的執行緒看到 proc 換了，就不會接著開下一種 tunnel
            _tunnel.update(proc=None, host=None, port=None, step=None, mounted=False)
        if proc_alive(p):
            _kill_tree(p)
        elif p is not None:
            _release_job(p)
        with _closing_lock:
            _shutdown_active -= 1
            if not final and _shutdown_active == 0:
                _closing.clear()
    return restored


def status():
    _note_interrupted()
    tun = dict(_tunnel)
    tunnel_up = tunnel_ready()
    # tunnel 活著就代表裝置在，不必再偵測；否則用快取（最多 DEVICE_TTL 秒重偵測一次）
    dev = tun.get("dev") if tunnel_up else device()
    # 快照 _sim 與 _last：避免在判斷 started != None 與相減之間被 /api/stop 清成 None 丟 TypeError（F3）
    sim = dict(_sim)
    sim_alive = proc_alive(sim["proc"])
    started = sim["started"]
    last = dict(_last)
    path = sim.get("path")
    if path and sim_alive and started is not None:  # last 在路線一開始就是終點；網頁要畫的是現在走到哪
        position = dict(zip(("lat", "lon"), path[route_index(started, len(path))]))
    else:
        position = last if last["lat"] is not None else None
    return {
        "os": platform.system(),
        "device_connected": bool(dev),
        "device_error": None if dev else device_error(),
        "device_name": dev["name"] if dev else None,
        "device_udid": dev["udid"] if dev else None,
        "devices": list(_dev["list"]),
        "tunnel_up": tunnel_up,
        "tunnel_lost": tunnel_lost(),
        "tunnel_suspect": tunnel_suspect(),
        "simulating": bool(sim_alive),
        # 送過模擬位置、還沒成功清除：模擬程序不在了也不能說「未模擬」，手機可能還停在假位置
        "maybe_simulated": bool(sim.get("unrestored")) and not sim_alive,
        "sim_failed": sim.get("failed"),
        "step": tun["step"],
        "last": last if last["lat"] is not None else None,
        "position": position,
        "route_elapsed": (round(max(0.0, time.monotonic() - started))
                          if started is not None and sim_alive else None),
        "route_duration": sim["duration"] if sim_alive else None,
        "route_truncated": bool(sim_alive and sim["duration"] is not None and sim.get("truncated")),
    }


# ───────── bookmarks/recents ─────────
def _num(v, lim):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and -lim <= v <= lim  # NaN 比較永遠 False，也會被擋


def _valid_item(x):
    """書籤／最近使用的一筆：名稱是字串、座標是範圍內的數字。手改壞的項目（"25" 字串、NaN）原本會原樣回給網頁，
    最近使用裡有一筆壞的，之後每次 /api/set 去重時都 TypeError，位置明明設好了卻回報失敗"""
    return (isinstance(x, dict) and isinstance(x.get("name"), str)
            and _num(x.get("lat"), 90) and _num(x.get("lon"), 180))


MAX_CORRUPT_BACKUPS = 10  # 每個檔案最多留幾份 .corrupt-*：檔案一直被寫壞（每次內容都不同）時不會無限長


def _backup_corrupt(path, raw):
    """讀不懂的檔案先留一份 <檔名>.corrupt-<內容雜湊>，再讓後面的存檔覆蓋原檔。
    原本壞檔被當成空清單，下一次加書籤就把整份蓋掉、救不回來。同樣內容只備份一次（網頁每次載入都會讀）。
    用 O_EXCL 建檔：兩個請求同時讀到壞檔不會互相蓋寫，備份名稱已經是捷徑（symlink）也不會沿著寫到別處；
    權限 0600（書籤是常去的地點，macOS／Linux 不讓別的使用者讀）；寫到一半失敗就刪掉，下次再備份"""
    if not raw.strip():
        return
    bak = path.with_name(f"{path.name}.corrupt-{hashlib.sha1(raw).hexdigest()[:8]}")
    try:
        if os.path.lexists(bak):
            return
        if sum(q.name.startswith(path.name + ".corrupt-") for q in path.parent.iterdir()) >= MAX_CORRUPT_BACKUPS:
            print(f"{path.name} 的損毀備份已經有 {MAX_CORRUPT_BACKUPS} 份，這次不再備份")
            return
        fd = os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:  # 別的請求剛好先備份了同樣內容
        return
    except OSError as e:
        print(f"備份讀不懂的 {path.name} 失敗：{e}")
        return
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
    except OSError as e:
        bak.unlink(missing_ok=True)  # 不留半份：留著的話之後看到「已經備份過」就再也不備份
        print(f"備份讀不懂的 {path.name} 失敗：{e}")


def jload(path, strict=False, damaged=None):
    """書籤／最近使用是清單；檔案壞掉或被改成別的型別（例如 {}）都當成空的，不讓後面的迴圈出錯。
    記事本存檔會加 BOM，照樣讀得懂；讀不懂的檔案先備份再當成空的。
    strict：要「讀 → 改 → 寫」的呼叫者用。檔案存在但暫時讀不到（防毒或別的程式佔著、權限）時丟 OSError，
    不能當成空清單：原本下一步存檔就只剩新加的那一筆，整份書籤被蓋掉（12/10 r5）。檔案不存在仍回 []
    damaged（清單）：檔案有讀不懂的內容就把檔名加進去，讓畫面告訴使用者"""
    path = Path(path)

    def bad():
        _backup_corrupt(path, raw)
        if damaged is not None and raw.strip():
            damaged.append(path.name)

    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):  # 含 UnicodeDecodeError；巢狀過深是 RecursionError
        bad()
        return []
    if not isinstance(data, list):
        bad()
        return []
    items = [x for x in data if _valid_item(x)]
    if len(items) != len(data):  # 有手改壞的項目：下一次存檔會把它們丟掉，先留原檔
        bad()
    return items


JSAVE_RETRIES = 20  # × 0.05 秒 ≈ 1 秒


def _write_text_atomic(path, text):
    """先寫暫存檔再原子替換（含 Windows PermissionError 重試），避免寫一半當掉或舊程序未釋放檔鎖。"""
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)  # 第一次存檔，或程式開著時整個資料夾被刪掉
    try:
        tmp.write_text(text, encoding="utf-8")
        for n in range(JSAVE_RETRIES):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows：別的程序（網頁 GET、防毒、記事本、剛結束的 play）正開著原檔讀；等一下再試
                if n == JSAVE_RETRIES - 1:
                    raise
                time.sleep(0.05)
    except BaseException:
        tmp.unlink(missing_ok=True)  # 原檔沒動；寫一半的暫存檔不留
        raise


def jsave(path, data):
    """先寫暫存檔再換掉：寫到一半當掉的話，jload 讀到壞檔會當成空清單，下一次存書籤就把全部書籤蓋掉"""
    _write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


def _settings_file(strict=False):
    """設定檔原本的物件（含這版不認得的欄位）。壞掉或不是物件先備份一份 .corrupt-* 再當成 {}，
    跟書籤一樣：存檔前留得住手改壞的內容。strict 同 jload：檔案在但讀不到時丟 OSError，不要拿 {} 去覆蓋"""
    path = Path(SETTINGS)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError:
        if strict:
            raise
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))  # 記事本存的 BOM 也要讀得懂
    except (ValueError, RecursionError):
        _backup_corrupt(path, raw)
        return {}
    if not isinstance(data, dict):
        _backup_corrupt(path, raw)
        return {}
    return data


def load_settings():
    """讀設定；檔案不在、壞掉、型別不對的項目都用預設值（只認布林，"false" 字串不算關掉）"""
    data = _settings_file()
    return {k: data[k] if isinstance(data.get(k), bool) else v for k, v in SETTINGS_DEFAULT.items()}


def save_settings(b):
    """只收已知、型別正確的項目；未知或型別錯的直接擋掉，不寫進檔案（檔案裡原本不認得的欄位存檔時也丟掉，8cfe912）"""
    for k, v in b.items():
        if k not in SETTINGS_DEFAULT:
            raise ValueError(f"不認得的設定：{k}")
        if not isinstance(v, bool):
            raise ValueError(f"設定 {k} 要是 true／false")
    with _store_lock:  # 讀 → 改 → 寫整段鎖住：兩個請求同時存不會互相蓋掉
        raw = _settings_file(strict=True)
        cur = {k: raw[k] if isinstance(raw.get(k), bool) else v for k, v in SETTINGS_DEFAULT.items()}
        cur.update(b)
        jsave(SETTINGS, cur)
    return {"ok": True, "settings": cur}


def label(v, required=False):
    """書籤名稱／最近使用標籤：只收字串、去頭尾空白、最多 NAME_MAX 字（原本什麼型別都存進檔案）"""
    if isinstance(v, str):  # 控制字元（換行、NUL、ESC…）換成空白：清單顯示錯亂、匯出時也不是合法 XML 字元
        # 落單的 surrogate（JSON 的 "\ud800"）存檔時 UnicodeEncodeError：位置明明設好了卻回報失敗（12/10 r6）
        v = v.encode("utf-8", "replace").decode("utf-8")
        v = "".join(" " if ord(c) < 32 or 127 <= ord(c) < 160 else c for c in v)
    if not isinstance(v, str) or (required and not v.strip()):
        if required:
            raise ValueError("名稱不能是空的")
        return ""
    return v.strip()[:NAME_MAX].strip()


def coord(b, klat, klon):
    """從請求取出合法的 (lat, lon)；字串、布林、超出範圍都擋掉，不送進子程序也不寫進最近使用。"""
    lat, lon = b.get(klat), b.get(klon)
    for v in (lat, lon):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
            raise ValueError("座標格式錯誤")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("座標超出範圍")
    return float(lat), float(lon)


# ───────── HTTP ─────────
class H(BaseHTTPRequestHandler):
    timeout = 30  # 只管 socket 收送：宣稱的 body 沒送完就不動的連線，原本會永遠佔住一條執行緒

    def log_message(self, *a):
        pass

    def _local_only(self):
        """只接受本機頁面發的請求。伺服器以系統管理員身分執行；不檢查的話，任何網頁都能
        用表單／fetch 打 127.0.0.1 改手機位置（CSRF），或用 DNS rebinding 讀 /api/status。"""
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        # 重複的 Host／Origin／Sec-Fetch-* 只看第一個會被夾帶，一律拒絕
        single = all(len(self.headers.get_all(k, [])) <= 1
                     for k in ("Host", "Origin", "Sec-Fetch-Dest", "Sec-Fetch-Site"))
        host_ok = single and (self.headers.get("Host") or "").lower() in allowed
        if origin is None:
            # 瀏覽器的 fetch POST 一定帶 Origin；沒帶的 POST 只接受瀏覽器標明同源的
            origin_ok = self.command != "POST" or self.headers.get("Sec-Fetch-Site") == "same-origin"
        else:
            # 直接比整串：urlparse 遇到 "http://[::1" 這種壞網址會 ValueError，連線直接斷掉、沒有回應
            origin_ok = origin.lower() in {f"http://{h}" for h in allowed}
        # iframe 導覽和 <img> 這類 GET 不帶 Origin，上面擋不到，改看瀏覽器自己加的 Sec-Fetch-*（網頁改不了；curl 沒有就放行）：
        # 首頁不能被嵌進別人的網頁（點擊劫持：以為點的是別的東西，其實按到「清除」「開始移動」）；
        # /api/* 僅允許同源（same-origin）或未帶標頭（curl／本機腳本）
        embedded = (self.headers.get("Sec-Fetch-Dest") or "").lower() in (
            "iframe", "frame", "embed", "object", "fencedframe")
        api_site = self.headers.get("Sec-Fetch-Site")
        foreign_api = (urllib.parse.urlparse(self.path).path.startswith("/api/")
                       and api_site not in (None, "same-origin"))
        if host_ok and origin_ok and not embedded and not foreign_api:
            return True
        self._send(403, {"ok": False, "error": "forbidden"})
        return False

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8", "replace")  # 手改過的檔案裡可能有落單的 surrogate
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        # 不讓任何網頁嵌入（舊瀏覽器沒有 Sec-Fetch-Dest，靠這兩個擋）
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _body_size(self):
        """Content-Length 不合法（非數字、負數、超過上限、重複）或用了不支援的 Transfer-Encoding 回 None"""
        if self.headers.get("Transfer-Encoding") is not None or len(self.headers.get_all("Content-Length", [])) > 1:
            return None
        raw = (self.headers.get("Content-Length") or "0").strip()
        # 只收 ASCII 數字：int() 會吃 "+2"、"1_0"、全形數字，跟瀏覽器／代理的解讀不同（12/10 r3）
        # 長度也要擋：超過 4300 位數 int() 會丟 ValueError，連線直接斷掉
        if not (raw.isascii() and raw.isdigit()) or len(raw) > 20:
            return None
        n = int(raw)
        return n if n <= MAX_BODY else None

    def _body(self, n):
        try:
            b = json.loads(self.rfile.read(n).decode("utf-8-sig")) if n else {}
        except RecursionError as e:
            raise ValueError("請求 JSON 巢狀過深") from e
        if not isinstance(b, dict):  # 例如 [] 或 "x"：原本到 b.get 才 AttributeError，訊息看不懂
            raise ValueError("請求內容要是 JSON 物件")
        return b

    def do_GET(self):
        if not self._local_only():
            return None
        try:
            u = urllib.parse.urlparse(self.path)
            if u.path in ("/", "/index.html"):
                return self._send(200, (APP_DIR / "index.html").read_text(encoding="utf-8"), "text/html")
            if u.path == "/api/status":
                return self._send(200, status())
            if u.path == "/api/bookmarks":
                damaged = []
                try:
                    with _store_lock:  # 跟寫入排隊：Windows 上讀的時候開著檔，寫入的 os.replace 會被拒
                        data = {"bookmarks": jload(BOOKMARKS, True, damaged), "recents": jload(RECENTS, True, damaged)}
                except OSError as e:  # 暫時讀不到不等於沒有：回空清單的話，畫面上的書籤會整排消失
                    return self._send(200, {"ok": False, "error": f"書籤檔暫時讀不到（可能被其他程式佔用）：{e}"})
                return self._send(200, {**data, "damaged": damaged} if damaged else data)
            if u.path == "/api/settings":
                with _store_lock:
                    data = load_settings()
                return self._send(200, data)
            if u.path == "/api/search":
                q = urllib.parse.parse_qs(u.query).get("q", [""])[0].strip()[:200]
                if not q:
                    return self._send(200, {"ok": True, "results": []})
                try:
                    return self._send(200, {"ok": True, "results": geocode(q)})
                except Exception as e:  # noqa: BLE001
                    return self._send(200, {"ok": False, "results": [], "error": f"搜尋服務失敗：{e}"})
            return self._send(404, {"error": "not found"})
        except ConnectionError:  # 瀏覽器關分頁、重新整理：不是程式錯誤，也沒有人可以回了
            self.close_connection = True
            return None
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return self._send(500, {"ok": False, "error": "internal server error"})

    def do_POST(self):
        if not self._local_only():
            return None
        u = urllib.parse.urlparse(self.path)
        n = self._body_size()
        if n is None:
            self.close_connection = True  # body 沒讀，不能沿用這條連線
            return self._send(400, {"ok": False, "error": "bad request body"})
        try:
            b = self._body(n)
            if u.path == "/api/start":
                return self._send(200, start_tunnel())
            if u.path == "/api/select":
                return self._send(200, select_device(b.get("udid")))
            if u.path == "/api/set":
                lat, lon = coord(b, "lat", "lon")
                gen = bump_route_gen()  # 查路線期間改設定位置：查完的路線不能再把手機拉走
                r = set_location(lat, lon, gen)
                if r.get("ok") and not b.get("nudge"):  # 搖桿微調不灌爆「最近使用」
                    try:
                        with _store_lock:
                            rec = jload(RECENTS, strict=True)
                            rec = [x for x in rec if abs(x["lat"]-lat) > 1e-5 or abs(x["lon"]-lon) > 1e-5]
                            rec.insert(0, {"name": label(b.get("label")), "lat": lat, "lon": lon})
                            jsave(RECENTS, rec[:12])
                    except OSError as e:  # 位置已經設好：最近使用讀寫不了只少記一筆，不能回報「設定失敗」也不能蓋掉舊紀錄
                        print(f"最近使用存不了（{e}），這次不記")
                        r = {**r, "recents_saved": False}
                return self._send(200, r)
            if u.path == "/api/clear":
                return self._send(200, clear_location())
            if u.path == "/api/settings":
                return self._send(200, save_settings(b))
            if u.path == "/api/stop":
                bump_route_gen()
                stop_sim()
                return self._send(200, {"ok": True})
            if u.path == "/api/route":
                # 沒有起點或座標不合法的請求在拿號碼之前就擋掉：什麼都沒做，不能讓別的分頁查到一半的路線作廢
                # 每條新路線自己拿一個號碼：連按兩次「開始移動」時，先送出但比較晚查完的舊路線
                # 原本會蓋掉新路線（手機走舊路線、畫面卻畫新路線）（12/10 r7）
                chosen = b.get("slat") is not None
                start = coord(b, "slat", "slon") if chosen else current_pos()
                if start[0] is None:
                    return self._send(200, {"ok": False, "error": "沒有起點：先設定一次位置，或用「設為起點」"})
                end = coord(b, "elat", "elon")
                if _dist(start, end) < 1:  # 0 公尺的路線會停掉正在模擬的位置，馬上說「已抵達終點」；離馬路遠的地方還會走去馬路再折回來
                    return self._send(200, {"ok": False, "error": "起點和終點是同一個地方：請先在地圖上選別的終點"})
                if not tunnel_ready():  # 查路線最久要 30 秒，查完才說沒連線等於白等，起終點也白白送到外部服務
                    return self._send(200, {"ok": False, "error": "請先連線手機"})
                mode = b.get("mode", "walk")
                if not isinstance(mode, str) or mode not in ROUTERS:  # [] / {} 原本在 dict.get 丟 unhashable TypeError
                    mode = "walk"
                gen = bump_route_gen()
                coords = route_coords(start, end, mode)
                fallback = getattr(coords, "fallback", None)
                mps = {"walk": 1.4, "bike": 5.5, "drive": 13.9}[mode]
                res = play_route(_reach_ends(coords, start, end), mps, gen, start=None if chosen else start)
                if res.get("ok") and fallback:
                    res = {**res, "fallback": fallback}
                return self._send(200, res)
            if u.path == "/api/bookmarks/add":
                name, (lat, lon) = label(b.get("name"), required=True), coord(b, "lat", "lon")
                with _store_lock:
                    bm = [x for x in jload(BOOKMARKS, strict=True) if x["name"] != name]
                    bm.append({"name": name, "lat": lat, "lon": lon})
                    jsave(BOOKMARKS, bm)
                return self._send(200, {"ok": True})
            if u.path == "/api/bookmarks/del":
                name = b.get("name")  # 刪除照原樣比對：舊檔裡可能有沒去空白的名稱
                with _store_lock:
                    bm = jload(BOOKMARKS, strict=True)
                    keep = [x for x in bm if x["name"] != name]
                    if len(keep) != len(bm):  # 刪不存在的名稱：不重寫檔案，回 removed=0 讓前端分得出來
                        jsave(BOOKMARKS, keep)
                return self._send(200, {"ok": True, "removed": len(bm) - len(keep)})
        except ValueError as e:
            return self._send(400, {"ok": False, "error": str(e)})
        except TimeoutError as e:
            self.close_connection = True  # body 沒讀完，不能沿用這條連線
            return self._send(408, {"ok": False, "error": str(e)})
        except ConnectionError:  # 同 do_GET；動作（設定位置、停止…）已經做完，只是回應送不出去
            self.close_connection = True
            return None
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            return self._send(500, {"ok": False, "error": str(e)})
        return self._send(404, {"error": "not found"})


class Server(ThreadingHTTPServer):
    # Windows 的 SO_REUSEADDR 允許兩個程式同時聽同一個 port：FakeGPS 開兩次都會「成功」，請求隨機落到其中一個，
    # 畫面一下已連線一下未連線。Windows 不設也能在關掉後馬上重開；其他系統要設（TIME_WAIT）
    allow_reuse_address = not IS_WIN
    request_queue_size = 128  # 標準庫預設 5：幾個分頁同時重新整理就可能排不進去，連線被重設

    def handle_error(self, request, client_address):
        """瀏覽器開了連線又重設（關分頁、預先連線）不是程式錯誤，不在視窗裡印 traceback；其他例外照舊印出來"""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def _on_console_close(srv, done):
    """Windows 按視窗右上角的 X（或登出、關機）不會變成 KeyboardInterrupt，程序直接被系統收掉，
    「關閉程式時恢復真實位置」就沒送出去。這裡攔下來照正常流程關；系統最多等 5 秒左右。回傳處理函式（要留著參照）"""
    def handler(event):
        if event not in (2, 5, 6):  # CTRL_CLOSE／LOGOFF／SHUTDOWN；Ctrl+C 照舊走 KeyboardInterrupt
            return False
        srv.shutdown()  # serve_forever 回來後，main 的 finally 會恢復位置並收掉子程序
        done.wait(20)  # 這個函式一返回，程序就被系統結束
        return True
    fn = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(handler)
    _k32.SetConsoleCtrlHandler(fn, True)
    return fn


def _on_terminal_close():
    """macOS／Linux 關掉終端機視窗（SIGHUP）、系統關機或 kill（SIGTERM）：原本程序直接結束，位置沒恢復、tunnel 留在背景。
    改成跟 Ctrl+C 一樣走 main 的 finally。shell 和系統可能各送一次：第一次之後就忽略，不然會打斷正在恢復的位置"""
    sigs = [s for s in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(s) != signal.SIG_IGN]  # nohup 開的照樣留著跑

    def handler(num, frame):
        for s in sigs:
            signal.signal(s, signal.SIG_IGN)
        raise KeyboardInterrupt
    for s in sigs:
        signal.signal(s, handler)


def main():
    try:
        srv = Server(("127.0.0.1", PORT), H)
    except OSError as e:
        print(f"FakeGPS 沒有啟動：127.0.0.1:{PORT} 已經被佔用（{e}）。\n"
              f"可能已經開著一個 FakeGPS：請用 http://127.0.0.1:{PORT}/，或先關掉那個視窗再開。")
        return 1
    done = threading.Event()
    keep = _on_console_close(srv, done) if IS_WIN else None
    if not IS_WIN:
        _on_terminal_close()
    url = f"http://127.0.0.1:{PORT}/"
    print(f"FakeGPS 伺服器: {url}  (OS: {platform.system()})")
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("關閉中…")
    finally:
        try:
            shutdown(final=True)
            srv.server_close()
        finally:
            done.set()
            if keep:
                _k32.SetConsoleCtrlHandler(keep, False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
