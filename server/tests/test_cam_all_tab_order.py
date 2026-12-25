#!/usr/bin/env python3
"""/cam list: 「全部」 merges every clip type into one chronological grid (newest first)."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
sys.path.insert(0, APP)
import camview as CV  # noqa: E402
import teslausb_web as WEB  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

# (category, folder, kind) interleaved in time so grouping by category would break the order
EVENTS = [
    ("SentryClips", "2026-12-24_23-50-00", "sentry"),
    ("SavedClips", "2026-12-24_23-30-00", "saved"),
    ("RecentClips", "RecentPick_20261224_2300-2320", "recent"),
    ("SentryClips", "2026-12-24_22-40-00", "sentry"),
    ("SavedClips", "2026-12-24_22-10-00", "saved"),
    ("RecentClips", "2026-12-24", "recent"),
    ("SentryClips", "2026-12-24_20-00-00", "sentry"),
]
RECENT_PICK_CLIP = "2026-12-24_23-05-00"
RECENT_DATE_CLIPS = ["2026-12-24_21-00-00", "2026-12-24_21-01-00"]


def _epoch(name):
    return int(time.mktime(time.strptime(name, "%Y-%m-%d_%H-%M-%S")))


class CamAllTabOrderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cam-all-")
        cls.cam = os.path.join(cls.tmp, "teslacam")
        for cat, folder, kind in EVENTS:
            d = os.path.join(cls.cam, cat, folder)
            os.makedirs(d)
            if cat == "RecentClips":
                names = [RECENT_PICK_CLIP] if folder.startswith("RecentPick") else RECENT_DATE_CLIPS
            else:
                names = [folder]
                with open(os.path.join(d, "event.json"), "w", encoding="utf-8") as f:
                    json.dump({"timestamp": folder.replace("_", "T").replace("-", ":", 2)}, f)
            for n in names:
                for c in ("front", "back"):
                    with open(os.path.join(d, "%s-%s.mp4" % (n, c)), "wb") as f:
                        f.write(b"\x00" * 512)
        state = os.path.join(cls.tmp, "state")
        os.makedirs(state)
        cls.srv = WEB.create_server(bind="127.0.0.1", port=0, state_dir=state, cam_root=cls.cam,
                                    partial_dir=os.path.join(cls.tmp, "partial"),
                                    chime_dir=os.path.join(cls.tmp, "chimes"),
                                    trash_dir=os.path.join(cls.tmp, "trash"), start_live=False)
        cls.base = "http://127.0.0.1:%d" % cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.status, r.read().decode()

    def test_api_lists_all_types_newest_first(self):
        code, body = self.get("/api/cam/events")
        self.assertEqual(code, 200)
        evs = json.loads(body)["events"]
        self.assertEqual(len(evs), len(EVENTS))
        starts = [e["start"] for e in evs]
        self.assertEqual(starts, sorted(starts, reverse=True))
        self.assertEqual({e["kind"] for e in evs}, {"sentry", "saved", "recent"})
        code, page = self.get("/cam")
        self.assertEqual(code, 200)
        self.assertIn("data-view=\"all\"", page)

    def test_source_all_view_is_single_grid(self):
        js = CV.CAM_JS
        self.assertIn("if(filter==='all')", js)
        m = re.search(r"if\(filter==='all'\)\{(.*?)\} else \{", js, re.S)
        self.assertIsNotNone(m)
        self.assertNotIn("<h2>", m.group(1))

    @unittest.skipUnless(os.path.exists(CHROME), "Google Chrome not installed")
    def test_browser_all_tab_mixed_chronological(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = os.path.join(self.tmp, "check.mjs")
        with open(script, "w", encoding="utf-8") as f:
            f.write(BROWSER_JS)
        prof = os.path.join(self.tmp, "chrome-prof")
        p = subprocess.run([node, script, CHROME, self.base + "/cam", prof], capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        res = json.loads(p.stdout.strip().splitlines()[-1])
        exp_all = ["sentry", "saved", "recent", "sentry", "saved", "recent", "sentry"]
        self.assertEqual(res["all"]["kinds"], exp_all, res)
        self.assertEqual(res["all"]["h2"], 0, "「全部」 must not have per-category headings")
        self.assertEqual(res["all"]["grids"], 1)
        self.assertEqual(res["all"]["starts"], sorted(res["all"]["starts"], reverse=True))
        self.assertEqual(len(set(res["all"]["labels"])), 3)
        for k in ("sentry", "saved", "recent"):
            v = res[k]
            self.assertTrue(v["kinds"] and all(x == k for x in v["kinds"]), (k, v))
            self.assertEqual(v["starts"], sorted(v["starts"], reverse=True))
            self.assertEqual(v["h2"], 1)
        self.assertEqual(res["back"]["kinds"], exp_all)
        self.assertTrue(res["opened"]["player"], res["opened"])
        self.assertEqual(res["errors"], [])
        self.assertLessEqual(res["scrollWidth"], 390)


BROWSER_JS = r"""
import { spawn } from 'node:child_process';
const [chrome, url, prof] = process.argv.slice(2);
const port = 9300 + Math.floor(Math.random() * 500);
const cp = spawn(chrome, ['--headless=new', '--mute-audio', '--no-first-run', '--disable-gpu',
  '--user-data-dir=' + prof, '--remote-debugging-port=' + port, '--window-size=390,844', 'about:blank'], { stdio: 'ignore' });
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
let ws, id = 0; const pend = new Map(); const errors = [];
async function target() {
  for (let i = 0; i < 60; i++) {
    try { const l = await (await fetch('http://127.0.0.1:' + port + '/json')).json();
      const t = l.find(x => x.type === 'page'); if (t) return t.webSocketDebuggerUrl; } catch (e) {}
    await sleep(250);
  }
  throw new Error('chrome not reachable');
}
function send(method, params = {}) { return new Promise((res, rej) => { const i = ++id; pend.set(i, { res, rej }); ws.send(JSON.stringify({ id: i, method, params })); }); }
async function ev(expr) { const r = await send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true }); if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails)); return r.result.value; }
const SNAP = `(() => { const evs=[...document.querySelectorAll('#evs .ev')];
  const parse=(s)=>{const m=/(\\d{4})\\D+(\\d{2})\\D+(\\d{2})\\D+(\\d{2}):(\\d{2}):(\\d{2})/.exec(s);return m?Date.UTC(+m[1],m[2]-1,+m[3],+m[4],+m[5],+m[6]):null};
  return { kinds: evs.map(e=>e.getAttribute('data-kind')), labels: evs.map(e=>(e.querySelector('.chip.kind')||{}).textContent),
    starts: evs.map(e=>parse(e.querySelector('.t1').textContent)), h2: document.querySelectorAll('#evs h2').length,
    grids: document.querySelectorAll('#evs .evgrid').length }; })()`;
