"""2026-12-23 第九輪：網頁連點競態、座標輸入解析、路線中途斷線與錯誤處理。
只用標準庫、不接手機、不連網；子程序都是假物件。執行：cd crossplatform && py -m unittest test_r9_burn -v"""
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import app
from test_r6_edges import FakeProc, StateTest

HERE = Path(__file__).resolve().parent

# 用 node 跑 index.html 的程式；各測試的劇本接在後面，把結果寫進 out。
# reply(path, body) 回 'wait' 時請求會停住，之後用 pend[i].res(回應) 放行；sent 是送出的 POST
PAGE = r"""
const fs=require('fs'),html=fs.readFileSync(process.argv[1],'utf8');
const src=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
const any=()=>new Proxy(function(){},{get:(t,k)=>k===Symbol.toPrimitive?()=>'1':k===Symbol.iterator?undefined:k in t?t[k]:(t[k]=any()),apply:()=>any(),set:(t,k,v)=>{t[k]=v;return true;}});
const made=[],els={},document={querySelector:s=>els[s]??=any(),querySelectorAll:()=>[],createElement:()=>{const e=any();made.push(e);return e;},addEventListener(){},activeElement:any()};
const ST={os:'Windows',device_connected:true,device_name:'x',devices:[],tunnel_up:true,simulating:true,last:null,route_duration:null};
const BASE={'/api/status':ST,'/api/bookmarks':{bookmarks:[],recents:[]},'/api/settings':{restore_on_exit:true}};
let reply=()=>undefined;const pend=[],sent=[];
const fetch=async(p,o)=>{const body=o&&o.body?JSON.parse(o.body):null;if(o&&o.method==='POST')sent.push({p,body});
  const r=reply(p,body)??BASE[p]??{ok:true};if(r instanceof Error)throw r;
  if(r==='wait')return {json:()=>new Promise(res=>pend.push({p,body,res}))};return {json:async()=>r};};
const tick=async()=>{for(let i=0;i<5;i++)await new Promise(r=>setImmediate(r));};
const run=new Function('document','L','fetch','setInterval','setTimeout','clearTimeout','prompt','Option',
  src+';return {pick,nudge,refresh,loadBM,sendNudge,doSearch,getPicked:()=>picked,running:()=>!!run};');
const map0=any(),ticks=[];
const route={ok:true,path:[[25,121.5],[25.1,121.6]],distance_m:1000,duration_s:1000,truncated:false};
(async()=>{const out={},pg=run(document,map0,fetch,f=>ticks.push(f),()=>0,()=>0,()=>'家',any());await tick();
"""
PAGE_END = r"""
console.log(JSON.stringify(out));process.exit(0);})().catch(e=>{console.error(e);process.exit(1);});
"""


@unittest.skipUnless(shutil.which("node"), "需要 node 才能跑網頁程式")
class PageCase(unittest.TestCase):
    def page(self, script):
        p = subprocess.run(["node", "-e", PAGE + script + PAGE_END, str(HERE / "index.html")],
                           capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)


class ClickRaceTest(PageCase):
    def test_queued_nudge_is_not_sent_after_clear_or_set(self):
        """搖桿排隊中的最後一點，在按了清除／設定之後才送出，手機又被拉回假位置"""
        for btn, path in (("#b-clear", "/api/clear"), ("#b-set", "/api/set"), ("#b-stop", "/api/stop")):
            with self.subTest(btn):
                r = self.page("""
  pg.pick(25,121.5,'家');await pg.refresh();
  reply=(p,b)=>p==='/api/set'&&b.nudge?'wait':undefined;
  pg.nudge(1,0);pg.nudge(1,0);await tick();          // 一個在途、一個排隊
  await els['%s'].onclick();pend[0].res({ok:true});await tick();
  out.sent=sent.map(x=>x.p+(x.body&&x.body.nudge?'#nudge':''));""" % btn)
                self.assertEqual(r["sent"], ["/api/set#nudge", path])

    def test_arrow_key_right_after_clear_does_not_simulate_again(self):
        r = self.page("""
  pg.pick(25,121.5,'家');await pg.refresh();
  reply=p=>p==='/api/status'?'wait':undefined;         // 清除成功了，狀態還沒更新
  els['#b-clear'].onclick();await tick();pg.nudge(1,0);await tick();out.sent=sent.map(x=>x.p);""")
        self.assertEqual(r["sent"], ["/api/clear"])

    def test_setting_a_fixed_position_ends_the_running_route_on_screen(self):
        """路線走到一半按「設定」：模擬還在（固定位置），畫面卻一直演到「已抵達終點」、搖桿也送不出去"""
        r = self.page("""
  pg.pick(25.1,121.6,'終點');reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000}:undefined;
  await els['#b-go'].onclick();await tick();out.before=pg.running();
  reply=()=>undefined;await els['#b-set'].onclick();await tick();out.after=pg.running();
  sent.length=0;pg.nudge(1,0);await tick();out.nudges=sent.length;""")
        self.assertEqual(r, {"before": True, "after": False, "nudges": 1})

    def test_status_asked_before_the_route_started_does_not_end_it(self):
        r = self.page("""
  pg.pick(25.1,121.6,'終點');let n=0;
  reply=p=>p==='/api/route'?route:p==='/api/status'?(n++?{...ST,route_duration:1000}:'wait'):undefined;
  const old=pg.refresh();await tick();await els['#b-go'].onclick();await tick();
  pend[0].res({...ST,simulating:false});await old;out.running=pg.running();""")
        self.assertTrue(r["running"])

    def test_connect_button_stays_disabled_while_connecting(self):
        r = self.page("""
  reply=p=>p==='/api/start'?'wait':p==='/api/status'?{...ST,tunnel_up:false,simulating:false,step:'tunnel'}:undefined;
  const c=els['#b-conn'].onclick();await tick();await pg.refresh();out.during=els['#b-conn'].disabled;
  pend[0].res({ok:false,step:'tunnel',error:'x'});await c;await tick();out.after=els['#b-conn'].disabled;""")
        self.assertEqual(r, {"during": True, "after": False})

    def test_failed_stop_is_not_reported_as_stopped(self):
        r = self.page("""
  pg.pick(25.1,121.6,'終點');reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000}:undefined;
  await els['#b-go'].onclick();await tick();
  reply=()=>new Error('down');await els['#b-stop'].onclick();await tick();
  out.toast=els['#toast'].textContent;out.running=pg.running();""")
        self.assertIn("連不到 FakeGPS 程式", r["toast"])
        self.assertTrue(r["running"])


