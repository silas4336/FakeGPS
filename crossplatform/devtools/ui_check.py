"""無頭瀏覽器實測網頁（不接手機、不連網）：XSS 跳脫、連按開始移動、斷線提示與重連、0 console error、0 殘留程序。

  py devtools/ui_check.py            # 全部過印 ok，結束碼 0；失敗印出原因，結束碼 1

需要本機已有的 Python playwright 與它的 chromium（不列入 requirements.txt，不會自動安裝）。
伺服器跑在子程序：假 pymobiledevice3、狀態檔放暫存資料夾、地址搜尋和路線服務換成假資料，
Leaflet 和地圖圖磚在瀏覽器端攔下改成假物件，所以整個過程沒有任何對外連線。
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
EVIL = ['<img src=x onerror="window.__xss=1">', '<script>window.__xss=2</script>', '"><svg onload=window.__xss=3>']
SLOW, FAST = (25.01, 121.51), (25.02, 121.52)  # 先按的路線查比較久

# 子程序：等同 fake_server.py，但狀態目錄由參數指定、搜尋／路線不連網；狀態目錄出現 stop 檔就照正常關閉流程收掉 tunnel 和模擬程序。
# 不用 stdin 當關閉訊號：stdin 是 pipe 時，app.run 開的 pymobiledevice3 子程序會繼承它，在 Windows 上卡到逾時（12/11 實測）
CHILD = r"""
import json, os, sys, threading, time
from pathlib import Path
here, port, state = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
os.environ["PYTHONPATH"] = os.pathsep.join([str(here / "devtools" / "fake_pmd3"), os.environ.get("PYTHONPATH", "")])
sys.path.insert(0, str(here))
import app
app.STATE_DIR = state
app.BOOKMARKS, app.RECENTS, app.ROUTE_GPX, app.SETTINGS = (state / n for n in ("bookmarks.json", "recents.json", "route.gpx", "settings.json"))
app.PORT = port
app.webbrowser.open = lambda *a, **k: None
evil = json.loads(sys.argv[4])
app.geocode = lambda q, limit=8: [{"name": n, "label": n + " · <b>label</b>", "lat": 25.0 + i / 100, "lon": 121.5} for i, n in enumerate(evil)]
slow = tuple(json.loads(sys.argv[5]))
def route_coords(start, end, mode):
    time.sleep(1.5 if tuple(end) == slow else 0.2)
    return [tuple(start), tuple(end)]
app.route_coords = route_coords
def watch():
    while not (state / "stop").exists():
        time.sleep(0.1)
    (state / "stop").unlink()
    app.shutdown()
    os._exit(0)
threading.Thread(target=watch, daemon=True).start()
app.main()
"""

LEAFLET_STUB = """
(()=>{const obj=()=>{const o={_ll:null,on(){return o},addTo(){return o},remove(){o.removed=true;return o},setView(){return o},panTo(){return o},
  fitBounds(){return o},setLatLng(ll){o._ll=ll;return o},getLatLng(){const p=o._ll||[0,0];return {lat:p[0],lng:p[1]}},getBounds(){return o},addLayer(){return o}};return o;};
window.__lines=[];
window.L={map:()=>obj(),tileLayer:()=>obj(),control:{layers:()=>obj()},marker:ll=>{const o=obj();o._ll=ll;return o},circleMarker:()=>obj(),
  polyline:p=>{const o=obj();o.path=p;window.__lines.push(o);return o}};})();
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def children_of(pid):
    """還活著、父程序是 pid 的程序（伺服器開的 tunnel／模擬程序）"""
    if sys.platform == "win32":
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"Get-CimInstance Win32_Process -Filter 'ParentProcessId={pid}' | ForEach-Object {{ \"$($_.ProcessId) $($_.CommandLine)\" }}"],
                             capture_output=True, encoding="utf-8", errors="replace", timeout=60).stdout
    else:
        out = subprocess.run(["ps", "-o", "pid=,ppid=,args=", "-A"], capture_output=True, text=True, timeout=60).stdout
        out = "\n".join(line for line in out.splitlines() if line.split()[1:2] == [str(pid)])
    return [line for line in out.splitlines() if line.strip()]


