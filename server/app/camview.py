"""Dashcam viewer page (/cam) for teslausb-monitor: event list + synchronized multi-camera player.
Inline CSS/JS only (no CDN). Data comes from /api/cam/events, /api/cam/event?id=, files from /cam/file?p=."""

CAM_CSS = """
.nav{display:flex;gap:8px;flex-wrap:wrap}
.nav a{color:var(--txt);text-decoration:none;padding:7px 14px;border-radius:999px;border:1px solid var(--line);background:var(--panel);font-size:14px}
.nav a.on{background:var(--accent2);border-color:var(--accent2);color:#fff}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 12px}
.tabs button{border:1px solid var(--line);background:var(--panel);color:var(--txt);border-radius:999px;padding:7px 14px;font-size:14px;cursor:pointer}
.tabs button.on{background:var(--accent2);border-color:var(--accent2);color:#fff}
.evgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
.ev{background:var(--panel);border:1px solid var(--line);border-radius:16px;overflow:hidden;cursor:pointer;display:flex;flex-direction:column;text-decoration:none;color:inherit}
.ev:active{transform:scale(.99)}
.ev .th{position:relative;aspect-ratio:16/9;background:#05080c;display:flex;align-items:center;justify-content:center;color:var(--mut);font-size:13px}
.ev .th img{width:100%;height:100%;object-fit:cover;display:block}
.ev .th .kind{position:absolute;left:8px;top:8px}
.ev .th .dur{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.7);color:#fff;font-size:12px;padding:2px 8px;border-radius:8px}
.ev .bd{padding:10px 12px 12px;display:flex;flex-direction:column;gap:6px}
.ev .t1{font-weight:600;font-size:16px}
.ev .t2{font-size:13px;color:var(--mut)}
.ev a.map{color:var(--accent);text-decoration:none}
.chip.sentry{color:#fff;background:#c0392b;border-color:#c0392b}.chip.saved{color:#fff;background:#2f6fe0;border-color:#2f6fe0}.chip.recent{color:#fff;background:#6b7280;border-color:#6b7280}
.plhead{display:flex;align-items:center;gap:10px;margin:4px 0 10px;flex-wrap:wrap}
.plhead .ttl{font-weight:600;font-size:17px}
.stage{position:relative;background:#000;border-radius:14px;overflow:hidden}
.cams{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:3px;background:#000}
@media (min-width:900px){.cams{grid-template-columns:repeat(3,minmax(0,1fr))}}
.cam{position:relative;aspect-ratio:4/3;background:#000;cursor:pointer;overflow:hidden}
.cam.big{grid-column:1/-1;order:-1;aspect-ratio:16/9}
.cam video{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#000}
.cam .cl{position:absolute;left:6px;top:6px;background:rgba(0,0,0,.6);color:#fff;font-size:12px;padding:2px 8px;border-radius:8px;pointer-events:none}
.cam .na{position:absolute;inset:0;display:none;align-items:center;justify-content:center;color:#889;font-size:13px}
.cam.missing .na{display:flex}.cam.missing video{display:none}
.cam .wait{position:absolute;right:6px;top:6px;width:14px;height:14px;border-radius:50%;border:2px solid rgba(255,255,255,.3);border-top-color:#fff;display:none;animation:spin .8s linear infinite}
.cam.buffering .wait{display:block}
@keyframes spin{to{transform:rotate(360deg)}}
.clock{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.65);color:#fff;font:600 13px ui-monospace,SFMono-Regular,Menlo,monospace;padding:4px 10px;border-radius:8px;pointer-events:none;z-index:2}
.ctl{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:6px 0 8px}
.ctl button,.ctl select{border:1px solid var(--line);background:var(--panel);color:var(--txt);border-radius:12px;min-height:44px;min-width:48px;padding:0 12px;font-size:16px;cursor:pointer;touch-action:manipulation}
.ctl button.pp{background:var(--accent2);border-color:var(--accent2);color:#fff;min-width:64px;font-size:20px}
.ctl .tm{font:13px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--mut);margin-left:auto}
.tl{position:relative;margin:2px 0 8px;padding:6px 0}
.tl input{width:100%;margin:0;accent-color:var(--accent);height:28px}
.tl .marks{position:absolute;left:0;right:0;top:0;height:100%;pointer-events:none}
.tl .seg{position:absolute;top:2px;width:2px;height:8px;background:var(--mut);opacity:.6}
.tl .trig{position:absolute;top:-4px;transform:translateX(-50%);font-size:12px;color:var(--bad)}
.tl .trig:after{content:"";position:absolute;left:50%;top:14px;width:2px;height:22px;background:var(--bad);transform:translateX(-50%)}
.dls{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.dls a{color:var(--accent);text-decoration:none;font-size:13px;border:1px solid var(--line);border-radius:999px;padding:4px 10px;background:var(--panel)}
.empty{padding:28px 18px;text-align:center;color:var(--mut)}
.hud{position:absolute;left:8px;bottom:8px;z-index:2;display:flex;align-items:flex-end;gap:10px;max-width:calc(100% - 16px);padding:6px 10px;border-radius:12px;background:rgba(8,12,18,.45);color:#fff;pointer-events:none;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang TC","Noto Sans TC",sans-serif;backdrop-filter:blur(3px)}
.hud[hidden]{display:none}
.hud .col{display:flex;flex-direction:column;gap:5px;min-width:0}
.hud .top{display:flex;align-items:center;gap:8px}
.hud .gear{font:700 18px/1 ui-monospace,Menlo,monospace;width:26px;height:26px;border-radius:7px;background:rgba(255,255,255,.16);display:flex;align-items:center;justify-content:center}
.hud .spd{display:flex;align-items:baseline;gap:4px}
.hud .spd b{font:700 30px/1 ui-monospace,SFMono-Regular,Menlo,monospace;min-width:56px;text-align:right}
.hud .spd small{font-size:12px;opacity:.75}
.hud .whl{display:flex;flex-direction:column;align-items:center;gap:1px;width:56px}
.hud .whl svg{width:34px;height:34px;transition:transform 60ms linear}
.hud .whl small{font-size:11px;opacity:.8;white-space:nowrap}
.hud .blk{display:flex;gap:6px;font-size:22px;line-height:1}
.hud .blk span{opacity:.18;transition:opacity .08s}.hud .blk span.on{opacity:1;color:#4cd964}
.hud .bars{display:grid;grid-template-columns:auto 1fr;align-items:center;gap:3px 6px;font-size:11px}
.hud .bar{height:7px;border-radius:4px;background:rgba(255,255,255,.18);overflow:hidden;min-width:90px}
.hud .bar i{display:block;height:100%;width:0;background:#4cd964}.hud .bar.br i{background:#ff453a}
.hud .ap{font-size:12px;padding:2px 8px;border-radius:999px;background:rgba(255,255,255,.16);align-self:flex-start;white-space:nowrap}
.hud .ap.on{background:#2f6fe0}
.hud canvas{width:84px;height:70px;border-radius:8px;background:rgba(255,255,255,.08);flex:none}
.hud.none{padding:6px 12px;font-size:13px}
/* narrow screens / phone landscape: the HUD is NOT drawn over the video. It becomes a compact strip directly below the big camera. */
@media (max-width:900px){.hud:not(.strip){padding:5px 8px;gap:8px}.hud:not(.strip) .spd b{font-size:26px;min-width:48px}.hud:not(.strip) .whl svg{width:30px;height:30px}.hud:not(.strip) canvas{width:72px;height:60px}}
.hud.strip{position:static;display:flex;flex-direction:row;align-items:center;gap:8px 12px;flex-wrap:wrap;grid-column:1/-1;width:100%;max-width:none;box-sizing:border-box;margin:0;padding:5px 10px;border-radius:0;background:#0d131b;pointer-events:auto;backdrop-filter:none}
.hud.strip .col{flex-direction:row;align-items:center;gap:8px 12px;flex-wrap:wrap;flex:1 1 auto}
.hud.strip .top{gap:8px}
.hud.strip .gear{font-size:16px;width:24px;height:24px}
.hud.strip .spd b{font-size:24px;min-width:40px}
.hud.strip .whl{flex-direction:row;gap:3px;width:auto}
.hud.strip .whl svg{width:26px;height:26px}
.hud.strip .blk{font-size:18px;gap:4px}
.hud.strip .bars{grid-template-columns:auto 1fr auto 1fr;gap:2px 5px;flex:1 1 150px;min-width:130px;max-width:280px}
.hud.strip .bar{height:6px;min-width:36px}
.hud.strip .ap{align-self:center;font-size:11px;padding:2px 7px}
.hud.strip canvas{display:none;width:120px;height:70px}
.hud.strip.mapon canvas{display:block}
.hud.strip .mapbtn{display:inline-flex;align-items:center;min-height:26px;padding:0 9px;border-radius:999px;border:1px solid rgba(255,255,255,.3);background:transparent;color:#fff;font-size:11px;cursor:pointer}
.hud:not(.strip) .mapbtn{display:none}
.hud.strip.none{padding:5px 10px;font-size:12px;justify-content:flex-start}
"""