class CoordInputTest(PageCase):
    """座標欄原本用 parseFloat：「25°02'」變成 25、「121.5W」丟掉西經，位置默默送錯"""

    GOOD = [
        ("25.0338", "121.5645", 25.0338, 121.5645),
        ("２５．０３３８", "１２１．５６４５", 25.0338, 121.5645),
        ("−33.8568", "151.2153", -33.8568, 151.2153),
        ("25°02'01.7\"N", "121°33'52.2\"E", 25.033806, 121.5645),
        ("25°02′01.7″N", "121°33′52.2″W", 25.033806, -121.5645),
        ("25度2分1.7秒", "東經121度33分52.2秒", 25.033806, 121.5645),
        ("33.8568 S", "W 70.5", -33.8568, -70.5),
        ("25.0338, 121.5645", "", 25.0338, 121.5645),
        ("25.0338, 121.5645", "139.7", 25.0338, 121.5645),  # 整串貼進緯度欄，經度欄還留著上一個地點
        ("", "(25.0338，121.5645)", 25.0338, 121.5645),
        ("25°02'01.7\"N 121°33'52.2\"E", "", 25.033806, 121.5645),
        ("121.5645E, 25.0338N", "", 25.0338, 121.5645),
        ("https://www.google.com/maps/place/X/@25.0300,121.5000,17z/data=!3m1!4b1!4m6!3m5!1s0x1:0x2!8m2!3d25.0338!4d121.5645!16z", "", 25.0338, 121.5645),
        ("https://www.google.com/maps/@25.0338,121.5645,15z?entry=ttu", "", 25.0338, 121.5645),
        ("https://www.google.com/maps/search/?api=1&query=25.0338%2C121.5645", "", 25.0338, 121.5645),
        ("https://maps.google.com/?q=-33.8568,+151.2153", "", -33.8568, 151.2153),
    ]
    BAD = [("25.0338abc", "121.5"), ("25°70'", "121.5"), ("25.03E", "121.5"), ("-25.03N", "121.5"), ("", ""), ("25.0338", ""),
           ("1,2,3", "4"), ("https://maps.app.goo.gl/AbCd123", "121.5"), ("91", "0"), ("0", "180.1"), ("NaN", "Infinity")]

    def send(self, cases):
        return self.page("""
  document.querySelector('#lat');document.querySelector('#lon');
  for(const [a,b] of %s){sent.length=0;els['#lat'].value=a;els['#lon'].value=b;await els['#b-set'].onclick();await tick();
    const s=sent.find(x=>x.p==='/api/set');(out.r??=[]).push(s?[s.body.lat,s.body.lon]:null);}""" % json.dumps(cases))["r"]

    def test_accepted_formats(self):
        for (a, b, lat, lon), got in zip(self.GOOD, self.send([c[:2] for c in self.GOOD])):
            with self.subTest(lat=a, lon=b):
                self.assertIsNotNone(got)
                self.assertAlmostEqual(got[0], lat, places=5)
                self.assertAlmostEqual(got[1], lon, places=5)

    def test_unreadable_input_is_never_half_parsed(self):
        for c, got in zip(self.BAD, self.send(self.BAD)):
            with self.subTest(c):
                self.assertIsNone(got)

    def test_search_box_accepts_coordinates_without_asking_the_service(self):
        r = self.page("""
  const urls=[];reply=p=>{urls.push(p);};els['#q'].value='https://www.google.com/maps/@25.0338,121.5645,15z';made.length=0;
  await pg.doSearch();made[0].onclick();out.p=pg.getPicked();out.urls=urls;""")
        self.assertEqual(r, {"p": [25.0338, 121.5645], "urls": []})

    def test_typed_coordinates_become_the_selected_point(self):
        """選了 A 再手動輸入 B：最近使用不能把 B 記成 A 的名字，搖桿和路線也要從 B 算"""
        r = self.page("""
  pg.pick(25.0338,121.5645,'台北101');await pg.refresh();
  els['#lat'].value='35.6586';els['#lon'].value='139.7454';await els['#b-set'].onclick();await tick();
  out.label=sent[0].body.label;sent.length=0;pg.nudge(1,0);await tick();out.nudge=sent[0].body.lat;
  els['#lat'].value='40';els['#lon'].value='-74';sent.length=0;reply=p=>p==='/api/route'?route:undefined;
  await els['#b-go'].onclick();out.end=[sent[0].body.elat,sent[0].body.elon];
  els['#lat'].value='41x';sent.length=0;await els['#b-go'].onclick();out.badGo=sent.length;""")
        self.assertNotIn("台北101", r["label"])
        self.assertAlmostEqual(r["nudge"], 35.6586, places=3)
        self.assertEqual(r["end"], [40, -74])
        self.assertEqual(r["badGo"], 0)

    def test_picked_point_keeps_its_name_and_precision(self):
        r = self.page("""
  pg.pick(25.03381234567,121.56451234567,'台北101');await els['#b-set'].onclick();out.b=sent[0].body;""")
        self.assertEqual(r["b"], {"lat": 25.03381234567, "lon": 121.56451234567, "label": "台北101"})

    def test_map_panned_past_the_date_line(self):
        """地圖往東拖過換日線，Leaflet 給的經度會超過 180：原本顯示座標超出範圍"""
        r = self.page("""
  pg.pick(-17.7,190.5,'地圖選點');await els['#b-set'].onclick();out.b=[sent[0].body.lat,sent[0].body.lon];
  pg.pick(-17.7,-541,'x');out.c=pg.getPicked()[1];pg.pick(0,180,'y');out.d=pg.getPicked()[1];""")
        self.assertEqual(r, {"b": [-17.7, -169.5], "c": 179, "d": 180})