async function tab(f) { await ev(`document.querySelector('#tabs button[data-f="${f}"]').click()`); await sleep(150); return ev(SNAP); }
try {
  ws = new WebSocket(await target());
  ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id && pend.has(d.id)) { const p = pend.get(d.id); pend.delete(d.id); d.error ? p.rej(new Error(d.error.message)) : p.res(d.result); }
    if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails.text + ' ' + ((d.params.exceptionDetails.exception||{}).description||''));
    if (d.method === 'Runtime.consoleAPICalled' && d.params.type === 'error') errors.push('console.error'); };
  await new Promise(r => ws.onopen = r);
  await send('Runtime.enable'); await send('Page.enable');
  await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
  await send('Page.navigate', { url }); await sleep(2500);
  const out = {};
  out.all = await ev(SNAP);
  for (const k of ['sentry', 'saved', 'recent']) out[k] = await tab(k);
  out.back = await tab('all');
  // open a middle card (a different type than the first) and check the multi-camera player appears
  await ev(`document.querySelectorAll('#evs .ev')[2].click()`); await sleep(2000);
  out.opened = await ev(`({ hash: location.hash, player: !!document.querySelector('.cams video'), cams: document.querySelectorAll('.cam').length })`);
  out.scrollWidth = await ev('document.documentElement.scrollWidth');
  out.errors = errors;
  console.log(JSON.stringify(out));
} catch (e) { console.error(String(e && e.stack || e)); process.exitCode = 1; }
finally { try { ws && ws.close(); } catch (e) {} cp.kill('SIGKILL'); }
"""

if __name__ == "__main__":
    unittest.main()

