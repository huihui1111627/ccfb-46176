"""网页界面:标准库 http.server 实现,无第三方依赖。

运行: python3 -m backup_service.server [--port 8000] [--seed 7] [--preheat 120]
"""
from __future__ import annotations

import argparse
import json
import random
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from .models import Rules, SystemCfg
from .service import Service, ServiceConfig

PAGE = r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>雪场备份保留管理</title>
<style>
  body{font-family:-apple-system,"PingFang SC",sans-serif;margin:0;background:#f4f6f8;color:#222}
  header{background:#1f3a5f;color:#fff;padding:10px 18px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
  header h1{font-size:17px;margin:0}
  button{cursor:pointer;border:1px solid #9db4d0;background:#fff;border-radius:5px;padding:4px 12px}
  button:hover{background:#e8f0fa}
  .bar{width:220px;height:14px;background:#dde3ea;border-radius:7px;overflow:hidden;display:inline-block;vertical-align:middle}
  .bar>div{height:100%;background:#4a90d9}
  .bar>div.hot{background:#d9534f}
  main{padding:14px 18px;max-width:1500px;margin:auto}
  .card{background:#fff;border:1px solid #dde3ea;border-radius:8px;padding:12px 16px;margin-bottom:14px}
  .card h2{font-size:15px;margin:0 0 8px}
  .card h3{font-size:13px;margin:12px 0 4px;color:#456}
  table{border-collapse:collapse;width:100%;font-size:12.5px}
  th,td{border:1px solid #e3e8ee;padding:3px 7px;text-align:left;white-space:nowrap}
  th{background:#f0f4f8}
  .tag{display:inline-block;background:#e3eefb;color:#1f5fa8;border-radius:4px;padding:0 5px;margin:0 2px;font-size:11px}
  .tag.safety{background:#fdeaea;color:#b03030}
  .ok{color:#1a7f37}.bad{color:#c0392b;font-weight:600}.muted{color:#98a4b0}
  .alert-c{border-left:4px solid #c0392b}.alert-w{border-left:4px solid #e6a23c}
  .alert{padding:4px 8px;margin:3px 0;background:#fff;font-size:12.5px}
  input[type=number]{width:52px} input[type=date]{font-size:12.5px}
  .grid{display:flex;gap:18px;flex-wrap:wrap}
  .grid>div{min-width:280px;flex:1}
  .logbox{max-height:260px;overflow:auto;font-size:12px}
  .gap-off{color:#8a6d3b}.gap-miss{color:#c0392b;font-weight:600}.gap-thin{color:#98a4b0}
  #restoreResult{white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:12px;background:#f7fafc;border:1px solid #dde3ea;border-radius:6px;padding:8px;margin-top:6px}
</style>
</head>
<body>
<header>
  <h1>雪场备份保留管理</h1>
  <span>当前日期 <b id="today">-</b></span>
  <button onclick="advance(1)">前进 1 天</button>
  <button onclick="advance(7)">前进 7 天</button>
  <button onclick="advance(30)">前进 30 天</button>
  <span id="storage"></span>
</header>
<main>
  <div class="card"><h2>告警</h2><div id="alerts">无</div></div>
  <div id="systems"></div>
  <div class="card"><h2>异地复制待传队列</h2><div id="queue" class="muted">空</div></div>
  <div class="card"><h2>事件日志</h2><div id="log" class="logbox"></div></div>
</main>
<script>
const LEVEL_CN={daily:'按天',weekly:'按周',monthly:'按月',yearly:'按年',safety:'安全保底'};
const COPY_CN={ok:['✓ 在','ok'],deleted:['已删','muted'],corrupt:['校验失败','bad'],invalid:['无效','bad'],'-':['—','muted']};
const KIND_CN={full:'全量',inc:'增量'};
let STATE=null;

async function refresh(){
  STATE=await (await fetch('/api/state')).json();
  render();
}
async function advance(d){await fetch('/api/advance',{method:'POST',body:JSON.stringify({days:d})});refresh();}
async function saveRules(sys,loc){
  const g=id=>document.getElementById(`${sys}-${loc}-${id}`).value;
  await fetch('/api/rules',{method:'POST',body:JSON.stringify({system:sys,location:loc,
    daily:+g('d'),weekly:+g('w'),monthly:+g('m'),yearly:+g('y')})});
  refresh();
}
async function doRestore(sys){
  const d=document.getElementById(`rq-${sys}`).value;
  if(!d)return;
  const r=await (await fetch(`/api/restore?system=${sys}&date=${d}`)).json();
  const el=document.getElementById(`rr-${sys}`);
  if(!r.ok&&!r.pieces){el.textContent='无法恢复:'+r.reason;return;}
  let t=`查询日期 ${r.requested} → 可恢复到 ${r.as_of}`+
    (r.coverage_gap_days?`(差 ${r.coverage_gap_days} 天,该时段无有效备份)`:'(当天有备份)')+`\n`;
  t+=`预计耗时 ≈ ${r.est_hours} 小时\n恢复链:\n`;
  for(const p of r.pieces){
    t+=`  ${p.day} ${KIND_CN[p.kind]} ${p.size_gb}GB  ← ${p.from==='local'?'本地取':p.from==='offsite'?'异地取(带宽低+延迟)':'⚠ 缺失'}\n`;
  }
  if(r.reason)t+=`⚠ ${r.reason}`;
  el.textContent=t;
}
function claimsHtml(arr){
  if(!arr.length)return '<span class="muted">—</span>';
  return arr.map(l=>`<span class="tag ${l==='safety'?'safety':''}">${LEVEL_CN[l]}</span>`).join('');
}
function rulesEditor(sys,loc,label,r){
  return `<h3>${label}保留规则</h3>
  按天<input type="number" id="${sys}-${loc}-d" value="${r.daily}">
  按周<input type="number" id="${sys}-${loc}-w" value="${r.weekly}">
  按月<input type="number" id="${sys}-${loc}-m" value="${r.monthly}">
  按年<input type="number" id="${sys}-${loc}-y" value="${r.yearly}">
  <button onclick="saveRules('${sys}','${loc}')">保存</button>`;
}
function render(){
  const s=STATE;
  document.getElementById('today').textContent=s.today;
  document.getElementById('storage').innerHTML=['local','offsite'].map(l=>{
    const st=s.storage[l],pct=Math.min(100,100*st.used/st.cap).toFixed(1);
    return ` ${l==='local'?'本地':'异地'} <span class="bar"><div class="${pct>90?'hot':''}" style="width:${pct}%"></div></span> ${st.used.toFixed(0)}/${st.cap}GB`;
  }).join(' &nbsp; ');
  document.getElementById('alerts').innerHTML=s.alerts.length?
    s.alerts.map(a=>`<div class="alert ${a.level==='critical'?'alert-c':'alert-w'}">[${a.day}] ${a.message}</div>`).join(''):'无';
  document.getElementById('queue').textContent=s.offsite_queue.length?('待传备份 ID: '+s.offsite_queue.join(', ')):'空';
  document.getElementById('log').innerHTML=s.log.map(e=>`[${e.day}] ${e.msg}`).join('<br>');
  document.getElementById('systems').innerHTML=s.systems.map(sys=>{
    const GAP_CN={offseason:['停雪季·计划内','gap-off'],missing:['⚠ 异常空档','gap-miss'],thinned:['策略稀疏化','gap-thin']};
    const gaps=sys.gaps.map(g=>`<div class="${GAP_CN[g.kind][1]}">
      ${g.from} ~ ${g.to}(${g.days}天)${GAP_CN[g.kind][0]}${g.ongoing?' · 至今':''}</div>`).join('')||'<span class="muted">无空档</span>';
    const nd=['local','offsite'].map(l=>`${l==='local'?'本地':'异地'}: ${
      sys.next_deletions[l].length?sys.next_deletions[l].join(', '):'<span class="muted">暂无</span>'}`).join('<br>');
    const rows=sys.backups.map(b=>`<tr>
      <td>${b.day}</td><td>${KIND_CN[b.kind]}</td><td>${b.size_gb}</td>
      <td>${b.status==='ok'?'<span class="ok">正常</span>':b.status==='empty'?'<span class="bad">空备份</span>':'<span class="bad">体积异常</span>'}</td>
      <td>${claimsHtml(b.claims_local)}${b.protected_local?'<span class="tag safety">恢复链保护</span>':''}</td>
      <td><span class="${COPY_CN[b.local][1]}">${COPY_CN[b.local][0]}</span></td>
      <td>${claimsHtml(b.claims_offsite)}${b.protected_offsite?'<span class="tag safety">恢复链保护</span>':''}</td>
      <td><span class="${COPY_CN[b.offsite][1]}">${COPY_CN[b.offsite][0]}</span></td></tr>`).join('');
    return `<div class="card">
      <h2>${sys.label} <small class="muted">优先级 ${sys.priority} · ${sys.active_now?'当季':'停雪季'} · 连续无有效备份 ${sys.fail_streak} 天 · 可恢复点 ${sys.n_points} 个 · 最新 ${sys.latest_point||'—'}</small></h2>
      <div class="grid">
        <div>${rulesEditor(sys.name,'local','本地')}${rulesEditor(sys.name,'offsite','异地')}</div>
        <div><h3>下一批将被删除</h3>${nd}
          <h3>恢复空档</h3>${gaps}
          <h3>恢复查询</h3>
          <input type="date" id="rq-${sys.name}"> <button onclick="doRestore('${sys.name}')">查这一天怎么恢复</button>
          <div id="rr-${sys.name}"></div></div>
      </div>
      <h3>备份清单(保留级别 / 副本状态 / 校验结果)</h3>
      <table><tr><th>日期</th><th>类型</th><th>大小GB</th><th>状态</th><th>本地保留级别</th><th>本地副本</th><th>异地保留级别</th><th>异地副本</th></tr>${rows}</table>
    </div>`;
  }).join('');
}
refresh();
</script>
</body>
</html>
"""


def build_service(seed=7, preheat=120):
    cfg = ServiceConfig(
        start=date(2025, 9, 1),
        local_capacity_gb=5000, offsite_capacity_gb=3000,
        p_fail=0.02, p_empty=0.01, p_anomaly=0.01,
        p_corrupt_local=0.005, p_corrupt_offsite=0.003,
    )
    systems = [
        SystemCfg("membership", "会员卡", 1, 90, 6,
                  rules_local=Rules(7, 4, 6, 2), rules_offsite=Rules(3, 2, 3, 1)),
        SystemCfg("tickets", "票务", 2, 120, 8,
                  rules_local=Rules(7, 4, 6, 2), rules_offsite=Rules(3, 2, 3, 1)),
        SystemCfg("snowmaking", "造雪调度", 3, 150, 12,
                  rules_local=Rules(7, 4, 6, 2), rules_offsite=Rules(3, 2, 3, 1),
                  active_months=(10, 11, 12, 1, 2, 3, 4)),
    ]
    svc = Service(cfg, systems, random.Random(seed))
    svc.run_days(preheat)
    return svc


def make_handler(svc):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                self._send(200, PAGE, "text/html")
            elif u.path == "/api/state":
                self._send(200, json.dumps(svc.state()))
            elif u.path == "/api/restore":
                q = parse_qs(u.query)
                try:
                    plan = svc.restore_plan(q["system"][0], date.fromisoformat(q["date"][0]))
                    self._send(200, json.dumps(plan))
                except (KeyError, ValueError) as e:
                    self._send(400, json.dumps({"ok": False, "reason": str(e)}))
            else:
                self._send(404, "{}")

        def do_POST(self):
            u = urlparse(self.path)
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/advance":
                svc.run_days(min(int(body.get("days", 1)), 400))
                self._send(200, "{}")
            elif u.path == "/api/rules":
                svc.set_rules(body["system"], body["location"],
                              daily=body["daily"], weekly=body["weekly"],
                              monthly=body["monthly"], yearly=body["yearly"])
                self._send(200, "{}")
            else:
                self._send(404, "{}")

        def log_message(self, *a):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--preheat", type=int, default=120, help="启动前先模拟的天数")
    args = ap.parse_args()
    svc = build_service(args.seed, args.preheat)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(svc))
    print(f"模拟时钟已快进到 {svc.today.isoformat()},打开 http://127.0.0.1:{args.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