class RouteInterruptedTest(StateTest):
    """路線走到一半斷線或模擬程序自己結束。_last 在路線一開始就寫成終點，原本中斷後還是終點：
    重新連線再按「開始移動」，手機會先瞬移到沒走到的終點"""
    PATH = [(25.0 + k / 1000, 121.5) for k in range(101)]

    def setUp(self):
        super().setUp()
        p = mock.patch.object(app, "detect_devices", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        self.tunnel, self.sim = FakeProc(), FakeProc()
        err = tempfile.TemporaryFile()
        self.addCleanup(err.close)
        err.write("ConnectionTerminatedError\nDevice is not in developer mode".encode())
        app._tunnel.update(proc=self.tunnel, host="h", port="1", mounted=True, tail=None, dev={"name": "x", "udid": "U"})
        app._sim.update(proc=self.sim, err=err, started=time.monotonic() - 30.5, duration=100, path=self.PATH)
        app._last.update(lat=self.PATH[-1][0], lon=121.5)

    def later(self, seconds):
        app._sim["started"] = app._sim["started"] and app._sim["started"] - seconds

    def test_tunnel_drop_freezes_position_where_it_happened(self):
        self.tunnel.returncode = 1
        st = app.status()
        self.assertEqual(st["last"], {"lat": self.PATH[30][0], "lon": 121.5})
        self.assertIsNone(st["route_duration"])  # 畫面不能繼續演到終點
        self.later(60)  # 一分鐘後才重新連線：不能算成又往前走了 60 步
        app.stop_sim()
        self.assertEqual(app.current_pos(), self.PATH[30])

    def test_sim_process_dying_mid_route_reports_why_and_keeps_position(self):
        self.sim.returncode = 1
        self.assertEqual(app.current_pos(), self.PATH[30])
        st = app.status()
        self.assertFalse(st["simulating"])
        self.assertEqual(st["sim_failed"]["code"], 1)
        self.assertIn("ConnectionTerminatedError", st["sim_failed"]["detail"])
        self.assertIn("開發者模式", st["sim_failed"]["hint"])
        app.stop_sim()
        self.assertEqual(app.current_pos(), self.PATH[30])
        self.assertIsNone(app.status()["sim_failed"])

    def test_dead_sim_is_seen_even_without_a_status_poll(self):
        self.sim.returncode = 1
        app.stop_sim()
        self.assertEqual(app.current_pos(), self.PATH[30])

    def test_set_failing_after_the_first_second_is_reported(self):
        """pymobiledevice3 光啟動就常超過 1 秒：之後才失敗的設定，原本畫面只說「未模擬」，查不到原因"""
        app._sim.update(started=None, duration=None, path=None)
        self.assertIsNone(app.status()["sim_failed"])
        self.sim.returncode = 1
        self.assertIn("ConnectionTerminatedError", app.status()["sim_failed"]["detail"])

    def test_normal_end_and_busy_lock(self):
        self.sim.returncode = 0  # 走完自己結束：位置是終點、不算失敗
        self.assertIsNone(app.status()["sim_failed"])
        self.assertEqual(app.current_pos(), self.PATH[-1])
        self.sim.returncode = 1
        got = []
        with app._sim_lock:  # 設定位置會佔著鎖 1 秒以上：狀態輪詢不能跟著卡住
            t = threading.Thread(target=lambda: got.append(app.status()))
            t.start()
            t.join(2)
            self.assertFalse(t.is_alive())
        t.join()


class RouteInterruptedPageTest(PageCase):
    def test_page_says_why_the_route_stopped(self):
        for extra, words in (("tunnel_up:false,tunnel_lost:{code:1,hint:'USB 鬆了',detail:'d'}", ["連線中斷", "USB 鬆了"]),
                             ("simulating:false,sim_failed:{code:1,hint:'請開開發者模式',detail:'d'}", ["模擬中斷", "請開開發者模式"])):
            with self.subTest(extra):
                r = self.page("""
  pg.pick(25.1,121.6,'終點');reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000}:undefined;
  await els['#b-go'].onclick();await tick();out.before=pg.running();
  reply=()=>({...ST,%s});els['#route-meta'].textContent='';await pg.refresh();
  out.after=pg.running();out.meta=els['#route-meta'].textContent;out.hint=els['#hint'].textContent;""" % extra)
                self.assertEqual((r["before"], r["after"]), (True, False))
                self.assertIn(words[0], r["meta"])
                self.assertIn(words[1], r["hint"])


class ClampAndWindowTest(PageCase):
    """之前修過但沒有測試蓋到的兩處：網頁路線進度的負索引、背景小工具不跳黑視窗"""

    def test_clock_moved_back_during_route(self):
        """路線播放中系統時間往回調：經過秒數變負的，path[-1] 是 undefined，Leaflet 每秒丟一次例外"""
        r = self.page("""
  const moves=[],now=Date.now;map0.circleMarker=()=>({addTo(){return this;},remove(){},setLatLng:p=>moves.push(p??null)});
  pg.pick(25.1,121.6,'終點');reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000}:undefined;
  ticks.length=0;await els['#b-go'].onclick();await tick();
  for(const ms of [-3600e3,0,5e6]){const t=now();Date.now=()=>t+ms;ticks[0]();}
  Date.now=now;out.moves=moves;out.bar=els['#route-bar'].style.width;""")
        self.assertEqual(r["moves"], [[25, 121.5], [25, 121.5], [25.1, 121.6]])

    def test_helper_processes_do_not_open_a_console_window(self):
        """搜尋、查路線用的 curl 和收程序用的 taskkill：少了 CREATE_NO_WINDOW，打包版每次都閃一個黑視窗"""
        flag, seen = 0x08000000, []

        def fake_run(cmd, **kw):
            seen.append((Path(cmd[0]).stem, kw.get("creationflags")))
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        class Proc(FakeProc):
            pid = 4321

        with mock.patch.object(app.subprocess, "CREATE_NO_WINDOW", flag, create=True), \
                mock.patch.object(app.subprocess, "run", fake_run), \
                mock.patch.object(app.shutil, "which", lambda n: f"/bin/{n}"), \
                mock.patch.object(app, "IS_WIN", True), mock.patch.object(app, "_POPEN_CLS", Proc):
            app._curl_json("http://127.0.0.1/x")
            app._kill_tree(Proc())
        self.assertEqual(seen, [("curl", flag), ("taskkill", flag)])


class RerouteWhileMovingTest(StateTest):
    """路線走到一半改去別處：查新路線要幾秒（最久 30 秒），這段時間手機還在走舊路線。
    新路線原本從「按下去那時」的位置出發，手機會瞬間往回跳"""
    OLD = [(25.0 + k * 0.000125, 121.5) for k in range(200)]  # 開車，每秒約 13.9 公尺

    def reroute(self, make, waited=10, **body):
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        app._sim.update(proc=FakeProc(), err=None, started=time.monotonic() - 50.2, duration=199, path=self.OLD)

        def slow(start, end, mode):  # 查路線的期間又走了 waited 秒
            app._sim["started"] -= waited
            return make(start, end)

        with mock.patch.object(app, "route_coords", slow), \
                mock.patch.object(app, "_spawn_sim", lambda cmd: app._sim.update(proc=FakeProc())):
            r = self.post("/api/route", {"elat": 25.05, "elon": 121.5, "mode": "drive", **body})
        self.assertTrue(r["ok"], r)
        return r["path"]

    def assertSmooth(self, path):
        jumps = [abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in zip(path, path[1:])]
        self.assertLess(max(jumps), 0.0002)

    def test_starts_from_where_the_phone_is_when_the_query_returns(self):
        for name, make in (("straight", lambda s, e: app._RouteList([s, e], fallback="straight")),
                           ("road", lambda s, e: [(s[0] + k * 0.0005, 121.5) for k in range(80)] + [e])):
            with self.subTest(name):
                path = self.reroute(make)
                self.assertEqual(path[0], self.OLD[60])
                self.assertEqual(path[-1], (25.05, 121.5))
                self.assertSmooth(path)
                self.assertGreater(path[5][0], path[0][0])  # 同方向：直接往前走，不先折回去

    def test_opposite_direction_walks_back_instead_of_jumping(self):
        path = self.reroute(lambda s, e: [s, (s[0] - 0.001, 121.5), (s[0] - 0.002, 121.5), (s[0] - 0.003, 121.5)])
        self.assertEqual(path[0], self.OLD[60])
        self.assertSmooth(path)

    def test_loop_route_is_not_cut_short(self):
        """新路線後段又經過現在的位置：不能從那裡接上，會漏掉前面整圈"""
        def loop(s, e):
            return [s, (s[0], 121.51), (s[0] + 0.00125, 121.51), (s[0] + 0.00125, 121.5), e]
        self.assertGreater(max(p[1] for p in self.reroute(loop)), 121.509)

    def test_chosen_start_point_is_kept(self):
        path = self.reroute(lambda s, e: [s, e], slat=25.04, slon=121.5)
        self.assertEqual(path[0], (25.04, 121.5))


try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "需要 playwright 才能量版面（不列入 requirements.txt）")
class NarrowLayoutTest(unittest.TestCase):
    """視窗縮到手機寬度（390px）：方向鍵疊在面板上，擋住「開始移動」「清除」這些按鈕，地圖也幾乎點不到"""
    JS = """()=>{const R=s=>document.querySelector(s).getBoundingClientRect(),p=R('#panel'),d=R('#pad'),W=innerWidth,H=innerHeight;
  document.querySelectorAll('[hidden]').forEach(e=>{if(e.id!=='dev-sel')e.hidden=false;});document.querySelector('#err-detail').textContent='x'.repeat(400);
  document.querySelector('#t-dev').textContent='手機：'+'W'.repeat(60);
  let free=0,n=0;for(let x=5;x<W;x+=10)for(let y=5;y<H;y+=10){n++;if(document.elementFromPoint(x,y)?.id==='map')free++;}
  const covered=[...document.querySelectorAll('#panel button,#panel input')].filter(e=>{e.scrollIntoView({block:'nearest'});const r=e.getBoundingClientRect(),
    t=document.elementFromPoint((r.left+r.right)/2,(r.top+r.bottom)/2);return !e.contains(t);}).map(e=>e.id||e.textContent);
  return {overlap:p.left<d.right&&d.left<p.right&&p.top<d.bottom&&d.top<p.bottom,covered,free:free/n,
    inside:[p,d].every(r=>r.left>=0&&r.top>=0&&r.right<=W&&r.bottom<=H),hscroll:document.querySelector('#panel').scrollWidth>document.querySelector('#panel').clientWidth};}"""

    def test_nothing_is_covered(self):
        html = (HERE / "index.html").read_text(encoding="utf-8")
        html = html[:html.rindex("<script>")]  # 只量版面，不跑程式、不連網
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                for w, h in ((390, 844), (390, 600), (320, 568), (1280, 800)):
                    page = browser.new_page(viewport={"width": w, "height": h})
                    page.route("**/*", lambda r: r.abort())
                    page.set_content(html, wait_until="domcontentloaded")
                    m = page.evaluate(self.JS)
                    page.close()
                    with self.subTest(f"{w}x{h}"):
                        self.assertFalse(m["overlap"], m)
                        self.assertEqual(m["covered"], [])
                        self.assertTrue(m["inside"], m)
                        self.assertFalse(m["hscroll"], m)
                        self.assertGreater(m["free"], 0.3)  # 地圖還點得到
            finally:
                browser.close()


