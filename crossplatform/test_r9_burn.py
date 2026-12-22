"""2026-12-23 第九輪：網頁連點競態、座標輸入解析、路線中途斷線、大圓內插、連接埠獨占、清除與設定的先後。
只用標準庫、不接手機、不連網；子程序都是假物件。執行：cd crossplatform && py -m unittest test_r9_burn -v"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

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
  src+';return {pick,nudge,refresh,sendNudge,doSearch,getPicked:()=>picked,running:()=>!!run};');
const route={ok:true,path:[[25,121.5],[25.1,121.6]],distance_m:1000,duration_s:1000,truncated:false};
(async()=>{const out={},pg=run(document,any(),fetch,()=>0,()=>0,()=>0,()=>'家',any());await tick();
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


if __name__ == "__main__":
    unittest.main()
