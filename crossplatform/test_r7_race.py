"""2026-12-10 第七輪：高頻切換路線的取消競態（伺服器與網頁兩端）、網頁斷線時的提示與按鈕恢復。
只用標準庫、不接手機、不連網（路線服務換成假資料）。
執行：cd crossplatform && py -m unittest test_r7_race -v
另有無頭瀏覽器實測（需要本機已有的 playwright，不列入依賴）：py devtools/ui_check.py"""
import json
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import app
from test_r6_edges import FakeProc, StateTest

HERE = Path(__file__).resolve().parent
# 短路線（幾十公尺）：不會碰到點數上限，終點就是 _last
A = {"slat": 25.0, "slon": 121.5, "elat": 25.0003, "elon": 121.5003}
B = {"slat": 25.0, "slon": 121.5, "elat": 24.9997, "elon": 121.4997}


def spawned(cmd):
    proc = FakeProc()
    app._sim.update(proc=proc)
    return proc


class RouteRaceTest(StateTest):
    def setUp(self):
        super().setUp()
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        p = mock.patch.object(app, "_spawn_sim", side_effect=spawned)
        self.spawn = p.start()
        self.addCleanup(p.stop)

    def test_older_route_finishing_later_does_not_override_newer(self):
        state = {"inner": None}

        def lookup(s, e, m):
            if e == (25.0003, 121.5003) and state["inner"] is None:  # 舊路線 A 查到一半，使用者又按了 B
                state["inner"] = self.post("/api/route", B)
            return [s, e]
        with mock.patch.object(app, "route_coords", side_effect=lookup):
            old = self.post("/api/route", A)
        self.assertTrue(state["inner"]["ok"])
        self.assertFalse(old["ok"])
        self.assertTrue(old.get("superseded"))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual([app._last["lat"], app._last["lon"]], list(state["inner"]["path"][-1]))  # 手機上是新路線的終點
        self.assertAlmostEqual(app._last["lat"], 24.9997, places=9)

    def test_set_location_while_looking_up_cancels_the_route(self):
        def lookup(s, e, m):
            with mock.patch.object(app, "run", return_value=(0, "", "")):
                self.assertTrue(self.post("/api/set", {"lat": 1.5, "lon": 2.5, "label": "家"})["ok"])
            return [s, e]
        with mock.patch.object(app, "route_coords", side_effect=lookup):
            r = self.post("/api/route", A)
        self.assertFalse(r["ok"])
        self.assertEqual(self.spawn.call_count, 1)  # 只有設定位置那一次
        self.assertEqual((app._last["lat"], app._last["lon"]), (1.5, 2.5))

    def test_bad_set_does_not_cancel_the_pending_route(self):
        def lookup(s, e, m):
            self.assertFalse(self.post("/api/set", {"lat": "x", "lon": 2})["ok"])
            return [s, e]
        with mock.patch.object(app, "route_coords", side_effect=lookup):
            self.assertTrue(self.post("/api/route", A)["ok"])

    def test_many_rapid_routes_in_threads_only_the_last_plays(self):
        n, results, started = 12, {}, []

        def lookup(s, e, m):
            i = int(round((e[1] - 121.5) * 1e5))
            started[i].set()
            time.sleep((n - i) * 0.02)  # 越早按的查越久
            return [s, e]

        def go(i):
            results[i] = self.post("/api/route", {"slat": 25.0, "slon": 121.499, "elat": 25.0, "elon": 121.5 + i / 1e5})
        started = [threading.Event() for _ in range(n)]
        threads = []
        with mock.patch.object(app, "route_coords", side_effect=lookup):
            for i in range(n):
                t = threading.Thread(target=go, args=(i,))
                t.start()
                threads.append(t)
                self.assertTrue(started[i].wait(5))  # 確定這一個已經拿到號碼才按下一個
            for t in threads:
                t.join(10)
        self.assertEqual([i for i in range(n) if results[i]["ok"]], [n - 1])
        self.assertTrue(all(results[i].get("superseded") for i in range(n - 1)))
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual([app._last["lat"], app._last["lon"]], list(results[n - 1]["path"][-1]))
        self.assertAlmostEqual(app._last["lon"], 121.5 + (n - 1) / 1e5, places=9)

    def test_route_gen_bump_is_atomic(self):
        before = app._route["gen"]
        ts = [threading.Thread(target=lambda: [app.bump_route_gen() for _ in range(2000)]) for _ in range(8)]
        old = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)  # 盡量讓執行緒在 += 中間切換
        self.addCleanup(sys.setswitchinterval, old)
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(app._route["gen"] - before, 16000)