class ClearVersusSetTest(StateTest):
    """清除指令在鎖外跑（最久 15 秒）。期間使用者又設了位置：清除比較晚送到手機的話，
    剛設好的位置會被清掉，畫面卻還是「模擬中」"""

    def setUp(self):
        super().setUp()
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        app._sim.update(proc=None, err=None, path=None)
        # 清除：先睡再留下記號（＝清除真的送到手機）；設定位置：一直掛著
        self.done = self.tmp / "cleared"
        code = ("import sys,time,pathlib\n"
                "if 'clear' in sys.argv: time.sleep(1.5); pathlib.Path(%r).write_text('x')\n"
                "else: time.sleep(30)" % str(self.done))
        p = mock.patch.object(app, "PMD3", [sys.executable, "-c", code])
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(app.stop_sim)

    def during_clear(self, action):
        out = []
        t = threading.Thread(target=lambda: out.append(app.clear_location()))
        t.start()
        time.sleep(0.4)
        res = action()
        t.join(10)
        time.sleep(1.5)
        return out[0], res

    def test_newer_position_is_not_wiped_by_the_older_clear(self):
        for name, body in (("set", {"lat": 25.0, "lon": 121.5}), ("route", {"slat": 25, "slon": 121.5, "elat": 25.01, "elon": 121.5})):
            with self.subTest(name), mock.patch.object(app, "route_coords", lambda s, e, m: [s, e]):
                cleared, res = self.during_clear(lambda: self.post("/api/" + name, body))
                self.assertTrue(res["ok"], res)
                self.assertTrue(cleared.get("superseded"), cleared)
                self.assertFalse(self.done.exists(), "較舊的清除在設定位置之後才送到手機")
                self.assertTrue(app.status()["simulating"])

    def test_stop_during_clear_lets_the_clear_finish(self):
        self.during_clear(lambda: self.post("/api/stop", {}))
        self.assertTrue(self.done.exists())

    def test_position_requests_are_refused_while_closing(self):
        """關程式時正在恢復真實位置：還在排隊的設定／路線不能再把手機拉回假位置"""
        app._closing.set()
        self.addCleanup(app._closing.clear)
        self.assertFalse(app.set_location(25.0, 121.5)["ok"])
        self.assertFalse(app.play_route([(25.0, 121.5), (25.01, 121.5)], 1.4)["ok"])
        self.assertIsNone(app._sim["proc"])


