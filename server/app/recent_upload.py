"""On-demand RecentClips range upload: Server API helpers + mobile-first page (/cam/recent).

The Pi scans its RecentClips (snapshot link farm) and keeps the durable upload queue on /mutable.
The Server only relays commands through the daemon command channel and shows the latest state the
Pi reported (command acks + heartbeat progress)."""
import re

import ui_shell as UI

TIME_RE = re.compile(r"^(\d{9,11}|\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?)$")
ID_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")


def _norm_time(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and TIME_RE.match(v.strip()):
        return v.strip()
    return None


def api(handler, method, action, body=None):
    """action: state | scan | enqueue | cancel | refresh. Returns (code, payload)."""
    ctrl = handler.server.control
    if action == "state" and method == "GET":
        return 200, ctrl.recent_state()
    if method != "POST":
        return 405, dict(error="method not allowed")
    body = body or {}
    if action == "scan":
        return ctrl.recent_request("recent_scan")
    if action == "refresh":
        return ctrl.recent_request("recent_status")
    if action == "enqueue":
        s, e = _norm_time(body.get("start")), _norm_time(body.get("end"))
        if s is None or e is None:
            return 400, dict(ok=False, error="bad_time", message="請提供開始與結束時間")
        return ctrl.recent_request("recent_enqueue", dict(start=s, end=e))
    if action == "cancel":
        iid = body.get("id")
        if not isinstance(iid, str) or not ID_RE.match(iid):
            return 400, dict(ok=False, error="bad_id", message="佇列項目編號錯誤")
        return ctrl.recent_request("recent_cancel", dict(id=iid))
    return 404, dict(error="unknown recent endpoint")


PAGE_CSS = r"""
.ru .card{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:16px;margin:0 0 14px}
.ru .card h2{margin:0 0 10px;font-size:19px}
.ru .row{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.ru .muted{color:var(--mut);font-size:13px}
.ru button.btn{appearance:none;border:0;border-radius:14px;padding:11px 16px;font-size:16px;font-weight:600;cursor:pointer;
  background:var(--accent)!important;color:#fff!important;touch-action:manipulation;min-height:44px}
.ru button.btn.sec{background:var(--bluebg)!important;color:var(--accent)!important;padding:8px 12px;font-size:14px;min-height:36px}
.ru button.btn.danger{background:var(--badbg)!important;color:var(--bad)!important;padding:8px 12px;font-size:14px;min-height:36px}
.ru button.btn:disabled{opacity:.45;cursor:default}
.ru .msg{font-size:14px;margin-top:10px;min-height:18px}
.ru .msg.err{color:var(--bad)} .ru .msg.ok{color:var(--ok)}
.ru .seg{border:1px solid var(--line);border-radius:16px;padding:12px;margin-top:10px;cursor:pointer;background:var(--panel2)}
.ru .seg.on{border-color:var(--accent);box-shadow:0 0 0 2px rgba(0,122,255,.18);background:#fff}
.ru .seg .t{font-weight:600;font-size:16px;overflow-wrap:anywhere}
.ru .seg .m{color:var(--mut);font-size:13px;margin-top:4px}
.ru .pick{margin-top:12px;display:grid;grid-template-columns:minmax(0,1fr);gap:10px}
.ru .pick label{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--mut);min-width:0}
.ru .pick select{font:inherit;font-size:16px;color:var(--txt);border:1px solid var(--line);border-radius:12px;
  padding:9px 10px;background:#fff;width:100%;box-sizing:border-box;min-width:0;max-width:100%}
.ru .quick{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.ru .quick button{border:1px solid var(--line);background:#fff;border-radius:999px;padding:7px 12px;font-size:14px;color:var(--accent);cursor:pointer}
.ru .prev{margin-top:12px;padding:12px;border-radius:14px;background:var(--bluebg);font-size:15px}
.ru .prev b{font-size:18px}
.ru .qi{border-top:1px solid var(--line);padding:12px 0;display:flex;flex-direction:column;gap:6px}
.ru .qi:first-child{border-top:0}
.ru .qi .top{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.ru .qi .t{font-weight:600;font-size:15px;overflow-wrap:anywhere}
.ru .chip{display:inline-block;border-radius:999px;padding:3px 10px;font-size:12px;font-weight:600;white-space:nowrap}
.ru .chip.pending{background:var(--warnbg);color:#9a5b00}.ru .chip.transferring{background:var(--bluebg);color:var(--accent)}
.ru .chip.completed{background:var(--okbg);color:#1d7a36}.ru .chip.expired{background:var(--greybg);color:var(--mut)}
.ru .chip.cancelled{background:var(--greybg);color:var(--mut)}
.ru .bar{height:6px;border-radius:3px;background:var(--greybg);overflow:hidden}
.ru .bar i{display:block;height:100%;background:var(--accent)}
.ru .bar i.ok{background:var(--ok)}
.ru a.lnk{font-size:14px;text-decoration:none}
.ru .pill{font-size:12px;border-radius:999px;padding:3px 9px;background:var(--greybg);color:var(--mut)}
.ru .pill.on{background:var(--okbg);color:#1d7a36}
.ruentry{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:0 0 12px;padding:12px 16px;
  border-radius:18px;background:rgba(255,255,255,.75);box-shadow:0 2px 12px rgba(0,0,0,.04);text-decoration:none;color:inherit}
.ruentry b{font-size:16px}
.ruentry span.s{display:block;color:var(--mut);font-size:13px;margin-top:2px}
.ruentry .go{color:var(--accent);font-size:15px;white-space:nowrap}
"""


PAGE_JS = r"""
(function(){
'use strict';
var S={state:null, selKey:null, busy:false};
function $(s){return document.querySelector(s)}
function esc(x){return String(x==null?'':x).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function pad(n){return (n<10?'0':'')+n}
function D(t){return new Date(t*1000)}
function ymd(t){var d=D(t);return d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())}
function hm(t){var d=D(t);return pad(d.getHours())+':'+pad(d.getMinutes())}
function mdhm(t){var d=D(t);return pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '+hm(t)}
function size(b){b=b||0;if(b>=1073741824)return (b/1073741824).toFixed(2)+' GB';if(b>=1048576)return (b/1048576).toFixed(1)+' MB';return Math.round(b/1024)+' KB'}
function dur(sec){var m=Math.max(0,Math.round(sec/60)),h=Math.floor(m/60);m=m%60;return h?(h+' 小時'+(m?' '+m+' 分':'')):(m+' 分鐘')}
function ago(t){if(!t)return '';var s=Math.max(0,Date.now()/1000-t);if(s<60)return '剛剛';if(s<3600)return Math.floor(s/60)+' 分鐘前';if(s<86400)return Math.floor(s/3600)+' 小時前';return Math.floor(s/86400)+' 天前'}
var ST={pending:'等待上傳',transferring:'傳輸中',completed:'已完成',expired:'已過期',cancelled:'已取消'};
function msg(id,text,cls){var e=$(id);e.textContent=text||'';e.className='msg '+(cls||'')}
function api(path,body){
  var o=body===undefined?{cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json','X-TeslaUSB-UI':'1'},body:JSON.stringify(body)};
  return fetch(path,o).then(function(r){return r.json().then(function(j){j._code=r.status;return j})});
}
function cmdPending(c){return !!(c&&(c.status==='queued'||c.status==='dispatched'))}
function segs(){var sc=S.state&&S.state.scan;return (sc&&sc.segments)||[]}
function selSeg(){var k=S.selKey;if(!k)return null;return segs().filter(function(s){return s.start===k})[0]||null}
function renderHead(){
  var st=S.state||{};
  $('#conn').textContent=st.connected?'Pi 在線':'Pi 離線';
  $('#conn').className='pill'+(st.connected?' on':'');
  $('#scan').disabled=!st.connected||S.busy;
  if(st.paused){$('#pausenote').hidden=false}else{$('#pausenote').hidden=true}
}
function renderScan(){
  var st=S.state||{}, sc=st.scan, c=(st.commands||{}).recent_scan;
  var box=$('#segs');
  if(cmdPending(c)){msg('#scanmsg','Pi 正在掃描循環錄影，請稍候…')}
  else if(c&&c.status==='failed'&&(!sc||(c.completed_at||0)>(sc.received_at||0))){msg('#scanmsg','掃描失敗：'+(c.error||'未知錯誤'),'err')}
  else if($('#scanmsg').textContent.indexOf('正在掃描')>=0||$('#scanmsg').textContent.indexOf('送出掃描')>=0){msg('#scanmsg',sc?'掃描完成':'')}
  if(!sc){box.innerHTML='<div class="muted" style="margin-top:8px">尚未取得循環錄影清單。Pi 每次連線時會自動更新；也可以在 Pi 在線時按下「掃描循環錄影」。</div>';$('#picker').hidden=true;return}
  var ss=segs();
  var src=sc.source==='auto'?' · Pi 連線時自動更新':'';
  var off=st.connected?'':' · Pi 目前離線，顯示上次更新的清單';
  var h='<div class="muted" style="margin-top:8px">上次更新 '+esc(sc.scanned_text||'')+'（'+esc(ago(sc.scanned_at))+'）'+src+off+' · 共 '+ss.length+' 個時段 · '+esc(sc.clip_count||0)+' 個檔案 · '+esc(size(sc.bytes))+'</div>';
  if(!ss.length){h+='<div class="muted" style="margin-top:8px">目前沒有可挑選的循環錄影。</div>'}
  ss.forEach(function(s){
    var cross=ymd(s.end-1)!==ymd(s.start);
    h+='<div class="seg'+(S.selKey===s.start?' on':'')+'" data-start="'+s.start+'" role="button" tabindex="0">'+
       '<div class="t">'+esc(ymd(s.start))+'　'+esc(hm(s.start))+' ～ '+esc(hm(s.end))+(cross?'（跨日）':'')+'</div>'+
       '<div class="m">約 '+esc(dur(s.end-s.start))+' · '+esc(s.minute_count)+' 段 · '+esc(s.clip_count)+' 個檔案 · 約 '+esc(size(s.bytes))+'</div></div>';
  });
  box.innerHTML=h;
  Array.prototype.forEach.call(box.querySelectorAll('.seg'),function(el){
    el.onclick=function(){selectSeg(+el.getAttribute('data-start'))};
  });
  var s=selSeg();
  if(S.selKey&&!s){S.selKey=null;$('#picker').hidden=true}
  else if(s){fillPicker(s,true)}
}
function fillPicker(s,keep){
  var mins=s.minutes||[], a=$('#st'), b=$('#en');
  var pa=keep?+a.value:null, pb=keep?+b.value:null;
  var vals=mins.map(function(m){return m[0]});
  a.innerHTML=mins.map(function(m){return '<option value="'+m[0]+'">'+esc(mdhm(m[0]))+'</option>'}).join('');
  b.innerHTML=mins.map(function(m){return '<option value="'+m[0]+'">'+esc(mdhm(m[0]).slice(0,6)+hm(m[0]+59))+'</option>'}).join('');
  a.value=String(vals.indexOf(pa)>=0?pa:vals[0]);
  b.value=String(vals.indexOf(pb)>=0?pb:vals[vals.length-1]);
  $('#picker').hidden=false;
  preview();
}
function selectSeg(k){
  var changed=S.selKey!==k;
  S.selKey=k;
  var s=selSeg(); if(!s)return;
  renderScan();
  if(changed){fillPicker(s,false);$('#picker').scrollIntoView({behavior:'smooth',block:'nearest'})}
}
function preview(){
  var s=selSeg(); if(!s)return;
  var a=+$('#st').value, b=+$('#en').value;
  var n=0, bytes=0, mins=0;
  (s.minutes||[]).forEach(function(m){ if(m[0]>=a&&m[0]<=b){n+=m[1];bytes+=m[2];mins++} });
  var bad=b<a;
  $('#prev').innerHTML=bad?'<span style="color:var(--bad)">結束時間必須晚於開始時間</span>':
    ('預計上傳 <b>'+n+'</b> 個檔案 · <b>'+esc(size(bytes))+'</b><br><span class="muted">'+esc(ymd(a)+' '+hm(a))+' ～ '+esc(hm(b+59))+' · '+mins+' 段（每段約 1 分鐘，含各鏡頭）</span>');
  $('#enq').disabled=bad||!n||!(S.state&&S.state.connected)||S.busy;
}
function renderQueue(){
  var st=S.state||{}, q=st.queue, box=$('#queue');
  var items=(q&&q.items)||[];
  if(!items.length){box.innerHTML='<div class="muted">目前沒有上傳項目。</div>';return}
  box.innerHTML=items.map(function(it){
    var total=it.total||0, done=it.done||0, pct=total?Math.round(done*100/total):0;
    var s=it.status||'pending';
    var cs=it.clip_start||it.start, ce=it.clip_end||it.end;
    var h='<div class="qi"><div class="top"><div class="t">'+esc(ymd(cs)+' '+hm(cs))+' ～ '+esc(ymd(ce)!==ymd(cs)?mdhm(ce):hm(ce))+'</div><span class="chip '+esc(s)+'">'+esc(ST[s]||s)+'</span></div>';
    h+='<div class="muted">'+total+' 個檔案 · '+esc(size(it.bytes_total))+' · 已傳 '+done+(it.expired?' · 過期 '+it.expired:'')+' · 加入於 '+esc(ago(it.created_at))+'</div>';
    h+='<div class="bar"><i class="'+(s==='completed'?'ok':'')+'" style="width:'+pct+'%"></i></div>';
    h+='<div class="row"><span class="muted">'+esc(it.folder||'')+'</span><span>';
    if(s==='pending'||s==='transferring') h+='<button type="button" class="btn danger" data-cancel="'+esc(it.id)+'">取消</button> ';
    if(done>0) h+='<a class="lnk" href="/cam#e='+encodeURIComponent(it.cam_id||('RecentClips/'+it.folder))+'">在影片庫查看 ›</a>';
    h+='</span></div></div>';
    return h;
  }).join('');
  Array.prototype.forEach.call(box.querySelectorAll('[data-cancel]'),function(b){
    b.onclick=function(){ if(!confirm('確定取消這個上傳項目？已傳完的檔案會保留在 Server。'))return;
      api('/web/recent/cancel',{id:b.getAttribute('data-cancel')}).then(function(j){
        msg('#qmsg',j.ok?'已送出取消請求…':(j.message||j.error||'取消失敗'),j.ok?'ok':'err'); setTimeout(load,2000)}).catch(function(e){msg('#qmsg','取消失敗：'+e,'err')})};
  });
}
function load(){
  return api('/web/recent/state').then(function(j){
    S.state=j;renderHead();renderScan();renderQueue();
    var c=(j.commands||{}).recent_enqueue;
    if(c&&c.status==='failed'&&Date.now()/1000-(c.completed_at||0)<90){msg('#enqmsg','加入失敗：'+(c.error||''),'err')}
    else if(c&&c.status==='acked'&&$('#enqmsg').textContent.indexOf('已送出')>=0){msg('#enqmsg','已加入上傳佇列，Pi 會在可連線時自動上傳，中斷後會自動續傳。','ok')}
    var k=(j.commands||{}).recent_cancel;
    if(k&&k.status==='failed'&&Date.now()/1000-(k.completed_at||0)<60){msg('#qmsg','取消失敗：'+(k.error||''),'err')}
    else if(k&&k.status==='acked'&&$('#qmsg').textContent.indexOf('已送出')>=0){msg('#qmsg','已取消','ok')}
  }).catch(function(e){msg('#scanmsg','讀取狀態失敗：'+e,'err')});
}
document.addEventListener('DOMContentLoaded',function(){
  $('#scan').onclick=function(){S.busy=true;renderHead();msg('#scanmsg','送出掃描要求…');
    api('/web/recent/scan',{}).then(function(j){msg('#scanmsg',j.ok?'Pi 正在掃描循環錄影，請稍候…':(j.message||j.error||'送出失敗'),j.ok?'':'err')})
    .catch(function(e){msg('#scanmsg','送出失敗：'+e,'err')}).then(function(){S.busy=false;load()})};
  $('#refresh').onclick=function(){api('/web/recent/refresh',{}).catch(function(){});load()};
  $('#st').onchange=preview; $('#en').onchange=preview;
  $('#all').onclick=function(){var s=selSeg();if(!s)return;var m=s.minutes||[];if(!m.length)return;$('#st').value=String(m[0][0]);$('#en').value=String(m[m.length-1][0]);preview()};
  $('#last10').onclick=function(){var s=selSeg();if(!s)return;var m=s.minutes||[];if(!m.length)return;var last=m[m.length-1][0],from=last-9*60;
    var f=m.filter(function(x){return x[0]>=from})[0]||m[0];$('#st').value=String(f[0]);$('#en').value=String(last);preview()};
  $('#enq').onclick=function(){
    var a=+$('#st').value, b=+$('#en').value+59;
    S.busy=true;preview();msg('#enqmsg','送出中…');
    api('/web/recent/enqueue',{start:a,end:b}).then(function(j){msg('#enqmsg',j.ok?'已送出，等待 Pi 加入佇列…':(j.message||j.error||'加入失敗'),j.ok?'':'err')})
    .catch(function(e){msg('#enqmsg','送出失敗：'+e,'err')}).then(function(){S.busy=false;setTimeout(load,2500);preview()});
  };
  load(); setInterval(load,5000);
});
})();
"""


def recent_page(css=""):
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
           "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='light'>"
           "<title>挑選循環錄影上傳 · TeslaUSB</title><style>" + css + PAGE_CSS + "</style></head><body><main class='ru'>"
           "<header class='top'></header>"
           "<div class='row' style='margin:0 2px 12px'><a class='lnk' href='/cam'>‹ 返回影片庫</a><span class='pill' id='conn'>…</span></div>"
           "<section class='card'><h2>掃描循環錄影</h2>"
           "<div class='muted'>列出 Pi 快照中仍保留的循環錄影（RecentClips）時段。Pi 每次連線時會自動更新這份清單，離線時仍可查看上次更新的結果。挑選的片段會併入原本的上傳流程，計入待傳數量與進度，中斷後會自動續傳。</div>"
           "<div class='muted' id='pausenote' hidden style='color:var(--warn);margin-top:6px'>上傳目前已暫停，佇列中的項目會在恢復上傳後傳送。</div>"
           "<div class='row' style='margin-top:12px'><button type='button' class='btn' id='scan'>掃描循環錄影</button></div>"
           "<div class='msg' id='scanmsg'></div><div id='segs'></div>"
           "<div id='picker' hidden><h2 style='margin-top:18px'>選擇時段</h2><div class='pick'>"
           "<label>開始時間<select id='st'></select></label><label>結束時間<select id='en'></select></label></div>"
           "<div class='quick'><button type='button' id='all'>整個時段</button><button type='button' id='last10'>最後 10 分鐘</button></div>"
           "<div class='prev' id='prev'></div>"
           "<div class='row' style='margin-top:12px'><button type='button' class='btn' id='enq'>加入上傳佇列</button></div>"
           "<div class='msg' id='enqmsg'></div></div></section>"
           "<section class='card'><div class='row'><h2 style='margin:0'>上傳佇列</h2><button type='button' class='btn sec' id='refresh'>重新整理</button></div>"
           "<div class='msg' id='qmsg'></div><div id='queue' style='margin-top:8px'></div></section>"
           "<footer>時間為台北時間。佇列保存在 Pi 上，重新開機後仍會保留。</footer>"
           "</main><script>" + PAGE_JS + "</script></body></html>")
    return UI.decorate(doc, "clips", "挑選循環錄影",
                       "<p>掃描 Pi 上保留的循環錄影，挑選時段加入上傳佇列。上傳完成後可在影片庫的「最近片段」中播放。</p>")


def entry_card_html():
    return ("<style>.ruentry{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:0 0 12px;padding:12px 16px;"
            "border-radius:18px;background:var(--panel,#fff);box-shadow:0 2px 12px rgba(0,0,0,.04);text-decoration:none;color:inherit}"
            ".ruentry b{font-size:16px}.ruentry .s{display:block;color:var(--mut,#8E8E93);font-size:13px;margin-top:2px}"
            ".ruentry .go{color:var(--accent,#007AFF);font-size:15px;white-space:nowrap}</style>"
            "<a class='ruentry' href='/cam/recent'><span><b>挑選循環錄影上傳</b>"
            "<span class='s'>從 Pi 保留的循環錄影中挑選時段上傳到 Server</span></span><span class='go'>開啟 ›</span></a>")