CAM_JS = r"""
(function(){
var CAMS=['front','back','left_repeater','right_repeater','left_pillar','right_pillar'];
var CAMZH={front:'前',back:'後',left_repeater:'左側（後視鏡）',right_repeater:'右側（後視鏡）',left_pillar:'左 B 柱',right_pillar:'右 B 柱'};
var KINDZH={sentry:'哨兵模式',saved:'手動保存',recent:'最近片段'};
var REASON={
 'sentry_aware_object_detection':'哨兵：偵測到人或物體靠近','sentry_aware_accel':'哨兵：車身受到碰撞/震動','sentry_locked_handle_pulled':'哨兵：有人拉門把',
 'sentry_panic_alarm':'哨兵：警報響起','user_interaction_honk':'按喇叭保存','user_interaction_dashcam_icon_tapped':'點行車紀錄器圖示保存',
 'user_interaction_dashcam_panel_save':'從行車紀錄器面板保存','user_interaction_dashcam_launcher_action_tapped':'從應用程式選單保存',
 'user_interaction_dashcam_voice_command':'語音指令保存','vehicle_auto_emergency_braking':'自動緊急煞車','sentry_aware_glass_break':'哨兵：玻璃破裂'};
function reasonZh(r){ if(!r)return ''; if(REASON[r])return REASON[r]; for(var k in REASON){ if(r.indexOf(k)===0)return REASON[k]; } return r; }
function $(s,r){return (r||document).querySelector(s)}
function $$(s,r){return Array.prototype.slice.call((r||document).querySelectorAll(s))}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function furl(p,dl){return '/cam/file?p='+encodeURIComponent(p)+(dl?'&dl=1':'')}
function pad(n){return n<10?'0'+n:''+n}
function wall(ep){var d=new Date(ep*1000);try{var f=new Intl.DateTimeFormat('zh-TW',{timeZone:'Asia/Taipei',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).formatToParts(d);var o={};f.forEach(function(x){o[x.type]=x.value});return o.year+'-'+o.month+'-'+o.day+' '+(o.hour==='24'?'00':o.hour)+':'+o.minute+':'+o.second}catch(e){return d.toLocaleString()}}
function hms(s){s=Math.max(0,Math.floor(s));var h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+':'+pad(m):m)+':'+pad(x)}
function durZh(s){s=Math.round(s);var m=Math.floor(s/60),x=s%60;return m?(m+' 分 '+pad(x)+' 秒'):(x+' 秒')}
function mapUrl(e){return 'https://www.google.com/maps?q='+e.lat+','+e.lon}

var app=$('#camapp'), listCache=null, filter='all';
/* ------------------------------------------------ list */
var CAM_CACHE_KEY='tsusb_cam_v1';
function camSkeleton(){
  return '<div class="sk-grid2">'+
    '<div class="sk-card"><div class="sk-box" style="height:96px"></div><div class="sk-line w70" style="margin-top:10px"></div><div class="sk-line sm w50" style="margin-top:6px"></div></div>'+
    '<div class="sk-card"><div class="sk-box" style="height:96px"></div><div class="sk-line w60" style="margin-top:10px"></div><div class="sk-line sm w40" style="margin-top:6px"></div></div>'+
    '</div>';
}
function showList(){
  stopPlayer();
  app.innerHTML='<div class="tabs" id="tabs"></div><div id="evs">'+camSkeleton()+'</div>';
  var cached=listCache;
  if(!cached){ try{ var raw=sessionStorage.getItem(CAM_CACHE_KEY); if(raw) cached=JSON.parse(raw); }catch(e){} }
  if(cached){ listCache=cached; renderList(cached); }
  fetch('/api/cam/events',{cache:'no-store'}).then(function(r){if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}).then(function(j){
    var prev=null; try{ prev=sessionStorage.getItem(CAM_CACHE_KEY); }catch(e){}
    var next=JSON.stringify(j);
    listCache=j;
    try{ sessionStorage.setItem(CAM_CACHE_KEY, next); }catch(e){}
    if(!cached || prev!==next){ if(!/^#e=/.test(location.hash)) renderList(j); }
  }).catch(function(e){
    if(cached) return;
    $('#evs').innerHTML='<div class="async-err"><p>讀取事件失敗：'+esc(e)+'</p><button type="button" class="btn primary" id="cam-retry">重新載入</button></div>';
    var rb=$('#cam-retry'); if(rb) rb.onclick=showList;
  });
}
function renderList(j){
  var evs=j.events||[], cnt={all:evs.length,sentry:0,saved:0,recent:0};
  evs.forEach(function(e){cnt[e.kind]=(cnt[e.kind]||0)+1});
  var tabs=[['all','全部'],['sentry','哨兵模式'],['saved','手動保存'],['recent','最近片段']];
  $('#tabs').innerHTML=tabs.filter(function(t){return t[0]==='all'||cnt[t[0]]}).map(function(t){return '<button data-f="'+t[0]+'" class="'+(filter===t[0]?'on':'')+'">'+t[1]+' <span class="muted">'+cnt[t[0]]+'</span></button>'}).join('');
  $$('#tabs button').forEach(function(b){b.onclick=function(){filter=b.getAttribute('data-f');renderList(j)}});
  if(j.error){$('#evs').innerHTML='<div class="err">'+esc(j.error)+'</div>';return}
  if(!evs.length){$('#evs').innerHTML='<div class="panel empty">Server 上還沒有行車紀錄影片。<br>teslausb 上傳後，哨兵與保存的事件會出現在這裡。<div class="muted" style="margin-top:6px">資料夾：'+esc(j.root)+'</div></div>';return}
  var h='';
  function card(e){
    var k=e.kind, loc=(e.lat!=null&&e.lon!=null)?' · <a class="map" href="'+mapUrl(e)+'" target="_blank" rel="noopener" onclick="event.stopPropagation()">📍 '+esc(e.city||'地圖')+'</a>':(e.city?' · '+esc(e.city):'');
    return '<div class="ev" role="link" tabindex="0" data-id="'+esc(e.id)+'" data-kind="'+esc(k)+'"><div class="th">'+(e.thumb?'<img loading="lazy" alt="" src="'+furl(e.thumb)+'">':'無縮圖')+
       '<span class="chip kind '+esc(k)+'">'+esc(KINDZH[k]||k)+'</span><span class="dur">'+durZh(e.duration)+'</span></div>'+
       '<div class="bd"><div class="t1">'+esc(wall(e.start))+'</div>'+
       (e.reason?'<div class="t2">'+esc(reasonZh(e.reason))+'</div>':'')+
       '<div class="t2">'+e.segments+' 段 · '+e.cameras.length+' 個鏡頭'+loc+'</div></div></div>';
  }
  /* newest first by the event start epoch (clip file-name time); ties broken by id for a stable order */
  function byTime(a,b){ var d=(Number(b.start)||0)-(Number(a.start)||0); if(d)return d; var x=String(a.id||''),y=String(b.id||''); return x<y?-1:x>y?1:0; }
  if(filter==='all'){
    /* 「全部」: every type in ONE chronological grid, no per-category headings; the chip on each card shows its type */
    h='<div class="evgrid" data-view="all">'+evs.slice().sort(byTime).map(card).join('')+'</div>';
  } else {
    ['sentry','saved','recent'].forEach(function(k){
      if(filter!==k)return;
      var g=evs.filter(function(e){return e.kind===k}).sort(byTime); if(!g.length)return;
      h+='<h2>'+KINDZH[k]+' <small>'+g.length+' 個事件</small></h2><div class="evgrid" data-view="'+k+'">'+g.map(card).join('')+'</div>';
    });
  }
  $('#evs').innerHTML=h||'<div class="panel empty">這個分類沒有事件</div>';
  $$('#evs .ev').forEach(function(el){ var go=function(ev){ if(ev.target.closest&&ev.target.closest('a'))return; location.hash='#e='+encodeURIComponent(el.getAttribute('data-id')); };
    el.addEventListener('click',go); el.addEventListener('keydown',function(ev){ if(ev.key==='Enter')go(ev) }); });
}

/* ------------------------------------------------ player */
var S=null, timer=null;
function stopPlayer(){ if(timer){clearInterval(timer);timer=null} if(hudRaf){cancelAnimationFrame(hudRaf);hudRaf=0} if(S){S.vids&&Object.keys(S.vids).forEach(function(c){var v=S.vids[c];try{v.pause();v.removeAttribute('src');v.load()}catch(e){}})} S=null; document.onkeydown=null; }
function openEvent(id){
  stopPlayer();
  app.innerHTML='<div class="empty">載入中…</div>';
  fetch('/api/cam/event?id='+encodeURIComponent(id),{cache:'no-store'}).then(function(r){if(!r.ok)throw new Error('找不到這個事件');return r.json()}).then(buildPlayer)
  .catch(function(e){app.innerHTML='<div class="err">'+esc(e.message||e)+'</div><p><a href="#" class="abtn">← 返回列表</a></p>'});
}
function buildPlayer(ev){
  var segs=ev.segments_detail, total=ev.duration, cams=ev.cameras;
  var trig=ev.trigger!=null?ev.trigger-ev.start:null;
  var loc=(ev.lat!=null&&ev.lon!=null)?'<a class="abtn" href="'+mapUrl(ev)+'" target="_blank" rel="noopener">📍 '+esc(ev.city||'地圖')+'</a>':'';
  var h='<div class="plhead"><a class="abtn" href="#">← 列表</a><span class="chip '+ev.kind+'">'+KINDZH[ev.kind]+'</span><span class="ttl">'+esc(wall(ev.start))+'</span>'+loc+'</div>';
  if(ev.reason)h+='<div class="muted" style="margin:-4px 0 10px">'+esc(reasonZh(ev.reason))+(ev.street?' · '+esc(ev.street):'')+'</div>';
  h+='<div class="tl"><input type="range" id="tl" min="0" max="'+total+'" step="0.1" value="0" aria-label="時間軸"><div class="marks" id="marks"></div></div>';
  h+='<div class="ctl"><button class="pp" id="pp" aria-label="播放/暫停">▶</button><button id="bk">−10s</button><button id="fw">+10s</button>'+
     '<select id="rate" aria-label="播放速度"><option value="0.5">0.5×</option><option value="1" selected>1×</option><option value="2">2×</option><option value="4">4×</option></select>'+
     (trig!=null?'<button id="totrig" title="跳到觸發時間">⚑ 觸發點</button>':'')+'<button id="hudbtn" title="顯示／隱藏行車資料（車速、方向盤、油門、煞車…）">行車資料</button><span class="tm" id="tm">0:00 / '+hms(total)+'</span></div>';
  h+='<div class="stage"><div class="cams" id="cams">';
  cams.forEach(function(c){h+='<div class="cam'+(c==='front'?' big':'')+'" data-cam="'+c+'"><video muted playsinline webkit-playsinline preload="auto" disablepictureinpicture></video><span class="cl">'+CAMZH[c]+'</span><span class="na">此段沒有這個鏡頭</span><span class="wait"></span></div>'});
  h+='</div><div class="clock" id="clock">--</div><div class="hud" id="hud" hidden></div></div>';
  h+='<div class="muted" style="margin-top:10px">下載這一段：</div><div class="dls" id="dls"></div>';
  h+='<div id="exp" class="panel" style="margin-top:14px;display:none"></div>';
  app.innerHTML=h;
  expStatus(ev.id);
  var marks='';
  segs.forEach(function(s,i){ if(i>0)marks+='<span class="seg" style="left:'+(s.offset/total*100)+'%"></span>' });
  if(trig!=null&&trig>=0&&trig<=total)marks+='<span class="trig" style="left:'+(trig/total*100)+'%">⚑</span>';
  $('#marks').innerHTML=marks;
  S={ev:ev,segs:segs,total:total,seg:-1,t:0,playing:false,rate:1,vids:{},dragging:false,switching:false,hud:null,hudOn:hudPref(),mapOn:false};
  $$('.cam').forEach(function(el){
    var c=el.getAttribute('data-cam'), v=$('video',el); S.vids[c]=v;
    v.addEventListener('waiting',function(){el.classList.add('buffering')});
    v.addEventListener('playing',function(){el.classList.remove('buffering')});
    v.addEventListener('canplay',function(){el.classList.remove('buffering')});
    el.addEventListener('click',function(){
      var big=el.classList.contains('big');
      $$('.cam').forEach(function(x){x.classList.remove('big')});
      if(!big)el.classList.add('big');
      hudPlace();
    });
  });
  hudPlace();
  $('#pp').onclick=function(){S.playing?pause():play()};
  $('#bk').onclick=function(){seek(S.t-10)};
  $('#fw').onclick=function(){seek(S.t+10)};
  if($('#totrig'))$('#totrig').onclick=function(){seek(Math.max(0,trig-3))};
  $('#rate').onchange=function(){S.rate=parseFloat(this.value);eachV(function(v){v.playbackRate=S.rate})};
  var tl=$('#tl');
  tl.addEventListener('input',function(){S.dragging=true;showTime(parseFloat(tl.value))});
  tl.addEventListener('change',function(){S.dragging=false;seek(parseFloat(tl.value))});
  document.onkeydown=function(e){ if(e.target&&/INPUT|SELECT|TEXTAREA/.test(e.target.tagName))return;
    if(e.key===' '){e.preventDefault();S.playing?pause():play()} else if(e.key==='ArrowLeft')seek(S.t-5); else if(e.key==='ArrowRight')seek(S.t+5); };
  $('#hudbtn').onclick=function(){S.hudOn=!S.hudOn;try{localStorage.setItem('cam.hud',S.hudOn?'1':'0')}catch(e){} hudRender(true)};
  loadSeg(0,0,false);
  timer=setInterval(tick,250);
  hudLoop();
}
function eachV(f){Object.keys(S.vids).forEach(function(c){var v=S.vids[c]; if(v.getAttribute('src'))f(v,c)})}
function refCam(){var s=S.segs[S.seg]; if(!s)return null; if(s.files.front&&S.vids.front)return 'front'; for(var i=0;i<CAMS.length;i++){if(s.files[CAMS[i]]&&S.vids[CAMS[i]])return CAMS[i]} return null}
function loadSeg(i,local,autoplay){
  var s=S.segs[i]; S.seg=i; S.switching=true; S.t=s.offset+local;
  var pending=0;
  Object.keys(S.vids).forEach(function(c){
    var v=S.vids[c], el=v.parentNode, f=s.files[c];
    if(!f){ el.classList.add('missing'); try{v.pause()}catch(e){} v.removeAttribute('src'); v.load(); return; }
    el.classList.remove('missing'); pending++;
    var onmeta=function(){ v.removeEventListener('loadedmetadata',onmeta);
      try{v.currentTime=Math.min(local,Math.max(0,(v.duration||s.duration)-0.05))}catch(e){}
      v.playbackRate=S.rate;
      if(autoplay||S.playing){var p=v.play(); if(p&&p.catch)p.catch(function(){})}
      if(--pending<=0)S.switching=false; };
    v.addEventListener('loadedmetadata',onmeta);
    v.src=furl(f); v.load();
  });
  if(!pending)S.switching=false;
  var d='';
  CAMS.forEach(function(c){ if(s.files[c])d+='<a href="'+furl(s.files[c],1)+'" download>⬇ '+CAMZH[c]+'</a>' });
  if(S.ev.event_json)d+='<a href="'+furl(S.ev.event_json,1)+'" download>⬇ event.json</a>';
  $('#dls').innerHTML=d+'<span class="muted" style="align-self:center">第 '+(i+1)+' / '+S.segs.length+' 段 · '+esc(wall(s.start))+'</span>';
  showTime(S.t);
  hudLoad(i);
}
function play(){ if(!S)return; if(S.t>=S.total-0.1)seek(0); S.playing=true; $('#pp').textContent='❚❚';
  eachV(function(v){v.playbackRate=S.rate; var p=v.play(); if(p&&p.catch)p.catch(function(){})}); }
function pause(){ if(!S)return; S.playing=false; $('#pp').textContent='▶'; eachV(function(v){v.pause()}); }
function seek(t){
  if(!S)return; t=Math.max(0,Math.min(S.total-0.05,t));
  var idx=-1; for(var i=0;i<S.segs.length;i++){var s=S.segs[i]; if(t>=s.offset&&t<s.offset+s.duration){idx=i;break}}
  if(idx<0){ for(i=0;i<S.segs.length;i++){ if(S.segs[i].offset>t){idx=i;t=S.segs[i].offset;break} } }
  if(idx<0)idx=S.segs.length-1;
  var local=t-S.segs[idx].offset;
  if(idx!==S.seg)loadSeg(idx,local,S.playing);
  else { S.t=t; eachV(function(v){ try{v.currentTime=local}catch(e){} }); showTime(t); }
}
function showTime(t){
  $('#clock').textContent=wall(S.ev.start+t);
  $('#tm').textContent=hms(t)+' / '+hms(S.total);
  if(!S.dragging)$('#tl').value=t.toFixed(1);
}
function tick(){
  if(!S||S.switching)return;
  var s=S.segs[S.seg], rc=refCam(); if(!s||!rc)return;
  var ref=S.vids[rc];
  if(ref.readyState>=1) S.t=s.offset+ref.currentTime;
  var target=ref.currentTime, tol=0.12+0.08*S.rate;
  eachV(function(v,c){
    if(c===rc)return;
    if(v.readyState>=1){
      var d=v.currentTime-target;
      if(Math.abs(d)>tol&&target<(v.duration||1e9)-0.05){ try{v.currentTime=target}catch(e){} }
      if(v.playbackRate!==S.rate)v.playbackRate=S.rate;
      if(S.playing&&v.paused&&!v.ended&&target<(v.duration||1e9)-0.05){var p=v.play(); if(p&&p.catch)p.catch(function(){})}
      if(!S.playing&&!v.paused)v.pause();
    }
  });
  if(S.playing&&(ref.ended||ref.currentTime>=s.duration-0.06||(ref.duration&&ref.currentTime>=ref.duration-0.06))){
    if(S.seg+1<S.segs.length){ loadSeg(S.seg+1,0,true); return; }
    pause(); S.t=S.total;
  }
  if(S.playing&&ref.paused&&!ref.ended&&ref.readyState>=2){var p=ref.play(); if(p&&p.catch)p.catch(function(){})}
  showTime(S.t);
}

/* ------------------------------------------------ driving data (HUD): per-frame SEI telemetry, extracted on the NAS */
var GEAR=['P','D','R','N'], APZH=['手動駕駛','完全自動駕駛','自動輔助轉向','跟車巡航'], hudRaf=0;
var HUDSTRIP=window.matchMedia('(max-width:700px), (max-height:500px) and (orientation:landscape)');
function hudPlace(){
  var h=$('#hud'), big=$('.cam.big'), cams=$('#cams'); if(!h||!cams)return;
  if(HUDSTRIP.matches){                       /* strip: directly after the big camera, as a grid row of its own */
    h.classList.add('strip');
    if(big){ if(h.parentNode!==cams||h.previousElementSibling!==big) big.insertAdjacentElement('afterend',h); }
    else if(h.parentNode!==cams) cams.appendChild(h);
  } else {                                    /* desktop: overlay on the big camera */
    h.classList.remove('strip');
    if(big&&h.parentNode!==big) big.appendChild(h);
  }
  if(S)h.classList.toggle('mapon',!!S.mapOn);
}
if(HUDSTRIP.addEventListener)HUDSTRIP.addEventListener('change',function(){hudPlace()}); else if(HUDSTRIP.addListener)HUDSTRIP.addListener(function(){hudPlace()});
function hudPref(){ try{return localStorage.getItem('cam.hud')!=='0'}catch(e){return true} }
function hudLoad(i){
  var s=S.segs[i], f=s.files.front||s.files[CAMS.filter(function(c){return s.files[c]})[0]];
  S.hud={i:i,d:null,state:'loading',idx:-1,pts:null};
  hudRender(true);
  if(!f){ S.hud.state='none'; hudRender(true); return; }
  fetch('/api/cam/telemetry?p='+encodeURIComponent(f),{cache:'default'}).then(function(r){ if(!r.ok)throw 0; return r.json() }).then(function(d){
    if(!S||!S.hud||S.hud.i!==i)return;
    if(!d||!d.n){ S.hud.state='none'; } else { S.hud.d=d; S.hud.state='ok'; hudPts(S.hud); }
    hudRender(true);
  }).catch(function(){ if(S&&S.hud&&S.hud.i===i){S.hud.state='none'; hudRender(true)} });
}
function hudPts(h){
  var d=h.d; h.pts=null; if(!d.lat||!d.lat.length)return;
  var lat0=0,n=d.lat.length; for(var k=0;k<n;k++)lat0+=d.lat[k]; lat0/=n; var cs=Math.cos(lat0*Math.PI/180);
  var xs=[],ys=[],x0=1e9,x1=-1e9,y0=1e9,y1=-1e9;
  for(k=0;k<n;k++){ var x=d.lon[k]*cs, y=d.lat[k]; xs.push(x); ys.push(y); if(x<x0)x0=x; if(x>x1)x1=x; if(y<y0)y0=y; if(y>y1)y1=y; }
  h.map={xs:xs,ys:ys,x0:x0,x1:x1,y0:y0,y1:y1};
}
function hudRender(full){
  var el=$('#hud'); if(!el||!S)return; var h=S.hud;
  var b=$('#hudbtn'); if(b)b.style.opacity=S.hudOn?'1':'.55';
  if(!S.hudOn||!h){ el.hidden=true; return }
  el.hidden=false;
  if(h.state!=='ok'){ el.className='hud none'; el.innerHTML=h.state==='loading'?'行車資料載入中…':'此影片沒有行車資料'; h.built=false; hudPlace(); return }
  if(!h.built||full){
    el.className='hud'; h.built=true;
    el.innerHTML='<div class="col"><div class="top"><div class="gear" id="hg">D</div><div class="spd"><b id="hs">0</b><small>km/h</small></div>'+
      '<div class="whl"><svg id="hw" viewBox="0 0 40 40" aria-label="方向盤"><circle cx="20" cy="20" r="16" fill="none" stroke="#fff" stroke-width="4"/><path d="M4.5 21h12.5l3 6 3-6h12.5" fill="none" stroke="#fff" stroke-width="3.2" stroke-linejoin="round"/><rect x="18.2" y="2.5" width="3.6" height="7" rx="1.5" fill="#ff453a"/></svg><small id="hwt">0°</small></div>'+
      '<div class="blk"><span id="hbl">◀</span><span id="hbr">▶</span></div></div>'+
      '<div class="bars"><span>油門</span><div class="bar"><i id="ha"></i></div><span>煞車</span><div class="bar br"><i id="hb"></i></div></div>'+
      '<div class="ap" id="hap">手動駕駛</div>'+(h.map?'<button type="button" class="mapbtn" id="hmapbtn">軌跡</button>':'')+'</div>'+(h.map?'<canvas id="hmap" width="192" height="160" aria-label="行車軌跡"></canvas>':'');
    h.idx=-1;
    var mb=$('#hmapbtn'); if(mb)mb.onclick=function(){ S.mapOn=!S.mapOn; var e=$('#hud'); if(e)e.classList.toggle('mapon',S.mapOn); if(S.mapOn&&h.map)hudMap(h,Math.max(0,h.idx)); };
  }
  hudPlace();
}
function hudFind(t,ms){ var lo=0,hi=t.length-1; while(lo<hi){ var m=(lo+hi+1)>>1; if(t[m]<=ms)lo=m; else hi=m-1 } return lo; }
function hudFrame(){
  hudRaf=requestAnimationFrame(hudFrame);
  if(!S||!S.hud||S.hud.state!=='ok'||!S.hudOn)return;
  var h=S.hud, d=h.d, rc=refCam(); if(!rc)return;
  var v=S.vids[rc]; if(!v||v.readyState<1)return;
  var i=hudFind(d.t,v.currentTime*1000);
  if(i===h.idx)return; h.idx=i;
  var sp=d.sp[i]*3.6, st=d.st[i];
  $('#hg').textContent=GEAR[d.gr[i]]||'?';
  $('#hs').textContent=Math.max(0,Math.round(sp));
  $('#hw').style.transform='rotate('+st+'deg)';
  $('#hwt').textContent=Math.abs(st)<0.5?'0°':((st>0?'右 ':'左 ')+Math.abs(st).toFixed(0)+'°');
  $('#hbl').className=(d.bl[i]&1)?'on':''; $('#hbr').className=(d.bl[i]&2)?'on':'';
  $('#ha').style.width=Math.max(0,Math.min(100,d.ac[i]))+'%';
  $('#hb').style.width=d.bk[i]?'100%':'0';
  var ap=d.ap[i], a=$('#hap'); a.textContent=APZH[ap]||'手動駕駛'; a.className='ap'+(ap?' on':'');
  if(h.map){ var now=performance.now(); if(!h.lastMap||now-h.lastMap>90){h.lastMap=now; hudMap(h,i)} }
}
function hudMap(h,i){
  var c=$('#hmap'); if(!c)return; var g=c.getContext('2d'), m=h.map, W=c.width, H=c.height, pad=14;
  var dx=m.x1-m.x0, dy=m.y1-m.y0, sc=Math.min((W-2*pad)/(dx||1e-9),(H-2*pad)/(dy||1e-9)); if(dx<1e-5&&dy<1e-5)sc=1;
  var ox=(W-dx*sc)/2, oy=(H-dy*sc)/2;
  function X(k){return ox+(m.xs[k]-m.x0)*sc} function Y(k){return H-(oy+(m.ys[k]-m.y0)*sc)}
  g.clearRect(0,0,W,H); g.lineWidth=3; g.lineJoin='round'; g.lineCap='round';
  var n=m.xs.length, st=Math.max(1,Math.floor(n/220));
  g.strokeStyle='rgba(255,255,255,.35)'; g.beginPath(); for(var k=0;k<n;k+=st){ k?g.lineTo(X(k),Y(k)):g.moveTo(X(k),Y(k)) } g.stroke();
  g.strokeStyle='#4aa3ff'; g.beginPath(); for(k=0;k<=i;k+=st){ k?g.lineTo(X(k),Y(k)):g.moveTo(X(k),Y(k)) } g.lineTo(X(i),Y(i)); g.stroke();
  var hd=(h.d.hd?h.d.hd[i]:0)*Math.PI/180, px=X(i), py=Y(i);
  g.save(); g.translate(px,py); g.rotate(hd); g.fillStyle='#fff'; g.beginPath(); g.moveTo(0,-9); g.lineTo(6,7); g.lineTo(0,3); g.lineTo(-6,7); g.closePath(); g.fill(); g.restore();
}
function hudLoop(){ if(!hudRaf)hudRaf=requestAnimationFrame(hudFrame); }
window.__hudState=function(){ if(!S||!S.hud)return null; var h=S.hud,d=h.d,o={state:h.state,idx:h.idx,on:S.hudOn}; if(d&&h.idx>=0){o.t=d.t[h.idx];o.kmh=Math.round(d.sp[h.idx]*36)/10;o.steer=d.st[h.idx];o.accel=d.ac[h.idx];o.brake=d.bk[h.idx];o.gear=d.gr[h.idx];o.blinker=d.bl[h.idx];o.ap=d.ap[h.idx]} var e=$('#hud'); o.text=e?e.textContent:''; return o; };
var expTimer=null;
function expRender(id,j){
  var box=$('#exp'); if(!box)return; if(!j.available){box.style.display='none';return}
  box.style.display='block';
  var h='<div class="k">匯出合併影片</div><div style="margin:6px 0">把前／後／左／右四個鏡頭合成一支 2×2 的 MP4（在 Server 上轉檔，較慢，完成後可下載）。</div>';
  if(j.state==='running')h+='<div class="bar-wrap"><div class="bar-fill" style="width:'+Math.round((j.progress||0)*100)+'%"></div></div><div class="muted" style="margin-top:6px">轉檔中… '+Math.round((j.progress||0)*100)+'%</div>';
  else if(j.state==='done')h+='<a class="abtn primary" href="/cam/export/file?id='+encodeURIComponent(id)+'&dl=1" download>⬇ 下載合併影片（'+((j.size||0)/1048576).toFixed(1)+' MB）</a>';
  else h+=(j.state==='error'?'<div class="msg bad">上次失敗：'+esc(j.error||'')+'</div>':'')+'<button class="abtn" id="expgo">開始匯出</button>';
  box.innerHTML=h;
  var b=$('#expgo'); if(b)b.onclick=function(){ b.disabled=true;
    fetch('/api/cam/export',{method:'POST',headers:{'Content-Type':'application/json','X-Cam-Export':'1'},body:JSON.stringify({id:id})})
    .then(function(r){return r.json().then(function(x){return [r.ok,x]})}).then(function(x){ if(!x[0]){b.disabled=false; alert('無法匯出：'+(x[1].error||''));} else expStatus(id); }); };
  if(expTimer){clearTimeout(expTimer);expTimer=null}
  if(j.state==='running')expTimer=setTimeout(function(){expStatus(id)},3000);
}
function expStatus(id){ fetch('/api/cam/export?id='+encodeURIComponent(id),{cache:'no-store'}).then(function(r){return r.json()}).then(function(j){ if(S&&S.ev.id===id)expRender(id,j) }).catch(function(){}); }
window.__camState=function(){ if(!S)return null; var o={seg:S.seg,t:S.t,playing:S.playing,rate:S.rate,cams:{}}; Object.keys(S.vids).forEach(function(c){var v=S.vids[c]; o.cams[c]={src:!!v.getAttribute('src'),ct:v.currentTime,paused:v.paused,rs:v.readyState}}); return o; };
window.__camSeek=seek; window.__camPlay=play; window.__camPause=pause;
/* ------------------------------------------------ routing */
function route(){ var m=/^#e=(.+)$/.exec(location.hash); if(m)openEvent(decodeURIComponent(m[1])); else showList(); window.scrollTo(0,0); }
window.addEventListener('hashchange',route);
route();
})();
"""