class UnplugTest(PageCase):
    """裝置中途拔掉：tunnel 已經結束，但模擬子程序還掛著，後端照實回 simulating=true。
    畫面原本一直顯示「模擬中」，按搖桿每次都送、每次都失敗"""

    def test_page_says_interrupted_and_joystick_stops_sending(self):
        r = self.page("""
  pg.pick(25,121.5,'家');await pg.refresh();
  reply=p=>p==='/api/status'?{...ST,tunnel_up:false,simulating:true,tunnel_lost:{code:1,hint:'USB 鬆了',detail:''}}:undefined;
  await pg.refresh();out.sim=els['#t-sim'].textContent;pg.nudge(1,0);await tick();out.sent=sent.length;""")
        self.assertIn("中斷", r["sim"])
        self.assertEqual(r["sent"], 0)


class DamagedFilesTest(StateTest):
    """書籤／設定檔損毀或暫時讀不到"""

    def get(self, path):
        out = []
        h = app.H.__new__(app.H)
        h.path, h._local_only = path, lambda: True
        h._send = lambda code, b, ctype=None: out.append((code, b))
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            h.do_GET()
        return out[0]

    def test_unreadable_bookmarks_are_an_error_not_an_empty_list(self):
        """防毒或記事本佔著檔案：原本回空清單，畫面上的書籤整排消失，看起來像被刪光"""
        app.jsave(app.BOOKMARKS, [{"name": "家", "lat": 1, "lon": 2}])
        real = Path.read_bytes

        def locked(p):
            if p == app.BOOKMARKS:
                raise PermissionError(13, "locked")
            return real(p)

        with mock.patch.object(Path, "read_bytes", locked):
            code, b = self.get("/api/bookmarks")
        self.assertEqual((code, b["ok"]), (200, False))
        self.assertIn("讀不到", b["error"])
        self.assertEqual(len(self.get("/api/bookmarks")[1]["bookmarks"]), 1)

    def test_damaged_bookmarks_are_reported(self):
        """檔案壞掉時有備份，但沒告訴使用者：書籤不見了也不知道去哪裡找"""
        self.assertNotIn("damaged", self.get("/api/bookmarks")[1])
        app.RECENTS.write_text('[{"name":"公司","lat":1,"lon":2},{"name":"x","lat":"壞"}]', encoding="utf-8")
        for raw in ("{broken", '{"a":1}', "[" * 200000):
            with self.subTest(raw[:10]):
                app.BOOKMARKS.write_text(raw, encoding="utf-8")
                code, b = self.get("/api/bookmarks")
                self.assertEqual((code, b["bookmarks"], len(b["recents"])), (200, [], 1))
                self.assertEqual(b["damaged"], ["bookmarks.json", "recents.json"])
                self.assertIn(raw.encode(), [p.read_bytes() for p in self.tmp.glob("bookmarks.json.corrupt-*")])

    def test_deeply_nested_settings_do_not_break_closing(self):
        """巢狀過深的檔案丟的是 RecursionError 不是 ValueError：讀設定就出錯，關程式也恢復不了真實位置"""
        app.SETTINGS.write_text("[" * 200000, encoding="utf-8")
        self.assertEqual(self.get("/api/settings"), (200, app.SETTINGS_DEFAULT))
        app._tunnel.update(proc=FakeProc(), host="h", port="1", mounted=True)
        with mock.patch.object(app, "run", return_value=(0, "", "")):
            self.assertEqual(app.shutdown(), {"ok": True})


class DamagedFilesPageTest(PageCase):
    def test_page_keeps_the_list_and_explains(self):
        r = self.page("""
  const bm={bookmarks:[{name:'家',lat:1,lon:2}],recents:[]};let b=bm;reply=p=>p==='/api/bookmarks'?b:undefined;
  await pg.loadBM();out.ok=els['#bm-warn'].hidden;
  b={ok:false,error:'書籤檔暫時讀不到'};await pg.loadBM();out.locked=[els['#bm-warn'].hidden,els['#bm-warn'].textContent,els['#bm-sec'].style.display];
  b={bookmarks:[],recents:[],damaged:['bookmarks.json']};await pg.loadBM();out.damaged=[els['#bm-warn'].hidden,els['#bm-warn'].textContent];
  b=bm;await pg.loadBM();out.again=els['#bm-warn'].hidden;""")
        self.assertEqual((r["ok"], r["again"]), (True, True))
        self.assertEqual((r["locked"][0], r["locked"][2]), (False, ""))
        self.assertIn("讀不到", r["locked"][1])
        self.assertFalse(r["damaged"][0])
        self.assertIn("bookmarks.json.corrupt-", r["damaged"][1])


