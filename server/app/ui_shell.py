"""Shared UI shell for the TeslaUSB web pages: 4-tab navigation, PWA head tags, help sheet, PWA assets.

All pages (/, /cam, /diagnostics, /settings, /manage, /manage/storage) go through decorate(), which
- injects the PWA <meta>/<link> tags and the shared stylesheet into <head>,
- replaces the page's own <header class='top'> with the shared header (title + ? help + desktop tabs),
- moves the page's footer explanations into the ? help sheet (no inline helper text on the main screen),
- appends the fixed mobile bottom tab bar and the help sheet.
"""
import html as _html
import json
import re
import struct
import zlib

TABS = (
    ("home", "/", "總覽", "<path d='M3 11.5 12 4l9 7.5'/><path d='M5.5 10v10h13V10'/>"),
    ("clips", "/cam", "影片", "<rect x='3' y='6' width='13' height='12' rx='2.5'/><path d='m16 10 5-3v10l-5-3'/>"),
    ("diag", "/diagnostics", "診斷", "<path d='M3 12h4l2.5-6 4 12 2.5-6h5'/>"),
    ("settings", "/settings", "設定", "<circle cx='12' cy='12' r='3'/><path d='M12 2.8v3M12 18.2v3M2.8 12h3M18.2 12h3M5.5 5.5l2.1 2.1M16.4 16.4l2.1 2.1M5.5 18.5l2.1-2.1M16.4 7.6l2.1-2.1'/>"),
)

PWA_HEAD = (
    "<link rel='manifest' href='/manifest.webmanifest'>"
    "<meta name='theme-color' content='#F2F2F7'>"
    "<meta name='apple-mobile-web-app-capable' content='yes'>"
    "<meta name='mobile-web-app-capable' content='yes'>"
    "<meta name='apple-mobile-web-app-status-bar-style' content='black-translucent'>"
    "<meta name='apple-mobile-web-app-title' content='TeslaUSB'>"
    "<link rel='apple-touch-icon' href='/apple-touch-icon.png'>"
    "<link rel='icon' href='/icon.svg' type='image/svg+xml'>"
)

SW_JS = """/* TeslaUSB minimal service worker: registers cleanly and never caches API / live data. */
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', function (e) {
  /* Pass everything through to the network (never intercepts responses): /api/*, /web/*, /cam/*, /chime/*, SSE /api/stream. */
  return;
});
"""

SW_REGISTER_JS = """<script>(function(){if(!('serviceWorker' in navigator))return;
function reg(){try{navigator.serviceWorker.register('/sw.js',{scope:'/'}).catch(function(){})}catch(e){}}
if(document.readyState==='complete')reg();else window.addEventListener('load',reg);})();</script>"""

HELP_JS = """<script>(function(){
var sheet=document.getElementById('helpsheet'), back=document.getElementById('helpback');
if(!sheet)return;
function open(){sheet.hidden=false;back.hidden=false;document.body.classList.add('help-open');var c=sheet.querySelector('.help-close');if(c)c.focus();}
function close(){sheet.hidden=true;back.hidden=true;document.body.classList.remove('help-open');}
document.addEventListener('click',function(ev){var t=ev.target;if(!t.closest)return;
 if(t.closest('[data-help-open]')){open();return}
 if(t.closest('[data-help-close]')||t===back){close();}});
document.addEventListener('keydown',function(ev){if(ev.key==='Escape'&&!sheet.hidden)close()});
})();</script>"""

ICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'>"
    "<rect width='512' height='512' rx='112' fill='#0b0f14'/>"
    "<rect x='14' y='14' width='484' height='484' rx='100' fill='none' stroke='#1f2a38' stroke-width='8'/>"
    "<path d='M96 372 V236 c0-46 38-84 84-84 h152 c46 0 84 38 84 84 v136' fill='none' stroke='#e8eef6' stroke-width='34' stroke-linecap='round'/>"
    "<path d='M150 262 h212' stroke='#e8eef6' stroke-width='26' stroke-linecap='round'/>"
    "<path d='M118 318 h70 l26-44 34 78 28-52 20 18 h98' fill='none' stroke='#3ddc97' stroke-width='22' stroke-linecap='round' stroke-linejoin='round'/>"
    "</svg>"
)


def _png_chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def _icon_png(size=180):
    """Draw the app icon (dark tile, white arch 'garage/car' outline, green pulse line) without Pillow."""
    ss = 3  # supersampling
    W = size * ss
    bg = (11, 15, 20)
    fg = (232, 238, 246)
    ok = (61, 220, 151)
    px = [bg] * (W * W)

    def S(v):
        return v * W / 512.0

    def disc(cx, cy, r, col):
        cx, cy, r = S(cx), S(cy), S(r)
        x0, x1 = max(0, int(cx - r - 1)), min(W - 1, int(cx + r + 1))
        y0, y1 = max(0, int(cy - r - 1)), min(W - 1, int(cy + r + 1))
        r2 = r * r
        for y in range(y0, y1 + 1):
            dy = y + 0.5 - cy
            for x in range(x0, x1 + 1):
                dx = x + 0.5 - cx
                if dx * dx + dy * dy <= r2:
                    px[y * W + x] = col

    def line(x1, y1, x2, y2, w, col):
        disc(x1, y1, w / 2.0, col)
        disc(x2, y2, w / 2.0, col)
        ax, ay, bx, by = S(x1), S(y1), S(x2), S(y2)
        hw = S(w) / 2.0
        pad = hw + 2
        X0, X1 = max(0, int(min(ax, bx) - pad)), min(W - 1, int(max(ax, bx) + pad))
        Y0, Y1 = max(0, int(min(ay, by) - pad)), min(W - 1, int(max(ay, by) + pad))
        vx, vy = bx - ax, by - ay
        L2 = vx * vx + vy * vy or 1.0
        for y in range(Y0, Y1 + 1):
            for x in range(X0, X1 + 1):
                t = ((x + 0.5 - ax) * vx + (y + 0.5 - ay) * vy) / L2
                t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                dx = x + 0.5 - (ax + t * vx)
                dy = y + 0.5 - (ay + t * vy)
                if dx * dx + dy * dy <= hw * hw:
                    px[y * W + x] = col

    def arc(cx, cy, r, a0, a1, w, col):
        import math
        steps = 90
        prev = None
        for i in range(steps + 1):
            a = math.radians(a0 + (a1 - a0) * i / steps)
            p = (cx + r * math.cos(a), cy + r * math.sin(a))
            if prev:
                line(prev[0], prev[1], p[0], p[1], w, col)
            prev = p

    # arch
    line(96, 372, 96, 236, 34, fg)
    line(416, 372, 416, 236, 34, fg)
    arc(180, 236, 84, 180, 270, 34, fg)
    arc(332, 236, 84, 270, 360, 34, fg)
    line(180, 152, 332, 152, 34, fg)
    line(150, 262, 362, 262, 26, fg)
    pts = [(118, 318), (188, 318), (214, 274), (248, 352), (276, 300), (296, 318), (394, 318)]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        line(x1, y1, x2, y2, 22, ok)

    # downsample
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            r = g = b = 0
            for j in range(ss):
                base = (y * ss + j) * W + x * ss
                for i in range(ss):
                    c = px[base + i]
                    r += c[0]; g += c[1]; b += c[2]
            n = ss * ss
            row += bytes((r // n, g // n, b // n))
        rows.append(bytes(row))
    raw = b"".join(rows)
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(raw, 9)) + _png_chunk(b"IEND", b""))