CAM_SHELL_CSS = """
.cambar{display:flex;align-items:center;gap:12px;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:10px 14px;margin:0 0 12px;min-height:52px}
.cambar .sb{flex:1;min-width:0}
.cambar .sb .row{display:flex;justify-content:space-between;gap:8px;font-size:13px}
.cambar .sb .row b{font-variant-numeric:tabular-nums}
.cambar .sbar{height:6px;border-radius:3px;background:var(--panel2);overflow:hidden;margin-top:6px}.cambar .sbar i{display:block;height:100%;background:var(--accent)}
.cambar a{color:var(--accent);text-decoration:none;font-size:13px;white-space:nowrap;min-height:44px;display:inline-flex;align-items:center}
"""


def _storage_bar():
    try:
        import manage as MG
        s = MG.storage(None)
    except Exception:
        return ""
    # Never show the host filesystem total/free size (see manage.storage_panel).
    q = s.get("quota")
    tc = s["teslacam"]
    bar = ""
    if q and q.get("bytes"):
        pct = q["pct"]
        left = "<span>已用 <b>%s</b> / %s（%.1f%%）</span><span class='muted'>剩餘配額 %s</span>" % (
            MG.hb(q["used"]), MG.hb(q["bytes"]), pct, MG.hb(q["free"]))
        bar = "<div class='sbar'><i style='width:%.1f%%'></i></div>" % min(100.0, pct)
    else:
        left = "<span>已用 <b>%s</b></span><span class='muted'>TeslaCam</span>" % MG.hb(tc["bytes"])
    return ("<div class='cambar'><div class='sb'><div class='row'>%s</div>"
            "%s</div><a href='/manage'>儲存空間 ›</a></div>" % (left, bar))