PAGE_HARNESS = r"""
const fs=require('fs'),html=fs.readFileSync(process.argv[1],'utf8');
const src=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
const any=()=>new Proxy(function(){},{get:(t,k)=>k===Symbol.toPrimitive?()=>'1':k===Symbol.iterator?undefined:k in t?t[k]:(t[k]=any()),apply:()=>any(),set:(t,k,v)=>{t[k]=v;return true;}});
const els={},document={querySelector:s=>els[s]??=any(),querySelectorAll:()=>[],createElement:any,addEventListener(){},activeElement:any()};
let reply=()=>({bookmarks:[],recents:[]});const pend=[];
const fetch=async(p,o)=>{const r=reply(p,o);if(r instanceof Error)throw r;if(r==='wait')return {json:()=>new Promise(res=>pend.push(res))};return {json:async()=>r};};
const tick=()=>new Promise(r=>setImmediate(r));
const run=new Function('document','L','fetch','setInterval','setTimeout','clearTimeout','prompt','Option',
  src+';return {pick,refresh};');
const route=(km)=>({ok:true,path:[[25,121.5],[25.1,121.6]],distance_m:km*1000,duration_s:1,truncated:false});
(async()=>{
  const out={};const pg=run(document,any(),fetch,()=>0,()=>0,()=>0,()=>'家',any());await tick();
  pg.pick(25.1,121.6,'終點');
  // 1. 連按兩次開始：新的先回來、舊的晚回來
  reply=p=>p==='/api/route'?'wait':{};
  const g1=els['#b-go'].onclick(),g2=els['#b-go'].onclick();await tick();
  pend[1](route(1));await g2;pend[0](route(9));await g1;
  out.meta=els['#route-meta'].textContent;
  // 2. 查路線時按停止：回應晚到不能重新開始畫面
  pend.length=0;els['#route-meta'].textContent='';
  const g3=els['#b-go'].onclick();await tick();
  reply=()=>({ok:true});await els['#b-stop'].onclick();reply=p=>p==='/api/route'?'wait':{};
  pend[0](route(5));await g3;out.afterStop=els['#route-meta'].textContent;
  // 3. 程式關掉：refresh 不丟例外、顯示提示
  reply=()=>new Error('Failed to fetch');let threw=false;try{await pg.refresh();}catch(e){threw=true;}
  out.refreshThrew=threw;out.hint=els['#hint'].textContent;out.conn=els['#b-conn'].disabled;
  // 4. 連線途中程式關掉：按鈕恢復、顯示錯誤
  await els['#b-conn'].onclick().catch(e=>{out.connThrew=String(e);});
  out.connText=els['#b-conn'].textContent;out.err=els['#err-msg'].textContent;out.errHidden=els['#err'].hidden;
  // 5. 開始移動時程式關掉：顯示失敗而不是未接住的例外
  await els['#b-go'].onclick().catch(e=>{out.goThrew=String(e);});out.toast=els['#toast'].textContent;
  console.log(JSON.stringify(out));process.exit(0);
})().catch(e=>{console.error(e);process.exit(1);});
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能跑網頁程式")
class PageRaceTest(unittest.TestCase):
    def test_stale_route_responses_and_server_down(self):
        p = subprocess.run(["node", "-e", PAGE_HARNESS, str(HERE / "index.html")], capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        r = json.loads(p.stdout)
        self.assertTrue(r["meta"].startswith("1.00 km"), r["meta"])  # 原本晚回來的舊路線（9 km）蓋掉畫面
        self.assertEqual(r["afterStop"], "")
        self.assertFalse(r["refreshThrew"])
        self.assertIn("連不到 FakeGPS 程式", r["hint"])
        self.assertTrue(r["conn"])
        self.assertNotIn("connThrew", r)
        self.assertEqual(r["connText"], "🔌 連線手機")  # 原本永遠停在「連線中…」
        self.assertEqual(r["err"], "連不到 FakeGPS 程式")
        self.assertFalse(r["errHidden"])
        self.assertNotIn("goThrew", r)
        self.assertEqual(r["toast"], "失敗：連不到 FakeGPS 程式")


if __name__ == "__main__":
    unittest.main()