class ConsoleEnterTest(unittest.TestCase):
    """pymobiledevice3 送完位置後等「按 Enter 結束」：在 FakeGPS 的視窗按 Enter 不能把模擬關掉"""

    def test_enter_in_the_window_does_not_end_the_simulation(self):
        child = "import sys; sys.stdin.readline()"  # 跟 wait_return 一樣：讀到一行（或 EOF）就結束
        code = ("import sys,time,app\n"
                "p=app._spawn_sim([sys.executable,'-c',%r]); time.sleep(1.5)\n"
                "print('alive' if app.proc_alive(p) else 'gone'); app.stop_sim()\n"
                "print(app.proc_alive(p), p.stdin is None or p.stdin.closed)" % child)
        for typed in ("\n", ""):  # 按了 Enter；沒有主控台（stdin 是空的）
            with self.subTest(repr(typed)):
                r = subprocess.run([sys.executable, "-c", code], cwd=HERE, input=typed, capture_output=True,
                                   text=True, timeout=30)
                self.assertEqual(r.stdout.split(), ["alive", "False", "True"], r.stderr)


class DeadTunnelTest(StateTest):
    """tunnel 程序還活著但已經送不到手機（手機睡著、換 USB 埠）：提示「請重新連線」，連線鈕卻按不下去，
    就算按了也只是沿用同一條壞掉的 tunnel"""

    def setUp(self):
        super().setUp()
        n = self.tmp / "tunnels"  # 第一條 tunnel 是壞的：set／clear／重新掛載都失敗；第二條正常
        code = ("import sys,time,pathlib\n"
                "a=sys.argv; n=pathlib.Path(%r); k=len(n.read_text()) if n.exists() else 0\n"
                "if 'start-tunnel' in a: n.write_text('x'*(k+1)); print('fd00::1',k+1,flush=True); time.sleep(60)\n"
                "bad=a[a.index('--rsd')+2]=='1'\n"
                "if 'mounter' in a: sys.exit(bad and pathlib.Path(%r).exists())\n"
                "if bad: sys.exit('connection lost')\n"
                "if 'clear' not in a: time.sleep(60)" % (str(n), str(self.tmp / "nomount")))
        for p in (mock.patch.object(app, "PMD3", [sys.executable, "-c", code]),
                  mock.patch.object(app, "detect_devices", lambda: [{"udid": "U", "name": "x", "version": "18"}])):
            p.start()
            self.addCleanup(p.stop)
        app._tunnel.update(proc=None, host=None, port=None, step=None, mounted=False)
        self.addCleanup(app.shutdown)
        self.assertTrue(app.start_tunnel()["ok"])
        self.old = app._tunnel["proc"]

    def reconnects(self):
        suspect = app.status().get("tunnel_suspect")
        app.start_tunnel()
        self.assertFalse(app.proc_alive(self.old), "舊 tunnel 要收掉")
        self.assertTrue(suspect)
        self.assertFalse(app.status()["tunnel_suspect"])
        self.assertTrue(app.set_location(25.0, 121.5)["ok"])
        self.assertTrue(app.clear_location()["ok"])

    def test_reconnect_after_set_fails(self):
        self.assertFalse(app.status().get("tunnel_suspect"))
        self.assertFalse(app.set_location(25.0, 121.5)["ok"])
        self.reconnects()

    def test_reconnect_after_clear_fails(self):
        self.assertFalse(app.clear_location()["ok"])
        self.reconnects()

    def test_reconnect_after_route_dies(self):
        self.assertTrue(app.play_route([(25.0, 121.5), (25.01, 121.5)], 1.4)["ok"])
        app._sim["proc"].wait(10)
        self.assertTrue(app.status()["sim_failed"])
        self.reconnects()

    def test_remount_failing_twice_rebuilds_the_tunnel(self):
        (self.tmp / "nomount").touch()
        self.assertEqual(app.start_tunnel()["step"], "mount")  # 沿用同一條，重掛失敗
        self.reconnects()


class DeadTunnelPageTest(PageCase):
    def test_connect_button_can_be_pressed(self):
        r = self.page("""
  out.fine=els['#b-conn'].disabled;reply=p=>p==='/api/status'?{...ST,simulating:false,tunnel_suspect:true}:undefined;
  await pg.refresh();out.bad=els['#b-conn'].disabled;out.hint=els['#hint'].textContent;""")
        self.assertEqual((r["fine"], r["bad"]), (True, False))
        self.assertIn("重新連線", r["hint"])


class ReloadDuringRouteTest(PageCase):
    """路線走到一半重新整理網頁（或開第二個分頁）：手機還在走，畫面卻沒有「停止」可按，按搖桿還會把路線打斷"""

    def test_page_takes_over_the_running_route(self):
        r = self.page("""
  let now=1e12;Date.now=()=>now;const playing={...ST,route_duration:1000,route_elapsed:250};
  els['#b-stop'].hidden=true;reply=p=>p==='/api/status'?playing:undefined;await pg.refresh();
  out.running=pg.running();out.hidden=els['#b-stop'].hidden;out.bar=els['#route-bar'].style.width;
  pg.pick(25,121.5,'家');pg.nudge(1,0);await tick();out.sent=sent.length;
  now+=250e3;ticks.at(-1)();out.later=els['#route-bar'].style.width;
  await els['#b-stop'].onclick();out.stopped=[pg.running(),els['#b-stop'].hidden];""")
        self.assertEqual(r, {"running": True, "hidden": False, "bar": "25%", "sent": 0, "later": "50%",
                             "stopped": [False, True]})

    def test_finished_or_just_stopped_route_is_not_taken_over(self):
        r = self.page("""
  const playing={...ST,route_duration:1000,route_elapsed:250};
  reply=p=>p==='/api/status'?{...playing,route_elapsed:1000}:undefined;await pg.refresh();out.finished=pg.running();
  reply=p=>p==='/api/status'?'wait':undefined;const old=pg.refresh();await tick();   // 按清除之前問的狀態，比較晚回來
  reply=p=>p==='/api/status'?{...ST,simulating:false}:undefined;await els['#b-clear'].onclick();await tick();
  pend[0].res(playing);await old;out.cleared=pg.running();""")
        self.assertEqual(r, {"finished": False, "cleared": False})