def cam_chrome_html():
    return _storage_bar()


def cam_page(css, esc, root, origin_note="", async_shell=False):
    import ui_shell as UI
    if async_shell:
        chrome = "<div id='cam-chrome' data-async-url='/web/partial/cam' data-cache-key='cam'>" + UI.skeleton_cam_chrome() + "</div>"
    else:
        chrome = _storage_bar()
    doc = ("<!doctype html><html lang='zh-Hant'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name='color-scheme' content='dark'>"
            "<meta name='theme-color' content='#0b0f14'><title>行車紀錄 · TeslaUSB</title><style>" + css + CAM_CSS + "</style></head><body><main>"
            "<header class='top'><div><h1>🎥 行車紀錄</h1><div class='sub'>直接讀取 Server 上的影片，不需要上傳 · 多鏡頭同步播放</div></div>"
            "<nav class='nav'><a href='/'>監控</a><a class='on' href='/cam'>行車紀錄</a></nav></header>"
            + chrome +
            "<div id='camapp'></div>"
            "<footer>影片資料夾：" + esc(root) + "（唯讀）。時間為台北時間；鏡頭時間以檔名為準，各段長度讀自 MP4。" + origin_note + "</footer>"
            "</main><script>" + CAM_JS + "</script></body></html>")
    return UI.decorate(doc, "clips", "影片",
                       "<p>直接讀取 Server 上的影片，不需要上傳。點任一鏡頭可放大；所有鏡頭依同一時鐘同步播放。</p>"
                       "<p>刪除與垃圾桶功能目前暫停開放；儲存空間可在「儲存空間」頁查看。</p>",
                       extra_css=CAM_SHELL_CSS)