class Server:
    def __init__(self, port, state):
        self.state = state
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "USERPROFILE": str(state), "HOME": str(state),
               "FAKE_TUNNEL": "ok", "FAKE_LOG": str(state / "pmd3.log")}
        self.p = subprocess.Popen([sys.executable, "-c", CHILD, str(HERE.parent), str(port), str(state), json.dumps(EVIL), json.dumps(SLOW)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                return
            except OSError:
                if self.p.poll() is not None:
                    raise RuntimeError("伺服器沒起來：" + self.p.stderr.read().decode("utf-8", "replace"))
                time.sleep(0.1)
        raise RuntimeError("伺服器 20 秒內沒開始聽 port")

    def close(self):
        """跟使用者關程式一樣走 shutdown()；回傳關完之後還留著的子程序"""
        pid = self.p.pid
        (self.state / "stop").write_text("")
        try:
            self.p.wait(30)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
            return ["伺服器 30 秒內沒關掉"] + children_of(pid)
        return children_of(pid)


def main():
    fails, console, pageerr, external = [], [], [], []
    down = {"on": False}

    def check(cond, what):
        if not cond:
            fails.append(what)

    with tempfile.TemporaryDirectory(prefix="fakegps-ui-") as tmp, sync_playwright() as pw:
        state, port = Path(tmp), free_port()
        base = f"http://127.0.0.1:{port}"
        srv = Server(port, state)
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()

            def on_console(m):
                # 伺服器關掉那段，瀏覽器本身會記「Failed to load resource」：那是預期的，頁面程式的例外另外看 pageerror
                if m.type == "error" and not (down["on"] and "Failed to load resource" in m.text):
                    console.append(m.text)

            def outside(route):
                url = route.request.url
                if url.startswith(base):
                    return route.continue_()
                external.append(url)
                if url.endswith("leaflet.js"):
                    return route.fulfill(status=200, content_type="application/javascript", body=LEAFLET_STUB)
                return route.fulfill(status=200, content_type="text/css" if url.endswith(".css") else "text/plain", body="")
            page.on("console", on_console)
            page.on("pageerror", lambda e: pageerr.append(str(e)))
            page.on("dialog", lambda d: d.accept("書籤"))
            page.route("**/*", outside)

            # 1. XSS：書籤、最近使用、搜尋結果的名稱都要當純文字
            for n in EVIL:
                r = page.request.post(f"{base}/api/bookmarks/add", data={"name": n, "lat": 25.0, "lon": 121.5}, headers={"Origin": base})
                check(r.ok and r.json().get("ok"), f"書籤加不進去：{n} {r.status}")
            page.goto(base + "/")
            page.wait_for_function("document.querySelectorAll('#bm .chip').length===3", timeout=10000)
            check(page.inner_text("#bm").count("📍") == 3, "書籤沒有 3 個")
            for n in EVIL:
                check(page.locator("#bm .chip span", has_text=n).count() == 1, f"書籤名稱沒原樣顯示：{n}")
            page.fill("#q", "evil")
            page.wait_for_function("document.querySelectorAll('#results > *').length===3", timeout=10000)

            # 2. 連線（假 tunnel）
            page.wait_for_function("!document.querySelector('#b-conn').disabled", timeout=15000)
            page.click("#b-conn")
            page.wait_for_function("document.querySelector('#hint').textContent.includes('可以設定位置')", timeout=20000)
            check(page.inner_text("#b-conn") == "🔌 連線手機", "連線後按鈕文字沒恢復")

            # 從搜尋結果選惡意名稱再設定位置：名稱進「最近使用」
            page.locator("#results > *").first.click()
            page.click("#b-set")
            page.wait_for_function("document.querySelectorAll('#rc .chip').length>=1", timeout=10000)
            check(EVIL[0] in page.inner_text("#rc"), "最近使用沒顯示原名稱")
            injected = page.evaluate("""()=>({xss:window.__xss,
                tags:document.querySelectorAll('#bm img,#bm script,#bm svg,#rc img,#rc script,#rc svg,#results img,#results script,#results svg,#results b').length})""")
            check(injected == {"xss": None, "tags": 0}, f"名稱被當成 HTML：{injected}")

            # 3. 連按開始移動：先按的路線查比較久、比較晚回來，畫面和手機都要是後按的那條
            page.evaluate(f"pick({SLOW[0]},{SLOW[1]},'慢')")
            page.click("#b-go")
            page.wait_for_timeout(100)
            page.evaluate(f"pick({FAST[0]},{FAST[1]},'快')")
            page.click("#b-go")
            page.wait_for_timeout(2500)  # 等慢的那條也回來
            lines = page.evaluate("window.__lines.filter(l=>!l.removed).map(l=>l.path[l.path.length-1])")
            check(lines == [list(FAST)], f"畫面上的路線不對：{lines}")
            gpx = (state / "route.gpx").read_text(encoding="utf-8")
            check(f'lat="{FAST[0]:.7f}" lon="{FAST[1]:.7f}"' in gpx.split("<trkpt")[-1], "手機上的路線不是後按的那條")
            plays = [json.loads(x) for x in (state / "pmd3.log").read_text(encoding="utf-8").splitlines()]
            plays = [c for c in plays if c[:4] == ["developer", "dvt", "simulate-location", "play"]]
            check(len(plays) == 1, f"路線送出 {len(plays)} 次（應該只有 1 次）")
            page.click("#b-stop")
            page.wait_for_function("document.querySelector('#b-stop').hidden", timeout=5000)

            # 版面：390px 寬時提示用得到整個寬度、勾選框跟文字同一行、方向鍵不蓋住面板、沒有橫向捲動
            size = page.viewport_size
            page.set_viewport_size({"width": 390, "height": 844})
            box = page.evaluate("""()=>{toast('失敗：'+'很長的錯誤訊息'.repeat(8),false);const r=s=>document.querySelector(s).getBoundingClientRect();
                const c=r('#restore-exit'),t=document.createRange();t.selectNodeContents(document.querySelector('#restore-exit').parentNode.lastChild);const l=t.getBoundingClientRect();
                return {toast:r('#toast').width,left:r('#toast').left,sameLine:c.top<l.bottom&&l.top<c.bottom&&c.right<=l.left+8,
                    gap:r('#panel').top-r('#pad').bottom,wide:document.documentElement.scrollWidth}}""")
            check(box["toast"] > 300 and box["left"] >= 0, f"390px 時提示被擠成窄窄一條：{box}")
            check(box["sameLine"], f"「關閉程式時恢復真實位置」的勾選框跟文字分成兩行：{box}")
            check(box["gap"] >= 0 and box["wide"] <= 390, f"390px 版面重疊或超出：{box}")
            page.set_viewport_size(size)

            # 4. 程式關掉：提示、按鈕停用、按清除／開始移動不丟例外
            down["on"] = True
            left = srv.close()
            check(left == [], f"關程式後還留著子程序：{left}")
            page.wait_for_function("document.querySelector('#hint').textContent.includes('連不到 FakeGPS 程式')", timeout=10000)
            check(page.is_disabled("#b-conn"), "伺服器關掉時連線按鈕沒停用")
            page.click("#b-clear")
            page.wait_for_function("document.querySelector('#toast').textContent.includes('連不到 FakeGPS 程式')", timeout=5000)
            page.evaluate(f"pick({FAST[0]},{FAST[1]},'快')")
            page.click("#b-go")
            page.wait_for_function("document.querySelector('#toast').textContent==='失敗：連不到 FakeGPS 程式'", timeout=5000)
            # 送出位置：要提示失敗（原本 toast 空白、丟頁面例外）
            page.evaluate("document.querySelector('#toast').textContent=''")
            page.click("#b-set")
            page.wait_for_function("document.querySelector('#toast').textContent==='失敗：連不到 FakeGPS 程式'", timeout=5000)
            # 切「關閉程式時恢復真實位置」：沒存成就要還原勾選並提示（原本畫面改了、設定沒存）
            before = page.is_checked("#restore-exit")
            page.evaluate("document.querySelector('#toast').textContent=''")
            page.click("#restore-exit")
            page.wait_for_function("document.querySelector('#toast').textContent==='連不到 FakeGPS 程式'", timeout=5000)
            check(page.is_checked("#restore-exit") == before, "斷線時切設定，勾選沒有還原")
            # 斷線期間畫面跟伺服器不一致（例如別的分頁改過）：恢復後要以伺服器為準
            page.evaluate("document.querySelector('#restore-exit').checked=!document.querySelector('#restore-exit').checked")

            # 5. 重開程式：頁面不用重新整理就恢復，能再連線
            srv = Server(port, state)
            page.wait_for_timeout(300)  # 重開前失敗的請求，console 事件可能晚一點才送到：先收完再切回「不准有 error」
            down["on"] = False
            page.wait_for_function("!document.querySelector('#hint').textContent.includes('連不到')", timeout=10000)
            srv_restore = page.evaluate("fetch('/api/settings').then(r=>r.json())")["restore_on_exit"]
            page.wait_for_function(f"document.querySelector('#restore-exit').checked==={'true' if srv_restore else 'false'}", timeout=5000)
            page.wait_for_function("!document.querySelector('#b-conn').disabled", timeout=20000)
            page.click("#b-conn")
            page.wait_for_function("document.querySelector('#hint').textContent.includes('可以設定位置')", timeout=20000)
            check(page.evaluate("window.__xss") is None, "重連後 XSS 旗標被設了")
        except Exception as e:  # 等不到畫面：記下當時畫面上的提示，照樣往下收掉伺服器、檢查殘留程序
            seen = page.evaluate("""()=>['#hint','#toast','#err-msg','#err-detail','#t-dev','#t-tun']
                .map(s=>s+'='+JSON.stringify(document.querySelector(s).textContent)).join(' ')""")
            fails.append(f"{type(e).__name__}: {str(e).splitlines()[0]}｜{seen}")
        finally:
            browser.close()
            left = srv.close()
        check(left == [], f"最後關程式後還留著子程序：{left}")
        check(external and all("unpkg.com" in u for u in external), f"有攔到非 Leaflet 的外部請求：{sorted(set(external))}")

    check(console == [], f"console error：{console}")
    check(pageerr == [], f"頁面例外：{pageerr}")
    if fails:
        print("FAIL")
        for f in fails:
            print(" -", f)
        return 1
    print(f"ok（console error 0、頁面例外 0、殘留程序 0、攔下外部請求 {len(external)} 個，全是 Leaflet）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