class StatusOrderTest(PageCase):
    def test_older_status_does_not_overwrite_a_newer_one(self):
        """清除之前問的狀態比較晚回來：畫面又變回「模擬中」，按一下方向鍵手機就回到假位置"""
        r = self.page("""
  pg.pick(25,121.5,'家');reply=p=>p==='/api/status'?'wait':undefined;const old=pg.refresh();await tick();
  reply=p=>p==='/api/status'?{...ST,simulating:false}:undefined;await els['#b-clear'].onclick();await tick();
  pend[0].res(ST);await old;out.sim=els['#t-sim'].textContent;
  sent.length=0;pg.nudge(1,0);await tick();out.sent=sent.length;""")
        self.assertEqual(r, {"sim": "未模擬", "sent": 0})

    def test_status_arriving_while_clear_is_running(self):
        r = self.page("""
  pg.pick(25,121.5,'家');reply=p=>'wait';const old=pg.refresh();await tick();els['#b-clear'].onclick();await tick();
  pend[0].res(ST);await old;sent.length=0;pg.nudge(1,0);await tick();out.sent=sent.length;""")
        self.assertEqual(r["sent"], 0)


class RouteProgressTest(PageCase):
    def test_bar_stays_where_the_route_was_stopped(self):
        """走到一半按停止，進度條卻跳到 100%，看起來像走完了"""
        r = self.page("""
  let now=1e12;Date.now=()=>now;const n0=ticks.length;
  pg.pick(25.1,121.6,'終點');const long={...route,path:Array.from({length:1001},(_,i)=>[25+i/1e4,121.5])};
  reply=p=>p==='/api/route'?long:p==='/api/status'?{...ST,route_duration:1000}:undefined;
  await els['#b-go'].onclick();await tick();now+=100e3;ticks.at(-1)();out.moving=els['#route-bar'].style.width;
  await els['#b-stop'].onclick();out.stopped=els['#route-bar'].style.width;
  await els['#b-go'].onclick();await tick();now+=1000e3;ticks.at(-1)();out.arrived=els['#route-bar'].style.width;""")
        self.assertEqual(r, {"moving": "10%", "stopped": "10%", "arrived": "100%"})


class ProgramDownTest(PageCase):
    """FakeGPS 程式關掉後：畫面不能還說「模擬中」，路線也不能自己走到「已抵達終點」"""

    def test_simulation_state_is_unknown_and_joystick_stops_sending(self):
        r = self.page("""
  pg.pick(25,121.5,'家');await pg.refresh();out.before=els['#t-sim'].textContent;
  reply=()=>new Error('down');await pg.refresh();out.sim=els['#t-sim'].textContent;out.dev=els['#t-dev'].textContent;
  out.dots=[els['#d-sim'].className,els['#d-dev'].className];
  sent.length=0;pg.nudge(1,0);await tick();out.sent=sent.length;
  reply=()=>undefined;await pg.refresh();out.back=els['#t-sim'].textContent;""")
        self.assertEqual(r["before"], "模擬中")
        self.assertNotIn("模擬中", r["sim"])
        self.assertNotIn("手機：", r["dev"])
        self.assertEqual((r["dots"], r["sent"], r["back"]), (["dot ", "dot "], 0, "模擬中"))

    def test_route_does_not_arrive_while_the_program_is_down(self):
        r = self.page("""
  let now=1e12;Date.now=()=>now;pg.pick(25.1,121.6,'終點');reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000,route_elapsed:0}:undefined;
  await els['#b-go'].onclick();await tick();now+=100e3;ticks.at(-1)();
  reply=()=>new Error('down');await pg.refresh();now+=2000e3;ticks.at(-1)();
  out.meta=els['#route-meta'].textContent;out.running=pg.running();
  reply=p=>p==='/api/status'?{...ST,simulating:false}:undefined;await pg.refresh();
  out.after=els['#route-meta'].textContent;out.end=pg.running();""")
        self.assertNotIn("已抵達終點", r["meta"] + r["after"])
        self.assertEqual((r["running"], r["end"]), (True, False))


class MapOfflineTest(PageCase):
    def test_page_works_without_the_map_library(self):
        """沒有網路時 Leaflet 載不下來：整支程式停在建地圖那行，狀態永遠是「偵測中…」，也不說為什麼"""
        r = self.page("""
  const n0=ticks.length,p2=run(document,undefined,fetch,f=>ticks.push(f),()=>0,()=>0,()=>'家',any());await tick();
  out.poll=ticks.length>n0;out.sim=els['#t-sim'].textContent;out.map=els['#map'].textContent;
  document.querySelector('#lat').value='25';document.querySelector('#lon').value='121.5';sent.length=0;await els['#b-set'].onclick();els['#b-start'].onclick();
  p2.nudge(1,0);p2.nudge(0,0);await tick();reply=p=>p==='/api/route'?route:undefined;
  await els['#b-go'].onclick();out.running=p2.running();ticks.at(-1)();await els['#b-stop'].onclick();out.sent=sent.map(x=>x.p);""")
        self.assertEqual((r["poll"], r["sim"], r["running"]), (True, "模擬中", True))
        self.assertIn("地圖", r["map"])
        self.assertEqual(r["sent"], ["/api/set", "/api/set", "/api/route", "/api/stop"])


class OtherTabRouteTest(PageCase):
    def test_route_replaced_in_another_tab(self):
        """別的分頁改走另一條路線：這頁還照舊路線的時間倒數，會提早說「已抵達終點」並收掉「停止」"""
        r = self.page("""
  let now=1e12;Date.now=()=>now;pg.pick(25.1,121.6,'終點');let st={...ST,route_duration:1000,route_elapsed:0};
  reply=p=>p==='/api/route'?route:p==='/api/status'?st:undefined;await els['#b-go'].onclick();await tick();
  const n=ticks.length;now+=100e3;st={...st,route_elapsed:101};await pg.refresh();out.same=ticks.length===n;
  now+=800e3;st={...st,route_duration:3000,route_elapsed:300};await pg.refresh();out.bar=els['#route-bar'].style.width;
  now+=150e3;ticks.at(-1)();out.running=pg.running();out.meta=els['#route-meta'].textContent;""")
        self.assertEqual((r["same"], r["bar"], r["running"]), (True, "10%", True))
        self.assertNotIn("已抵達終點", r["meta"])