_PNG_CACHE = {}


def icon_png(size=180):
    if size not in _PNG_CACHE:
        _PNG_CACHE[size] = _icon_png(size)
    return _PNG_CACHE[size]


def manifest():
    return json.dumps({
        "name": "TeslaUSB 監控",
        "short_name": "TeslaUSB",
        "description": "TeslaUSB 上傳監控、行車紀錄、連線診斷與設定",
        "lang": "zh-Hant",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "any",
        "background_color": "#F2F2F7",
        "theme_color": "#F2F2F7",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
            {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }, ensure_ascii=False)


def _icon(paths):
    return ("<svg class='ti' viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='1.8' "
            "stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>%s</svg>" % paths)


def top_nav(active):
    out = ["<nav class='tabs-top' aria-label='主要分頁'>"]
    for key, href, label, _ in TABS:
        on = key == active
        out.append("<a href='%s'%s>%s</a>" % (href, " class='on' aria-current='page'" if on else "", label))
    out.append("</nav>")
    return "".join(out)


def bottom_nav(active):
    out = ["<nav class='tabbar' id='tabbar' aria-label='主要分頁'><div class='tabs'>"]
    mini = ""
    for key, href, label, icon in TABS:
        on = key == active
        if on:
            mini = icon
        out.append("<a href='%s'%s>%s<span>%s</span></a>" % (href, " class='on' aria-current='page'" if on else "", _icon(icon), label))
    out.append("</div><button type='button' class='tabmini' id='tabmini' aria-label='展開分頁列'>%s</button></nav>" % _icon(mini or TABS[0][3]))
    return "".join(out)


DETAIL_VIEW = ("<div class='dv' id='detailview' role='dialog' aria-modal='true' aria-labelledby='dv-title' aria-hidden='true'>"
               "<div class='dv-bar'><button type='button' class='dv-back' data-dv-close aria-label='返回'>"
               "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'><path d='M15 5l-7 7 7 7'/></svg>"
               "</button><h2 class='dv-title' id='dv-title'>詳情</h2><span></span></div>"
               "<div class='dv-body' id='dv-body'></div></div>")

SHELL_JS = """<script>(function(){
var bar=document.getElementById('tabbar');
if(bar){
 var lastY=window.scrollY||0, mini=false;
 function setMini(m){ if(m===mini)return; mini=m; bar.classList.toggle('mini',m);
   var mb=document.getElementById('tabmini'); if(mb)mb.setAttribute('aria-label',m?'展開分頁列':'分頁列'); }
 window.addEventListener('scroll',function(){
   var y=window.scrollY||0, dy=y-lastY;
   if(document.body.classList.contains('dv-open'))return;
   if(y<=40){setMini(false);lastY=y;return}
   if(dy>6){setMini(true);lastY=y}
   else if(dy<-6){setMini(false);lastY=y}
 },{passive:true});
 var mb=document.getElementById('tabmini');
 if(mb)mb.addEventListener('click',function(){setMini(false)});
}
var dv=document.getElementById('detailview'), body=document.getElementById('dv-body'), title=document.getElementById('dv-title');
var lastFocus=null;
var detailCache={};
var detailReqId=0;
function detailSkeleton(){
 return "<div class='sk-stack'><div class='sk-card'><div class='sk-row'><div class='sk-ico'></div><div style='flex:1'><div class='sk-line w60'></div><div class='sk-line w40' style='margin-top:8px'></div></div></div></div>"+
  "<div class='sk-card'><div class='sk-line w80'></div><div class='sk-line w60' style='margin-top:12px'></div><div class='sk-line w70' style='margin-top:12px'></div><div class='sk-line w50' style='margin-top:12px'></div></div>"+
  "<div class='sk-card'><div class='sk-line w90'></div><div class='sk-line w75' style='margin-top:12px'></div></div></div>";
}
function loadDetailUrl(url, live){
 var rid=++detailReqId;
 if(!live && detailCache[url]){ body.innerHTML=detailCache[url]; return; }
 body.innerHTML=detailSkeleton();
 fetch(url,{cache:'no-store'}).then(function(r){
  if(!r.ok) throw new Error('HTTP '+r.status);
  return r.text();
 }).then(function(html){
  if(rid!==detailReqId) return;
  if(!live) detailCache[url]=html;
  body.innerHTML=html;
 }).catch(function(){
  if(rid!==detailReqId) return;
  body.innerHTML="<div class='async-err'><p>無法載入連線詳情，請稍後重試。</p><button type='button' class='btn primary' data-dv-retry='1'>重新載入</button></div>";
  var rb=body.querySelector('[data-dv-retry]');
  if(rb) rb.addEventListener('click',function(){ loadDetailUrl(url, live); });
 });
}
function openDetail(card){
 if(!dv)return;
 var tpl=card.querySelector('.dtpl');
 var url=card.getAttribute('data-detail-url');
 if(!tpl && !url)return;
 title.textContent=card.getAttribute('data-dv-title')||'詳情';
 lastFocus=card;
 dv.classList.add('open'); dv.setAttribute('aria-hidden','false'); document.body.classList.add('dv-open');
 dv.scrollTop=0;
 try{history.pushState({dv:1},'');}catch(e){}
 var bk=dv.querySelector('.dv-back'); if(bk)bk.focus({preventScroll:true});
 if(tpl){ body.innerHTML=tpl.innerHTML; }
 else { loadDetailUrl(url, card.classList.contains('live')); }
}
function closeDetail(fromPop){
 if(!dv||!dv.classList.contains('open'))return;
 dv.classList.remove('open'); dv.setAttribute('aria-hidden','true'); document.body.classList.remove('dv-open');
 if(!fromPop&&history.state&&history.state.dv){try{history.back();}catch(e){}}
 if(lastFocus&&lastFocus.focus)try{lastFocus.focus({preventScroll:true})}catch(e){}
}
window.TSUSB_OPEN_DETAIL=openDetail;
document.addEventListener('click',function(ev){
 var t=ev.target; if(!t.closest)return;
 if(t.closest('[data-dv-close]')){closeDetail(false);return}
 if(t.closest('a,button,input,select,summary,label')&&!t.closest('[data-detail]'))return;
 var card=t.closest('[data-detail]');
 if(card&&!card.closest('.dv')){ev.preventDefault();openDetail(card);}
});
document.addEventListener('keydown',function(ev){
 if(ev.key==='Escape'){closeDetail(false);return}
 if((ev.key==='Enter'||ev.key===' ')&&ev.target&&ev.target.matches&&ev.target.matches('[data-detail]')){ev.preventDefault();openDetail(ev.target);}
});
window.addEventListener('popstate',function(){closeDetail(true)});
/* diagnostics summary segmented filter */
function hbFmt(n){
 var u=['B','KB','MB','GB','TB'],i=0; n=+n||0;
 while(n>=1024&&i<u.length-1){n/=1024;i++;}
 return i===0?(Math.round(n)+' '+u[i]):(n.toFixed(1)+' '+u[i]);
}
function applyFilter(f){
 var now=Date.now()/1000;
 var mid=new Date(); mid.setHours(0,0,0,0); var midnight=mid.getTime()/1000;
 document.querySelectorAll('[data-filter]').forEach(function(b){b.classList.toggle('on',b.getAttribute('data-filter')===f)});
 var m={sessions:0,ok:0,bad:0,files:0,bytes:0,wifi:0};
 document.querySelectorAll('[data-rec]').forEach(function(c){
   var ts=parseFloat(c.getAttribute('data-ts')||'0');
   var ok=true;
   if(f==='week')ok=(now-ts)<=7*86400;
   else if(f==='today')ok=ts>=midnight;
   c.classList.toggle('hidden-f',!ok);
   if(!ok)return;
   if(c.getAttribute('data-rec')==='s'){
     m.sessions++;
     var o=c.getAttribute('data-outcome')||'';
     if(o==='failed'||(!o&&c.getAttribute('data-bad')==='1'))m.bad++;
     else if(o!=='ended')m.ok++;
     m.files+=parseInt(c.getAttribute('data-files')||'0',10)||0;
     m.bytes+=parseFloat(c.getAttribute('data-bytes')||'0')||0;
   } else if(c.getAttribute('data-rec')==='w'&&c.getAttribute('data-kind')==='connected'){ m.wifi++; }
 });
 document.querySelectorAll('[data-metric]').forEach(function(el){
   var k=el.getAttribute('data-metric');
   el.textContent=(k==='bytes')?hbFmt(m.bytes):String(m[k]);
 });
 document.querySelectorAll('.more-fold').forEach(function(d){ if(f!=='all')d.open=true; });
}
document.addEventListener('click',function(ev){var t=ev.target.closest&&ev.target.closest('[data-filter]'); if(t)applyFilter(t.getAttribute('data-filter'))});
window.TSUSB_APPLY_FILTER=applyFilter;
/* /diagnostics opens on 今天 */
if(document.querySelector(".segp [data-filter='today']")){applyFilter('today');}
/* background async page hydration with sessionStorage stale-while-revalidate */
var CACHE_PFX='tsusb_p_v1_';
function hydrateEl(el, key, fromCache){
 if(key==='diagnostics'){
  var on=document.querySelector('.segp [data-filter].on');
  applyFilter(on?(on.getAttribute('data-filter')||'today'):'today');
  if(typeof window.TSUSB_INIT_CONNLOG==='function') window.TSUSB_INIT_CONNLOG();
 }
 if(key==='overview'){
  var st=document.getElementById('stamp');
  if(st && !fromCache){ var t=new Date(), p2=function(n){return (n<10?'0':'')+n;}; st.textContent='更新於 '+p2(t.getHours())+':'+p2(t.getMinutes())+':'+p2(t.getSeconds()); }
  if(typeof window.rtApply==='function') window.rtApply();
 }
 if(key==='settings'){
  if(typeof window.sentryDim==='function') window.sentryDim();
  if(typeof window.wifiInit==='function') window.wifiInit();
 }
 if(typeof window.rtApply==='function') window.rtApply();
}
function loadAsyncBox(el){
 var url=el.getAttribute('data-async-url');
 var key=el.getAttribute('data-cache-key')||url;
 if(!url) return;
 var cached=null;
 try{ cached=sessionStorage.getItem(CACHE_PFX+key); }catch(e){}
 if(cached){
  el.innerHTML=cached;
  el.setAttribute('data-hydrated','cache');
  hydrateEl(el, key, true);
 }
 var ctrl=typeof AbortController!=='undefined'?new AbortController():null;
 var timer=ctrl?setTimeout(function(){ctrl.abort();},15000):null;
 fetch(url,{cache:'no-store',signal:ctrl?ctrl.signal:undefined}).then(function(r){
  if(timer) clearTimeout(timer);
  if(!r.ok) throw new Error('HTTP '+r.status);
  return r.text();
 }).then(function(html){
  if(html!==cached){
   el.innerHTML=html;
   try{ sessionStorage.setItem(CACHE_PFX+key, html); }catch(e){}
  }
  el.setAttribute('data-hydrated','fresh');
  hydrateEl(el, key, false);
 }).catch(function(){
  if(timer) clearTimeout(timer);
  if(cached) return;
  el.innerHTML="<div class='async-err'><p>載入資料失敗，請確認連線後重試。</p><button type='button' class='btn primary' data-async-retry='1'>重新載入</button></div>";
  var rb=el.querySelector('[data-async-retry]');
  if(rb) rb.addEventListener('click',function(){ loadAsyncBox(el); });
 });
}
window.TSUSB_LOAD_ASYNC=loadAsyncBox;
document.querySelectorAll('[data-async-url]').forEach(loadAsyncBox);
})();</script>"""


def header(title, active, subtitle_html=""):
    sub = ("<div class='sub'>%s</div>" % subtitle_html) if subtitle_html else ""
    return ("<header class='top appbar'><div class='ttl'><h1>%s</h1>%s</div>"
            "<div class='acts'>%s<button type='button' class='helpbtn' data-help-open aria-label='說明' title='說明'>?</button></div></header>"
            % (_html.escape(title), sub, top_nav(active)))


def help_sheet(title, body_html):
    return ("<div class='helpback' id='helpback' hidden></div>"
            "<section class='helpsheet' id='helpsheet' role='dialog' aria-modal='true' aria-labelledby='helptitle' hidden>"
            "<div class='help-grip'></div><div class='help-head'><h2 id='helptitle'>%s</h2>"
            "<button type='button' class='help-close' data-help-close aria-label='關閉'>✕</button></div>"
            "<div class='help-body'>%s</div></section>" % (_html.escape(title), body_html or "<p>這個頁面沒有其他說明。</p>"))


SHELL_CSS = r"""
/* ================= iOS 26 Liquid Glass shell (light) ================= */
:root{color-scheme:light;
 --bg:#F2F2F7;--panel:#FFFFFF;--panel2:#F7F7FA;--line:rgba(60,60,67,.12);
 --txt:#000000;--mut:#8E8E93;--accent:#007AFF;--accent2:#0062CC;
 --ok:#34C759;--bad:#FF3B30;--warn:#FF9500;
 --okbg:#E9F8EF;--badbg:#FDECEC;--warnbg:#FFF3E0;--bluebg:#EBF3FF;--greybg:#F2F2F7;
 --card-r:22px;--card-sh:0 2px 12px rgba(0,0,0,.04);--tabh:64px}
@media (prefers-color-scheme:never){:root{--bg:#F2F2F7}}
html,body{overflow-x:hidden;max-width:100%}
body{background:var(--bg)!important;color:var(--txt);-webkit-font-smoothing:antialiased;
 font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","SF Pro Text","PingFang TC",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:760px;margin:0 auto;padding:calc(10px + env(safe-area-inset-top)) 16px calc(110px + env(safe-area-inset-bottom))!important}
a{color:var(--accent)}
header.top.appbar{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin:8px 2px 16px;min-height:48px}
header.top.appbar h1{font-size:34px;line-height:1.1;font-weight:700;letter-spacing:-.6px;margin:0;color:var(--txt)}
header.top.appbar .sub{color:var(--mut);font-size:12px;margin-top:4px;display:flex;align-items:center;gap:5px}
header.top.appbar .acts{display:flex;align-items:center;gap:10px;padding-bottom:2px}
.tabs-top{display:none!important}
.helpbtn{width:36px;height:36px;border-radius:50%;border:1px solid rgba(255,255,255,.7);background:rgba(255,255,255,.82);
 -webkit-backdrop-filter:blur(20px) saturate(180%);backdrop-filter:blur(20px) saturate(180%);
 color:#3C3C43;font-size:16px;font-weight:600;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;padding:0;
 box-shadow:0 2px 10px rgba(0,0,0,.08);touch-action:manipulation}
h2,.sect h2{font-size:20px;font-weight:700;color:var(--txt);letter-spacing:-.2px;margin:24px 4px 10px;text-transform:none}
.sect{display:flex;align-items:baseline;justify-content:space-between;gap:8px}
.sect a{font-size:14px;text-decoration:none}
.panel{background:var(--panel);border:0!important;border-radius:var(--card-r);box-shadow:var(--card-sh)}
.muted{color:var(--mut)!important}
.fold>summary{background:var(--panel);border:0;border-radius:18px;font-size:15px;box-shadow:var(--card-sh);color:var(--txt)}
.fold>summary .fold-state{display:none!important}
footer{display:none}
code{color:var(--txt)}
table th{color:var(--mut)!important;border-color:var(--line)!important}
table td{border-color:var(--line)!important;color:var(--txt)}
input,select,textarea{color:var(--txt);background:var(--panel2)}
.btn,.abtn,.cbtn{border-radius:999px!important;border:0!important;background:var(--greybg)!important;color:var(--accent)!important;font-weight:600}
.btn.primary,.abtn.primary{background:var(--accent)!important;color:#fff!important}
.btn.danger{background:var(--badbg)!important;color:var(--bad)!important}
.pill{background:var(--greybg);color:var(--mut);border-radius:999px}
.pill.ok{color:#248A3D;background:var(--okbg)}.pill.warn{color:#C93400;background:var(--warnbg)}.pill.bad{color:#D70015;background:var(--badbg)}
.err{background:var(--badbg);color:#D70015;border-color:transparent}

/* ---- floating frosted tab bar ---- */
.tabbar{position:fixed;left:50%;bottom:calc(16px + env(safe-area-inset-bottom));transform:translateX(-50%);
 width:min(420px,calc(100% - 32px));height:64px;z-index:40;display:block;border-radius:999px;
 background:rgba(255,255,255,.82);-webkit-backdrop-filter:blur(20px) saturate(180%);backdrop-filter:blur(20px) saturate(180%);
 border:1px solid rgba(255,255,255,.7);box-shadow:0 8px 28px rgba(0,0,0,.12);
 transition:width .32s cubic-bezier(.2,.8,.2,1),left .32s cubic-bezier(.2,.8,.2,1),transform .32s cubic-bezier(.2,.8,.2,1),border-radius .32s}
.tabbar .tabs{display:grid;grid-template-columns:repeat(4,1fr);height:100%;padding:5px;gap:2px;transition:opacity .18s}
.tabbar a{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;color:#3C3C43;text-decoration:none;font-size:10.5px;font-weight:600;border-radius:999px;touch-action:manipulation;-webkit-tap-highlight-color:transparent}
.tabbar a .ti{width:24px;height:24px;stroke-width:1.9}
.tabbar a.on{color:var(--accent);background:rgba(0,0,0,.06)}
.tabbar .tabmini{display:none;position:absolute;inset:0;border:0;background:transparent;color:var(--accent);align-items:center;justify-content:center;padding:0;cursor:pointer;border-radius:50%;-webkit-tap-highlight-color:transparent}
.tabbar .tabmini .ti{width:26px;height:26px;stroke-width:2}
.tabbar.mini{left:16px;transform:none;width:52px;height:52px;border-radius:50%}
.tabbar.mini .tabs{opacity:0;pointer-events:none}
.tabbar.mini .tabmini{display:flex}
.mbar{bottom:calc(96px + env(safe-area-inset-bottom))!important}

/* ---- help sheet ---- */
.helpback{position:fixed;inset:0;background:rgba(0,0,0,.28);z-index:60;-webkit-backdrop-filter:blur(2px);backdrop-filter:blur(2px)}
.helpsheet{position:fixed;left:50%;bottom:0;transform:translateX(-50%);width:min(640px,100%);max-height:82vh;overflow:auto;background:var(--bg);border:0;border-radius:22px 22px 0 0;z-index:61;padding:8px 16px calc(24px + env(safe-area-inset-bottom));animation:slideup .22s ease}
@keyframes slideup{from{transform:translate(-50%,30px);opacity:.4}to{transform:translate(-50%,0);opacity:1}}
.help-grip{width:38px;height:5px;border-radius:3px;background:rgba(60,60,67,.25);margin:4px auto 10px}
.help-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;padding:0 4px}
.help-head h2{margin:0;font-size:20px;color:var(--txt)}
.help-close{width:32px;height:32px;border-radius:50%;border:0;background:rgba(118,118,128,.12);color:#3C3C43;font-size:14px;cursor:pointer}
.help-body{color:#3C3C43;font-size:14px;line-height:1.7;background:var(--panel);border-radius:18px;padding:6px 16px;box-shadow:var(--card-sh)}
.help-body p{margin:8px 0}.help-body b{color:var(--txt)}
.help-body h3{font-size:15px;color:var(--txt);margin:14px 0 4px}
.help-body ul,.help-body ol{padding-left:20px;margin:6px 0}
body.help-open,body.dv-open{overflow:hidden}

/* ---- shared iOS pieces ---- */
.ib{width:36px;height:36px;border-radius:10px;display:inline-flex;align-items:center;justify-content:center;flex:none}
.ib svg{width:20px;height:20px}
.ib.blue{background:var(--bluebg);color:var(--accent)}.ib.green{background:var(--okbg);color:#248A3D}
.ib.orange{background:var(--warnbg);color:#C93400}.ib.red{background:var(--badbg);color:#D70015}.ib.grey{background:var(--greybg);color:var(--mut)}
.ib.sm{width:28px;height:28px;border-radius:8px}.ib.sm svg{width:16px;height:16px}

/* ---- overview ---- */
.hero{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:16px 16px 6px;margin-bottom:12px}
.hero-top{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
.hero-name{font-size:20px;font-weight:700;letter-spacing:-.3px}
.hero-sub{font-size:13px;color:var(--mut);margin-top:2px}
.chips{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}
.chip2{background:var(--greybg);color:#3C3C43;font-size:12px;font-weight:600;border-radius:999px;padding:5px 10px;white-space:nowrap}
.hero-mid{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:14px}
.hero-state{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}
.opill{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600;border-radius:999px;padding:5px 11px;background:var(--okbg);color:#248A3D}
.opill i{width:8px;height:8px;border-radius:50%;background:var(--ok)}
.opill.off{background:var(--greybg);color:var(--mut)}.opill.off i{background:#C7C7CC}
.hero-dur{font-size:12.5px;color:var(--mut);white-space:nowrap}
.hero-acts{display:flex;align-items:center;gap:8px}
.pbtn2{display:inline-flex;align-items:center;gap:5px;min-height:32px;padding:5px 12px;border-radius:999px;border:0;background:var(--bluebg);color:var(--accent);font-size:13px;font-weight:600;cursor:pointer}
.pbtn2.paused{background:var(--warnbg);color:#C93400}
.links3{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:14px}
.lk{display:flex;align-items:center;gap:7px;background:var(--panel2);border-radius:12px;padding:8px 10px;text-decoration:none;color:var(--txt);min-width:0}
.lk i{width:8px;height:8px;border-radius:50%;background:#C7C7CC;flex:none}
.lk.on i{background:var(--ok)}.lk.off i{background:var(--bad)}
.lk .lk-t{font-size:12.5px;font-weight:600;white-space:nowrap}
.lk .lk-s{font-size:11px;color:var(--mut);margin-left:auto;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.hero hr{border:0;border-top:1px solid var(--line);margin:14px 0 0}
.kpi3{display:grid;grid-template-columns:repeat(3,1fr)}
.kpi3>div{padding:14px 4px 14px;text-align:center;min-width:0;position:relative}
.kpi3>div+div:before{content:'';position:absolute;left:0;top:22%;bottom:22%;width:1px;background:var(--line)}
.kpi3 .ki{width:30px;height:30px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center}
.kpi3 .ki svg{width:17px;height:17px}
.kpi3 .kv{font-size:22px;font-weight:700;letter-spacing:-.4px;margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi3 .kv small{font-size:13px;font-weight:600;color:var(--mut);margin-left:1px}
.kpi3 .kl{font-size:12px;color:var(--mut);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.live{background:var(--panel)!important;border:0!important;border-radius:var(--card-r)!important;box-shadow:var(--card-sh);color:var(--txt);margin-bottom:12px}
.live .big{color:var(--txt)}
.tiles>div{background:var(--panel2)!important;border-radius:14px}
.pbar{background:var(--greybg)!important}
.strip{display:none}
.recent{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:14px 0 14px 16px;margin-bottom:12px}
.recent .rh{display:flex;justify-content:space-between;align-items:center;padding-right:16px;margin-bottom:10px}
.recent .rh b{font-size:17px;font-weight:700}
.recent .rh a{font-size:14px;text-decoration:none}
.mini-row{display:flex;gap:10px;overflow-x:auto;padding:2px 16px 4px 0;scroll-snap-type:x proximity;-webkit-overflow-scrolling:touch;scrollbar-width:none}
.mini-row::-webkit-scrollbar{display:none}
.mini{flex:0 0 150px;scroll-snap-align:start;background:var(--panel2);border-radius:16px;padding:12px;text-decoration:none;color:var(--txt);display:block;cursor:pointer;border:0;text-align:left;font:inherit}
.mini .mt{font-size:12px;color:var(--mut)}
.mini .mv{font-size:17px;font-weight:700;margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mini .ms{font-size:12px;margin-top:4px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mini .ms.ok{color:#248A3D}.mini .ms.bad{color:#D70015}.mini .ms.warn{color:#C93400}.mini .ms.off{color:var(--mut)}
.spark-card{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:14px 16px;margin-bottom:12px}
.spark-card .k{font-size:13px;color:var(--mut);font-weight:600}
.spark i{background:var(--accent)!important;opacity:.85}
.spark small{color:var(--mut)!important}
.short4{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:12px 0}
.short{background:var(--panel);border-radius:20px;box-shadow:var(--card-sh);padding:14px;text-decoration:none;color:var(--txt);display:block;min-width:0;position:relative;min-height:118px;border:0;text-align:left;font:inherit;cursor:pointer;width:100%}
.short .sh-top{display:flex;justify-content:space-between;align-items:flex-start}
.short .chev{color:#C7C7CC;font-size:20px;line-height:1;font-weight:500}
.short b{display:block;font-size:16px;font-weight:700;margin-top:14px}
.short .ss{display:block;font-size:12.5px;color:var(--mut);margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpis,.jump{display:none}

/* ---- diagnostics: summary + record cards ---- */
.sumcard{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:12px 16px 4px;margin-bottom:14px}
.segp{display:grid;grid-template-columns:repeat(3,1fr);background:rgba(118,118,128,.12);border-radius:999px;padding:3px;gap:2px}
.segp button{border:0;background:transparent;border-radius:999px;min-height:32px;font:inherit;font-size:13.5px;font-weight:600;color:var(--txt);cursor:pointer}
.segp button.on{background:#fff;box-shadow:0 2px 6px rgba(0,0,0,.1)}
.mgrid{display:grid;grid-template-columns:repeat(3,1fr);margin-top:6px}
.mgrid>div{padding:12px 4px;text-align:center;min-width:0}
.mgrid .mv{font-size:22px;font-weight:700;letter-spacing:-.4px}
.mgrid .ml{font-size:12px;color:var(--mut);margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.summore{border-top:1px solid var(--line);margin:4px -16px 0;padding:12px 16px;display:flex;justify-content:space-between;font-size:14px;color:var(--accent);text-decoration:none}
.summore span:last-child{color:#C7C7CC}
.steps{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:12px 8px;gap:4px!important}
.step{background:transparent!important;border:0!important;color:var(--txt)}
.step .n{background:var(--greybg)!important;color:var(--mut)}
.step.ok .n{background:var(--okbg)!important;color:#248A3D}
.step.bad .n{background:var(--badbg)!important;color:#D70015}
.kv .panel{box-shadow:var(--card-sh)}
.kv .v{color:var(--txt)}
.banner-bad{background:var(--badbg)!important;color:#D70015!important;border:0!important;border-radius:16px!important}
.seg{background:rgba(118,118,128,.12)!important;border-radius:999px!important;border:0!important}
.seg a{color:var(--txt)!important;border-radius:999px!important}
.seg a.on{background:#fff!important;color:var(--txt)!important;box-shadow:0 2px 6px rgba(0,0,0,.1)}
.scards,.wlist{display:flex;flex-direction:column;gap:12px;background:transparent!important;border:0!important;border-radius:0!important;overflow:visible!important}
.scard,.wcard{display:block;width:100%;background:var(--panel);border:0;border-radius:20px;box-shadow:var(--card-sh);padding:14px 16px 12px;text-align:left;font:inherit;color:var(--txt);cursor:pointer;touch-action:manipulation;-webkit-tap-highlight-color:transparent;transition:transform .12s}
.scard:active,.wcard:active,.short:active,.mini:active{transform:scale(.985)}
.scard.live{box-shadow:var(--card-sh),inset 0 0 0 1.5px rgba(52,199,89,.45)}
.rc-top{display:flex;align-items:center;gap:10px}
.rc-top .rc-h{flex:1;min-width:0}
.rc-title{font-size:16.5px;font-weight:700;letter-spacing:-.2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rc-sub{font-size:12.5px;color:var(--mut);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.rc-time{font-size:12.5px;color:var(--mut);white-space:nowrap;align-self:flex-start;margin-top:3px}
.pipe4{display:flex;gap:4px;margin-top:12px}
.pipe4 .sg{flex:1;min-width:0}
.pipe4 .sg i{display:block;height:6px;border-radius:3px;background:#E5E5EA}
.pipe4 .sg.ok i{background:linear-gradient(90deg,#34C759,#30D158)}
.pipe4 .sg.fail i{background:linear-gradient(90deg,#FF3B30,#FF6961)}
.pipe4 .sg.warn i{background:linear-gradient(90deg,#FF9500,#FFB340)}
.pipe4 .sg span{display:block;font-size:11px;color:var(--mut);margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;text-align:center}
.pipe4 .sg.ok span{color:#3C3C43}.pipe4 .sg.fail span{color:#D70015}
.sigbar{margin-top:12px;height:6px;border-radius:3px;background:#E5E5EA;overflow:hidden}
.sigbar i{display:block;height:100%;border-radius:3px;background:linear-gradient(90deg,#5AC8FA,#007AFF)}
.sigbar.bad i{background:linear-gradient(90deg,#FF9500,#FF3B30)}
.sigbar.seen i{background:linear-gradient(90deg,#C7C7CC,#8E8E93)}
.rc-line{display:flex;justify-content:space-between;gap:8px;font-size:13px;color:#3C3C43;margin-top:8px}
.rc-line .muted{font-size:12.5px}
.tlbar{display:flex;align-items:center;gap:8px;margin-top:10px}.tlbar .tl-track{flex:1;height:8px;border-radius:999px;background:#EDEDF2;overflow:hidden;min-width:0}.tlbar .tl-track i{display:block;height:100%;border-radius:999px}.tlbar .tl-l,.tlbar .tl-r{font-size:12px;color:var(--mut);white-space:nowrap;flex:none;font-variant-numeric:tabular-nums}
.rc-fail{font-size:13px;margin-top:8px}.rc-fail.bad{color:#D70015}.rc-fail.warn{color:#C93400}
.rc-stats{display:flex;justify-content:space-between;gap:8px;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)}
.rc-stats span{display:inline-flex;align-items:center;gap:5px;font-size:12.5px;color:#3C3C43;white-space:nowrap;min-width:0;overflow:hidden;text-overflow:ellipsis}
.rc-stats svg{width:15px;height:15px;color:var(--mut);flex:none}
.rc-stats .ok{color:#248A3D}.rc-stats .bad{color:#D70015}.rc-stats .warn{color:#C93400}
.dtpl{display:none}
.more-fold{margin-top:12px}
.more-fold>summary{list-style:none;cursor:pointer;text-align:center;font-size:14px;font-weight:600;color:var(--accent);padding:12px;border:0;border-radius:16px;background:var(--panel);box-shadow:var(--card-sh);min-height:44px;display:flex;align-items:center;justify-content:center;gap:6px}
.more-fold>summary::-webkit-details-marker{display:none}
.more-fold>summary:after{content:'\2304'}
.more-fold[open]>summary:after{transform:rotate(180deg)}
.more-fold>.scards,.more-fold>.wlist{margin-top:12px}
.adv-disc{margin-top:22px}
.adv-disc>summary{list-style:none;cursor:pointer;font-size:14px;color:var(--mut);text-align:center;padding:10px}
.adv-disc>summary::-webkit-details-marker{display:none}
.loglist{background:var(--panel)!important;border:0!important;border-radius:18px!important;box-shadow:var(--card-sh)}
.lrow{border-color:var(--line)!important}
.hidden-f{display:none!important}

/* ---- iOS detail view (full-screen slide-over) ---- */
.dv{position:fixed;inset:0;z-index:55;background:var(--bg);overflow-y:auto;-webkit-overflow-scrolling:touch;transform:translateX(100%);transition:transform .3s cubic-bezier(.2,.8,.2,1);visibility:hidden}
.dv.open{transform:none;visibility:visible}
.dv-bar{position:sticky;top:0;z-index:2;display:grid;grid-template-columns:44px 1fr 44px;align-items:center;padding:calc(8px + env(safe-area-inset-top)) 16px 8px;background:rgba(242,242,247,.78);-webkit-backdrop-filter:blur(20px) saturate(180%);backdrop-filter:blur(20px) saturate(180%)}
.dv-back{width:40px;height:40px;border-radius:50%;border:1px solid rgba(255,255,255,.7);background:rgba(255,255,255,.82);-webkit-backdrop-filter:blur(20px) saturate(180%);backdrop-filter:blur(20px) saturate(180%);box-shadow:0 2px 10px rgba(0,0,0,.08);color:var(--txt);display:inline-flex;align-items:center;justify-content:center;cursor:pointer;padding:0}
.dv-back svg{width:20px;height:20px}
.dv-title{text-align:center;font-size:17px;font-weight:700;margin:0}
.dv-body{max-width:760px;margin:0 auto;padding:8px 16px calc(40px + env(safe-area-inset-bottom))}
.dv-hero{display:flex;align-items:center;gap:12px;padding:6px 4px 14px}
.dv-hero .ib{width:48px;height:48px;border-radius:14px}.dv-hero .ib svg{width:26px;height:26px}
.dv-hero b{display:block;font-size:22px;font-weight:700;letter-spacing:-.3px}
.dv-hero span{font-size:13px;color:var(--mut)}
.dv-sec{font-size:13px;font-weight:600;color:var(--mut);margin:16px 4px 8px;text-transform:uppercase;letter-spacing:.3px}
.dv-card{background:var(--panel);border-radius:20px;box-shadow:var(--card-sh);overflow:hidden}
.info-row{display:flex;align-items:center;gap:12px;padding:11px 14px;min-height:52px}
.info-row+.info-row{border-top:1px solid var(--line)}
.info-row .il{font-size:15px;color:var(--txt);flex:1;min-width:0}
.info-row .iv{font-size:15px;font-weight:600;text-align:right;max-width:60%;word-break:break-word}
/* disconnect reason: confirmed = upright primary text, estimated = italic muted */
.disc-ok{font-style:normal;font-weight:600;color:var(--txt)}
.disc-est{font-style:italic;font-weight:400;color:var(--mut)}
.info-row .iv .disc-ok,.info-row .iv .disc-est{white-space:nowrap}
.disc-legend{font-size:11px;color:var(--mut);padding:6px 14px 8px;border-top:1px solid var(--line)}
/* connection stage timeline in 連線詳情 */
.stg-card{background:var(--panel);border-radius:20px;box-shadow:var(--card-sh);padding:12px 14px 10px;overflow:hidden}
.stg-row{display:grid;grid-template-columns:64px minmax(0,1fr);column-gap:10px;row-gap:2px;align-items:center;padding:6px 0}
.stg-row+.stg-row{border-top:1px solid var(--line)}
.stg-name{font-size:13px;font-weight:600;color:var(--txt);white-space:nowrap}
.stg-track{position:relative;height:10px;border-radius:99px;background:rgba(120,120,128,.16);overflow:hidden}
.stg-track i{position:absolute;top:0;bottom:0;border-radius:99px;min-width:3px}
.stg-track i.st-wifi{background:#007AFF}
.stg-track i.st-tailscale{background:#5856D6}
.stg-track i.st-server{background:#30B0C7}
.stg-track i.st-rsync{background:#34C759}
.stg-track i.bad{background:#FF9500}
.stg-meta{grid-column:2;font-size:12px;color:var(--mut);font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stg-row.empty .stg-meta{font-style:italic}
.stg-axis{padding:0 0 4px;border-top:0!important}
.stg-ticks{display:flex;justify-content:space-between;font-size:11px;color:var(--mut);font-variant-numeric:tabular-nums}
.info-row .iv.ok{color:#248A3D}.info-row .iv.bad{color:#D70015}.info-row .iv.warn{color:#C93400}.info-row .iv.off{color:var(--mut)}
.stat-card{background:var(--panel);border-radius:20px;box-shadow:var(--card-sh);padding:12px}
.stat-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.stile{background:#F7F7FA;border-radius:14px;padding:10px;display:flex;align-items:center;gap:10px;min-width:0}
.stile .sv{font-size:16px;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stile .sl{font-size:12px;color:var(--mut);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stile>div{min-width:0}
.dv-raw{margin-top:8px}
.dv-raw>summary{list-style:none;cursor:pointer;font-size:14px;color:var(--accent);padding:12px 4px}
.dv-raw>summary::-webkit-details-marker{display:none}
.dv .sc-tl{background:var(--panel);border-radius:18px;box-shadow:var(--card-sh);padding:8px 14px;border:0}
.sc-ev{display:grid;grid-template-columns:62px minmax(0,1fr);gap:8px;font-size:12.5px;padding:5px 0;color:var(--txt)}
.sc-ev .t{color:var(--mut);font-variant-numeric:tabular-nums}
.sc-ev.bad .l{color:#D70015}.sc-ev.warn .l{color:#C93400}
.sc-ev .d{color:var(--mut);font-size:12px;word-break:break-word;margin-top:1px}

/* ---- clips ---- */
.cambar{background:var(--panel)!important;border:0!important;border-radius:20px!important;box-shadow:var(--card-sh);padding:12px 16px!important}
.cambar .sb .row{color:var(--txt)}
.cambar .sbar{background:var(--greybg)!important}
#tabs.tabs,#camapp .tabs{display:flex;gap:2px;background:rgba(118,118,128,.12);border-radius:999px;padding:3px;overflow-x:auto}
#camapp .tabs button{border:0!important;background:transparent!important;color:var(--txt)!important;border-radius:999px!important;font-weight:600;min-height:32px}
#camapp .tabs button.on{background:#fff!important;box-shadow:0 2px 6px rgba(0,0,0,.1)}
#camapp .ev{background:var(--panel)!important;border:0!important;border-radius:20px!important;box-shadow:var(--card-sh);overflow:hidden;color:var(--txt)}
#camapp .ev .t1{color:var(--txt)!important;font-weight:700}
#camapp .ev .t2{color:var(--mut)!important}
#camapp h2 small{color:var(--mut)}
#camapp .empty{background:var(--panel);border-radius:20px;box-shadow:var(--card-sh);color:var(--mut)}
#camapp .plhead .abtn[href='#']{width:40px;height:40px;border-radius:50%!important;padding:0!important;display:inline-flex;align-items:center;justify-content:center;background:rgba(255,255,255,.82)!important;box-shadow:0 2px 10px rgba(0,0,0,.08);overflow:hidden;white-space:nowrap;color:var(--txt)!important;font-size:0}
#camapp .plhead .abtn[href='#']:before{content:'\2039';font-size:26px;line-height:1;margin-top:-2px}
#camapp .plhead .ttl{color:var(--txt);font-weight:700}
#camapp .ctl button,#camapp .ctl select{background:var(--panel)!important;color:var(--accent)!important;border:0!important;border-radius:999px!important;box-shadow:var(--card-sh)}
#camapp .ctl button.pp{background:var(--accent)!important;color:#fff!important}
#camapp .dls a{background:var(--panel)!important;color:var(--accent)!important;border:0!important;border-radius:999px!important;box-shadow:var(--card-sh)}
#camapp #exp{background:var(--panel)!important}

/* ---- settings ---- */
.setlist{background:var(--panel)!important;border:0!important;border-radius:20px!important;box-shadow:var(--card-sh);overflow:hidden}
.setrow{border-color:var(--line)!important}
.setrow .lbl{color:var(--txt)}
.setrow .lbl small{color:var(--mut)!important}
.chime{background:var(--panel)!important;border:0!important;border-radius:18px!important;box-shadow:var(--card-sh);color:var(--txt)}
.chime.active{box-shadow:var(--card-sh),inset 0 0 0 2px var(--accent)!important}
.chime .title{color:var(--txt)!important}.chime .fn,.chime .desc,.chime .meta{color:var(--mut)!important}
.applied{background:var(--panel)!important;border:0!important;border-radius:20px!important;box-shadow:var(--card-sh)}
.toolbar input{background:var(--panel)!important;border:0!important;border-radius:12px!important;box-shadow:var(--card-sh)}
.pbtn{background:var(--bluebg)!important;color:var(--accent)!important;border:0!important}
.storage .panel,.storage{border-radius:20px}
@media (max-width:380px){.kpi3 .kv,.mgrid .mv{font-size:19px}.lk .lk-s{display:none}.rc-stats span{font-size:12px}}
/* ---- Liquid Glass skeleton & async error ---- */
@keyframes skpulse{0%,100%{opacity:.45}50%{opacity:.95}}
.sk-stack{display:flex;flex-direction:column;gap:12px}
.sk-card{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:16px}
.sk-row{display:flex;align-items:center;gap:12px}
.sk-ico{width:36px;height:36px;border-radius:11px;background:#E5E5EA;flex:none;animation:skpulse 1.3s ease-in-out infinite}
.sk-line{height:12px;border-radius:999px;background:#E5E5EA;animation:skpulse 1.3s ease-in-out infinite}
.sk-line.lg{height:22px}.sk-line.sm{height:10px}
.sk-line.w30{width:30%}.sk-line.w40{width:40%}.sk-line.w50{width:50%}.sk-line.w60{width:60%}.sk-line.w70{width:70%}.sk-line.w75{width:75%}.sk-line.w80{width:80%}.sk-line.w90{width:90%}
.sk-grid3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:14px}
.sk-grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.sk-box{height:58px;border-radius:14px;background:#EFEFF4;animation:skpulse 1.3s ease-in-out infinite}
.async-err{background:var(--panel);border-radius:var(--card-r);box-shadow:var(--card-sh);padding:24px 18px;text-align:center}
.async-err p{margin:0 0 14px;color:var(--mut);font-size:14px}
.async-err .btn{padding:10px 20px;font-size:14px;min-height:40px;cursor:pointer}
"""

_HEAD_RE = re.compile(r"</head>", re.I)
_HEADER_RE = re.compile(r"<header class='top'>.*?</header>", re.S)
_FOOTER_RE = re.compile(r"<footer>(.*?)</footer>", re.S)
_NAV_RE = re.compile(r"<nav class='nav'>.*?</nav>", re.S)
_VIEWPORT_RE = re.compile(r"<meta name='viewport'[^>]*>")
_THEME_RE = re.compile(r"<meta name='theme-color'[^>]*>")


def decorate(doc, active, title, help_html="", extra_css="", subtitle_html=""):
    """Wrap a full HTML document in the shared shell. help_html is appended to any footer text moved out of the page."""
    notes = []

    def _foot(m):
        t = m.group(1).strip()
        if t:
            notes.append("<p>%s</p>" % t)
        return ""
    doc = _FOOTER_RE.sub(_foot, doc)
    if _HEADER_RE.search(doc):
        doc = _HEADER_RE.sub(lambda m: header(title, active, subtitle_html), doc, count=1)
    else:
        doc = doc.replace("<main>", "<main>" + header(title, active, subtitle_html), 1)
    doc = _NAV_RE.sub("", doc)
    doc = _VIEWPORT_RE.sub("<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'>", doc, count=1)
    doc = _THEME_RE.sub("", doc)
    doc = _HEAD_RE.sub(lambda m: PWA_HEAD + "<style>" + SHELL_CSS + extra_css + "</style></head>", doc, count=1)
    tail = bottom_nav(active) + DETAIL_VIEW + SHELL_JS + help_sheet("說明", "".join(notes) + (help_html or "")) + HELP_JS + SW_REGISTER_JS
    if "</body>" in doc:
        doc = doc.replace("</body>", tail + "</body>", 1)
    else:
        doc += tail
    return doc


def skeleton_overview():
    return (
        "<div class='sk-stack' aria-busy='true' aria-label='載入總覽資料中'>"
        "<div class='sk-card'><div class='sk-line lg w40'></div><div class='sk-line w60' style='margin-top:10px'></div>"
        "<div class='sk-grid3'><div class='sk-box'></div><div class='sk-box'></div><div class='sk-box'></div></div></div>"
        "<div class='sk-card'><div class='sk-line w40'></div><div class='sk-grid2' style='margin-top:12px'><div class='sk-box'></div><div class='sk-box'></div></div></div>"
        "<div class='sk-grid2'><div class='sk-card'><div class='sk-line w60'></div><div class='sk-line sm w40' style='margin-top:10px'></div></div>"
        "<div class='sk-card'><div class='sk-line w60'></div><div class='sk-line sm w40' style='margin-top:10px'></div></div></div>"
        "</div>"
    )


def skeleton_diagnostics():
    return (
        "<div class='sk-stack' aria-busy='true' aria-label='載入診斷資料中'>"
        "<div class='sk-card'><div class='sk-line w50'></div><div class='sk-grid3'><div class='sk-box'></div><div class='sk-box'></div><div class='sk-box'></div></div></div>"
        "<div class='sk-card'><div class='sk-line w40'></div><div class='sk-line w80' style='margin-top:12px'></div><div class='sk-line w70' style='margin-top:10px'></div></div>"
        "<div class='sk-card'><div class='sk-row'><div class='sk-ico'></div><div style='flex:1'><div class='sk-line w60'></div><div class='sk-line sm w40' style='margin-top:8px'></div></div></div></div>"
        "<div class='sk-card'><div class='sk-row'><div class='sk-ico'></div><div style='flex:1'><div class='sk-line w50'></div><div class='sk-line sm w70' style='margin-top:8px'></div></div></div></div>"
        "</div>"
    )


def skeleton_settings():
    return (
        "<div class='sk-stack' aria-busy='true' aria-label='載入設定中'>"
        "<div class='sk-card'><div class='sk-line w40'></div><div class='sk-line w80' style='margin-top:12px'></div><div class='sk-line w60' style='margin-top:10px'></div></div>"
        "<div class='sk-card'><div class='sk-line w50'></div><div class='sk-line w75' style='margin-top:12px'></div><div class='sk-line w60' style='margin-top:10px'></div></div>"
        "<div class='sk-card'><div class='sk-line w40'></div><div class='sk-line w70' style='margin-top:12px'></div></div>"
        "</div>"
    )


def skeleton_cam_chrome():
    return (
        "<div class='sk-card' style='margin-bottom:12px;padding:12px 16px' aria-busy='true'>"
        "<div class='sk-line w60'></div><div class='sk-line sm w90' style='margin-top:8px'></div></div>"
    )
