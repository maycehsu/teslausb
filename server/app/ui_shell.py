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
    "<meta name='theme-color' content='#000000'>"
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
        "background_color": "#0b0f14",
        "theme_color": "#000000",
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
    out = ["<nav class='tabbar' aria-label='主要分頁'>"]
    for key, href, label, icon in TABS:
        on = key == active
        out.append("<a href='%s'%s>%s<span>%s</span></a>" % (href, " class='on' aria-current='page'" if on else "", _icon(icon), label))
    out.append("</nav>")
    return "".join(out)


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


SHELL_CSS = """
/* ---- shared shell: Tesla/Apple minimal dark ---- */
:root{color-scheme:dark;--bg:#000;--panel:#111316;--panel2:#1a1d21;--line:#23272d;--txt:#f2f4f7;--mut:#8b939e;--accent:#5aa2ff;--accent2:#2f6fe0;--ok:#34d399;--bad:#f87171;--warn:#fbbf24;--tabh:56px}
@media (prefers-color-scheme:never){:root{--bg:#f5f6f8;--panel:#fff;--panel2:#eef0f3;--line:#e1e4e9;--txt:#111418;--mut:#66707c;--accent:#1d6fdc;--accent2:#1d6fdc}}
html,body{overflow-x:hidden;max-width:100%}
body{background:var(--bg);-webkit-font-smoothing:antialiased}
main{max-width:980px;padding:calc(8px + env(safe-area-inset-top)) 16px 40px}
header.top.appbar{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:6px 0 18px;min-height:44px}
header.top.appbar h1{font-size:26px;font-weight:700;letter-spacing:-.3px;margin:0}
header.top.appbar .sub{color:var(--mut);font-size:12px;margin-top:2px;display:flex;align-items:center;gap:4px}
header.top.appbar .acts{display:flex;align-items:center;gap:10px}
.tabs-top{display:flex;gap:2px;padding:3px;border-radius:12px;background:var(--panel);border:1px solid var(--line)}
.tabs-top a{color:var(--mut);text-decoration:none;padding:7px 16px;border-radius:9px;font-size:14px;font-weight:500;min-height:36px;display:inline-flex;align-items:center;transition:background .15s,color .15s}
.tabs-top a.on{background:var(--panel2);color:var(--txt)}
.helpbtn{width:36px;height:36px;border-radius:50%;border:1px solid var(--line);background:var(--panel);color:var(--mut);font-size:16px;font-weight:600;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;padding:0;touch-action:manipulation}
.helpbtn:hover{color:var(--txt)}
.tabbar{display:none}
h2{font-size:13px;font-weight:600;color:var(--mut);letter-spacing:.4px;text-transform:none;margin:26px 0 8px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:18px}
.fold>summary{background:var(--panel);border-radius:16px;font-size:15px}
.fold>summary .fold-state{display:none!important}
footer{display:none}
/* help sheet */
.helpback{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:60;backdrop-filter:blur(2px)}
.helpsheet{position:fixed;left:50%;bottom:0;transform:translateX(-50%);width:min(640px,100%);max-height:82vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-bottom:0;border-radius:22px 22px 0 0;z-index:61;padding:8px 20px calc(24px + env(safe-area-inset-bottom));animation:slideup .22s ease}
@keyframes slideup{from{transform:translate(-50%,30px);opacity:.4}to{transform:translate(-50%,0);opacity:1}}
.help-grip{width:38px;height:5px;border-radius:3px;background:var(--line);margin:4px auto 10px}
.help-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px}
.help-head h2{margin:0;font-size:17px;color:var(--txt)}
.help-close{width:36px;height:36px;border-radius:50%;border:0;background:var(--panel2);color:var(--mut);font-size:14px;cursor:pointer}
.help-body{color:var(--mut);font-size:13.5px;line-height:1.7}
.help-body p{margin:8px 0}.help-body b{color:var(--txt)}
.help-body h3{font-size:14px;color:var(--txt);margin:14px 0 4px}
.help-body ul,.help-body ol{padding-left:20px;margin:6px 0}
body.help-open{overflow:hidden}
@media (max-width:768px){
  .tabs-top{display:none}
  .helpbtn{width:44px;height:44px}
  main{padding:calc(6px + env(safe-area-inset-top)) 14px calc(var(--tabh) + 28px + env(safe-area-inset-bottom))}
  header.top.appbar h1{font-size:28px}
  .tabbar{position:fixed;left:0;right:0;bottom:0;z-index:40;display:grid;grid-template-columns:repeat(4,1fr);background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:saturate(180%) blur(18px);-webkit-backdrop-filter:saturate(180%) blur(18px);border-top:1px solid var(--line);padding:4px 4px env(safe-area-inset-bottom)}
  .tabbar a{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;min-height:var(--tabh);color:var(--mut);text-decoration:none;font-size:10.5px;font-weight:500;border-radius:12px;touch-action:manipulation}
  .tabbar a .ti{width:24px;height:24px}
  .tabbar a.on{color:var(--accent)}
  .mbar{bottom:calc(var(--tabh) + env(safe-area-inset-bottom))!important}
}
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
    tail = bottom_nav(active) + help_sheet("說明", "".join(notes) + (help_html or "")) + HELP_JS + SW_REGISTER_JS
    if "</body>" in doc:
        doc = doc.replace("</body>", tail + "</body>", 1)
    else:
        doc += tail
    return doc
