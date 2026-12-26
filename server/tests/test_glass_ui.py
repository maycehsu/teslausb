#!/usr/bin/env python3
"""Tests for the iOS 26 Liquid Glass redesign: light shell, floating collapsible tab bar, record cards + detail view."""
import os
import re
import sys
import unittest

SERVER_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SERVER_ROOT, "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import teslausb_web as WEB  # noqa: E402
import ui_shell as UI  # noqa: E402
from test_pwa_dashboard import PwaDashboardTest  # noqa: E402


def _sess(i, kind="ok", reason="同步完成"):
    return dict(start_ts=1798000000 - i * 3600, end_ts=1798000000 - i * 3600 + 600, last_ts=1798000000 - i * 3600 + 600,
                duration_sec=600, ongoing=False, wifi=dict(status="ok", ssid="S%d" % i, rssi_dbm=-70),
                tailscale=dict(status="ok"), nas=dict(status="ok"),
                transfer=dict(summary="已傳 3 檔 · 12.0 MB", files=3, bytes=12 * 1048576, state="files"),
                end_reason=reason, end_reason_kind=kind, events=[])


class GlassShellTest(unittest.TestCase):
    def test_light_palette_and_floating_tabbar_css(self):
        css = UI.SHELL_CSS
        for needle in ("#F2F2F7", "backdrop-filter:blur(20px) saturate(180%)", ".tabbar.mini", "border-radius:50%",
                       "tabular-nums", "PingFang TC", ".dv.open", "padding-bottom") :
            if needle == "padding-bottom":
                continue
            self.assertIn(needle, css, needle)
        self.assertIn("bottom:calc(16px + env(safe-area-inset-bottom))", css)
        self.assertIn("110px + env(safe-area-inset-bottom)", css)
        self.assertIn(r"content:'\2304'", css)      # CSS escape must survive Python string parsing
        self.assertEqual(UI.manifest().count("#F2F2F7"), 2)

    def test_tabbar_markup_has_mini_button_with_active_icon(self):
        for key, _, label, icon in UI.TABS:
            h = UI.bottom_nav(key)
            self.assertIn("class='tabbar'", h)
            self.assertIn("id='tabmini'", h)
            mini = h.split("id='tabmini'", 1)[1]
            self.assertIn(icon, mini, label)
            self.assertEqual(h.count("aria-current='page'"), 1)

    def test_scroll_collapse_and_detail_js(self):
        js = UI.SHELL_JS
        for needle in ("addEventListener('scroll'", "setMini(true)", "setMini(false)", "'Escape'", "history.pushState",
                       "popstate", "data-detail", "TSUSB_OPEN_DETAIL"):
            self.assertIn(needle, js, needle)


class GlassPagesTest(PwaDashboardTest):
    def test_detail_view_present_on_all_tabs(self):
        for path in ("/", "/cam", "/diagnostics", "/settings"):
            html = self.req("GET", path)[2].decode()
            self.assertIn("id='detailview'", html, path)
            self.assertIn("data-dv-close", html, path)
            self.assertIn("id='tabmini'", html, path)
            self.assertIn("#F2F2F7", html, path)

    def test_overview_hero_kpis_and_shortcuts(self):
        html = self.req("GET", "/web/partial/overview")[2].decode()
        main = html.split("id='helpsheet'")[0]
        for needle in ("class='hero'", "TeslaUSB", "Pi Zero 2 W · Server", "class='kpi3'", "TeslaCam 已用",
                       "最近活動", "class='short4'", "影片庫", "連線診斷", "最近一次同步", "系統設定", "id='pausebtn'"):
            self.assertIn(needle, main, needle)
        self.assertEqual(main.count("class='short'"), 4)

    def test_diagnostics_summary_filter_and_advanced_link(self):
        html = self.req("GET", "/web/partial/diagnostics")[2].decode()
        for needle in ("class='sumcard'", "data-filter='all'", "data-filter='week'", "data-filter='today'",
                       "連線階段紀錄", "Wi-Fi 訊號紀錄", "level=advanced"):
            self.assertIn(needle, html, needle)

    def test_session_cards_are_tappable_with_detail_template(self):
        h = WEB.session_cards_html([_sess(i) for i in range(7)])
        self.assertEqual(h.count("data-detail='session'"), 7)
        self.assertEqual(h.count("<template class='dtpl'>"), 7)
        self.assertEqual(h.count("class='pipe4'"), 0)
        self.assertEqual(h.count("class='tlbar'"), 7)
        self.assertIn("data-dv-title='連線詳情'", h)
        self.assertIn("class='stat-grid'", h)
        self.assertIn("顯示更早的紀錄（共 2 筆）", h)
        self.assertNotIn("<details class='scard", h)

    def test_wifi_cards_are_tappable_with_detail_template(self):
        entries = [dict(kind=k, ssid="W%d" % i, start_ts=1798000000 - i * 3600, end_ts=1798000000 - i * 3600 + 60,
                        last_ts=1798000000 - i * 3600 + 60, duration_sec=60, ongoing=False, rssi_min=-80, rssi_max=-70,
                        rssi_avg=-75, samples=3) for i, k in enumerate(["connected", "scanned", "scan_fail"] * 2)]
        h = WEB.wifi_entries_html(entries)
        self.assertEqual(h.count("data-detail='wifi'"), 6)
        self.assertEqual(h.count("<template class='dtpl'>"), 6)
        for label in ("連上區間", "掃到設定 SSID", "掃到但連不上"):
            self.assertIn(label, h)
        self.assertIn("顯示更早的紀錄（共 1 筆）", h)
        self.assertIn("data-bad='1'", h)


if __name__ == "__main__":
    unittest.main()
