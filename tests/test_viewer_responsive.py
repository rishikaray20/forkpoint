"""Viewer layout on narrow windows (tablets, phones) and touch input on the map.

Headless Chrome will not make a window narrower than about 500px, so the
phone case runs at 520px, which already gets the one-column layout (the
breakpoint is 760px)."""

from __future__ import annotations

import unittest

from tests.test_html import SAMPLES, load_json
from tests.test_viewer_ux import BrowserCase

LAYOUT = r"""
  var vw = document.documentElement.clientWidth;
  var cards = ['fp-source', 'fp-side', 'fp-locals', 'fp-stack', 'fp-output'].map(function (id) { return rect(document.getElementById(id)); });
  var off = $$('.topbar .run, .topbar .jumps, .topbar .verdict').filter(function (el) { var r = rect(el); return r[1] > vw + 1 || r[0] < -1; });
  return {
    vw: vw,
    docW: document.documentElement.scrollWidth,
    lefts: cards.map(function (r) { return Math.round(r[0]); }),
    rights: cards.map(function (r) { return Math.round(r[1]); }),
    tops: cards.map(function (r) { return Math.round(r[2]); }),
    offscreen: off.map(function (el) { return el.className; })
  };
"""

TOUCH = r"""
  var svg = $('#fp-subway svg.map'), r = svg.getBoundingClientRect();
  var y = r.top + r.height / 2;
  var fire = function (type, x, kind) {
    svg.dispatchEvent(new PointerEvent(type, {pointerId: 7, pointerType: kind, isPrimary: true, button: 0, buttons: type === 'pointerup' ? 0 : 1,
      clientX: x, clientY: y, bubbles: true, cancelable: true}));
    forkpoint.flush();
  };
  var out = {};
  out.start = forkpoint.state.e;
  // a swipe (finger moves 80px) does not pick
  fire('pointerdown', r.left + 30, 'touch'); fire('pointermove', r.left + 70, 'touch'); fire('pointerup', r.left + 110, 'touch');
  out.afterSwipe = forkpoint.state.e;
  // a tap picks the point under the finger
  fire('pointerdown', r.left + 30, 'touch'); fire('pointerup', r.left + 32, 'touch');
  out.afterTap = forkpoint.state.e;
  // a mouse still picks on press and drags
  fire('pointerdown', r.right - 30, 'mouse'); out.afterMouse = forkpoint.state.e;
  fire('pointerup', r.right - 30, 'mouse');
  out.touchAction = getComputedStyle(svg).touchAction;
  return out;
"""


class TestNarrowLayout(BrowserCase):
    def test_page_never_wider_than_the_window(self):
        for size in ("520,900", "760,900", "900,1000"):
            with self.subTest(size=size):
                res = self.run_viewer(load_json(SAMPLES[0]), LAYOUT, size=size)
                self.assertLessEqual(res["docW"], res["vw"], res)
                self.assertEqual(res["offscreen"], [], res)
                self.assertTrue(all(r <= res["vw"] + 1 for r in res["rights"]), res)

    def test_phone_layout_is_one_column_in_reading_order(self):
        res = self.run_viewer(load_json(SAMPLES[0]), LAYOUT, size="520,900")
        self.assertEqual(len(set(res["lefts"])), 1, res)  # source, chain, variables, stacks, output
        self.assertEqual(res["tops"], sorted(res["tops"]), res)

    def test_desktop_keeps_three_columns(self):
        res = self.run_viewer(load_json(SAMPLES[0]), LAYOUT, size="1400,900")
        self.assertEqual(len(set(res["lefts"])), 3, res)


class TestMapTouch(BrowserCase):
    def test_tap_picks_swipe_scrolls_mouse_drags(self):
        res = self.run_viewer(load_json(SAMPLES[0]), TOUCH)
        self.assertEqual(res["afterSwipe"], res["start"], res)
        self.assertNotEqual(res["afterTap"], res["start"], res)
        self.assertNotEqual(res["afterMouse"], res["afterTap"], res)


if __name__ == "__main__":
    unittest.main()