class StopThenArrowTest(PageCase):
    def test_arrow_key_right_after_stop_does_not_jump_to_the_destination(self):
        """停止路線後、狀態更新前按方向鍵：選取點是終點，手機會從路上直接跳到終點旁邊"""
        r = self.page("""
  pg.pick(25.1,121.6,'終點');reply=p=>p==='/api/route'?route:p==='/api/status'?{...ST,route_duration:1000,route_elapsed:0}:undefined;
  await els['#b-go'].onclick();await tick();sent.length=0;
  reply=p=>p==='/api/status'?'wait':undefined;const old=pg.refresh();await tick();
  els['#b-stop'].onclick();await tick();pend[0].res({...ST,route_duration:1000,route_elapsed:5});await old;
  pg.nudge(1,0);await tick();out.sent=sent.map(x=>x.p);""")
        self.assertEqual(r["sent"], ["/api/stop"])


class ConnectStepTest(PageCase):
    def test_late_progress_does_not_overwrite_the_result(self):
        """連線完成前問的進度比較晚回來：步驟又變回「③ 掛載 DDI」進行中"""
        r = self.page("""
  const steps=['detect','tunnel','mount'].map(()=>({className:''}));
  document.querySelectorAll=s=>s==='#steps span'?steps:[];
  let go;reply=p=>p==='/api/start'||p==='/api/status'?'wait':undefined;
  const done=els['#b-conn'].onclick();await tick();ticks.at(-1)();await tick();
  pend.find(x=>x.p==='/api/start').res({ok:true});await tick();
  pend.find(x=>x.p==='/api/status').res({...ST,step:'mount'});await tick();out.steps=steps.map(x=>x.className);""")
        self.assertEqual(r["steps"], ["done", "done", "done"])


class SearchFailTest(PageCase):
    def test_old_results_are_not_left_under_a_failed_search(self):
        r = self.page("""
  const box=document.querySelector('#results');els['#q'].value='台北101';reply=p=>p.startsWith('/api/search')?{ok:true,results:[]}:undefined;
  await pg.doSearch();box.innerHTML='台北101 的結果';
  els['#q'].value='高雄車站';reply=()=>({ok:false,error:'x'});await pg.doSearch();out.left=box.innerHTML;""")
        self.assertEqual(r["left"], "")


class StaleConnectResultTest(PageCase):
    def test_steps_and_error_follow_the_real_connection(self):
        """拔線後「①②③」還是綠的；連線途中重新整理再按一次會說「正在連線中」，等那次連上了紅框還在"""
        r = self.page("""
  let up=true;reply=p=>p==='/api/status'?{...ST,tunnel_up:up,simulating:false}:undefined;
  await els['#b-conn'].onclick();await tick();out.ok=els['#steps'].hidden;
  up=false;await pg.refresh();out.lost=els['#steps'].hidden;
  reply=p=>p==='/api/start'?{ok:false,step:'tunnel',error:'正在連線中'}:p==='/api/status'?{...ST,tunnel_up:up,simulating:false}:undefined;
  await els['#b-conn'].onclick();await tick();await pg.refresh();out.err=[els['#steps'].hidden,els['#err'].hidden];
  up=true;await pg.refresh();out.up=[els['#steps'].hidden,els['#err'].hidden];""")
        self.assertEqual(r, {"ok": False, "lost": True, "err": [False, False], "up": [True, True]})

    def test_status_asked_before_the_connection_finished_is_ignored(self):
        r = self.page("""
  let first=true;reply=p=>p==='/api/status'?(first?(first=false,'wait'):{...ST,simulating:false}):undefined;
  const old=pg.refresh();await tick();await els['#b-conn'].onclick();
  pend[0].res({...ST,tunnel_up:false,simulating:false});await old;await tick();out.r=[els['#steps'].hidden,els['#t-tun'].textContent];""")
        self.assertEqual(r["r"], [False, "已連線"])


class ShortcutKeyTest(PageCase):
    def test_browser_shortcuts_with_arrow_keys_do_not_move_the_phone(self):
        """Alt+← 是瀏覽器的上一頁（Mac 是 ⌘+←）：原本被攔下來，還把手機往西移"""
        r = self.page("""
  let key;document.addEventListener=(t,f)=>{if(t==='keydown')key=f;};document.activeElement={tagName:'BODY'};
  const p2=run(document,map0,fetch,()=>0,()=>0,()=>0,()=>'家',any());await tick();p2.pick(25,121.5,'家');sent.length=0;
  let stopped=0;const press=async m=>{key({key:'ArrowLeft',preventDefault(){stopped++;},...m});await tick();};
  await press({altKey:true});await press({ctrlKey:true});await press({metaKey:true});out.mod=[sent.length,stopped];
  await press({});out.plain=[sent.length,stopped];""")
        self.assertEqual(r, {"mod": [0, 0], "plain": [1, 1]})


class ChipRecentsTest(PageCase):
    def test_recents_list_updates_after_clicking_a_bookmark(self):
        """點書籤會記進「最近使用」，畫面卻要等下次別的操作才更新"""
        r = self.page("""
  let gets=0;reply=p=>{if(p==='/api/bookmarks'){gets++;return {bookmarks:[{name:'家',lat:1,lon:2}],recents:[]};}};
  document.createElement=()=>{const c={},e=any();e.querySelector=s=>c[s]??=any();made.push(e);return e;};
  made.length=0;await pg.loadBM();gets=0;await made.find(e=>e.className==='nm').onclick();await tick();out.sent=sent.map(x=>x.p);out.gets=gets;""")
        self.assertEqual((r["sent"], r["gets"]), (["/api/set"], 1))


class ConnectThenProgramDownTest(PageCase):
    def test_last_connect_result_is_dropped_when_the_program_is_down(self):
        """程式關掉後「①②③」還是綠的；連線途中程式被關，重開後紅框還寫「連不到 FakeGPS 程式」"""
        r = self.page("""
  await els['#b-conn'].onclick();await tick();out.ok=els['#steps'].hidden;
  reply=()=>new Error('down');await pg.refresh();out.down=els['#steps'].hidden;
  await els['#b-conn'].onclick();await tick();
  reply=p=>p==='/api/status'?{...ST,tunnel_up:false,simulating:false}:undefined;await pg.refresh();out.back=[els['#steps'].hidden,els['#err'].hidden];""")
        self.assertEqual(r, {"ok": False, "down": True, "back": [True, True]})


if __name__ == "__main__":
    unittest.main()
