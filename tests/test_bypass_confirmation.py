"""Choosing "Runs without asking" in the app asks once per chat; other modes switch at once."""
from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from axon.features.dashboard_web import APP_JS

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the page script")


def _fn(name: str) -> str:
    m = re.search(r"^(?:async )?function " + re.escape(name) + r"\(.*?^}\n", APP_JS, re.S | re.M)
    assert m, name
    return m.group(0)


def _node(body: str) -> str:
    p = subprocess.run(["node", "-"], input=body, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


HARNESS = """
const BYPASS_OK = new Set(); let dialogs = 0, answer = true; const made = [];
const document = { body: { append(n) { dialogs++; const b = made.filter(m => m.tag === 'button'); setTimeout(() => (answer ? b[b.length - 1] : b[b.length - 2]).attrs.onclick(), 0); } } };
function h(tag, attrs, ...kids) { const n = { tag, attrs: attrs || {}, kids, remove() {}, addEventListener() {}, focus() {}, append() {} }; made.push(n); return n; }
"""


@needs_node
def test_the_confirmation_is_asked_once_per_chat_and_only_for_bypass():
    out = _node(HARNESS + _fn("confirmBypass") + """
    (async () => {
      const A = { sid: 'a', st: { mode: 'default' } }, B = { sid: 'b', st: { mode: 'default' } };
      const r = [];
      r.push(await confirmBypass(A, 'plan'), dialogs);          // other modes: no dialog
      r.push(await confirmBypass(A, 'bypass'), dialogs);        // first time in this chat: one dialog
      r.push(await confirmBypass(A, 'bypass'), dialogs);        // same chat: no second dialog
      r.push(await confirmBypass(B, 'bypass'), dialogs);        // another chat asks again
      console.log(r.join(','));
    })();
    """)
    assert out == "true,0,true,1,true,1,true,2"


@needs_node
def test_declining_keeps_the_mode_and_asks_again_next_time():
    out = _node(HARNESS + "answer = false;\n" + _fn("confirmBypass") + """
    (async () => {
      const A = { sid: 'a', st: { mode: 'default' } };
      const first = await confirmBypass(A, 'bypass'); const second = await confirmBypass(A, 'bypass');
      console.log([first, second, dialogs].join(','));
    })();
    """)
    assert out == "false,false,2"


@needs_node
def test_declining_during_the_shift_tab_cycle_goes_on_to_the_asking_mode():
    """"Keep asking first" from Auto used to leave Auto on, and every next Shift+Tab asked the same question again."""
    out = _node(_fn("cycleMode") + """
    const sent = []; const UI = { chat: { sid: 'a', st: { mode: 'auto' }, foot: {} }, active: { route: 'chat' } };
    const WB_MODES = [['default', 'Asks first'], ['acceptEdits', 'Edits allowed'], ['plan', 'Plan only'], ['auto', 'Auto'], ['bypass', 'Runs without asking']];
    const phoneMay = () => true, activePane = () => ({ querySelector: () => null }), toast = () => {};
    const confirmBypass = () => Promise.resolve(false), runCmd = (C, line) => { sent.push(line); return Promise.resolve(); };
    let phone = true; const onPhone = () => phone;
    const onPhoneDid = cycleMode(); phone = false; cycleMode(); setTimeout(() => console.log(onPhoneDid, sent.join(',')), 5);
    """)
    assert out == "false /mode default"        # nothing is sent from a phone, where /mode is refused


def test_a_phone_is_not_offered_what_only_the_computer_may_do():
    """The mode menu, the rule buttons and "Save key" all call computer-only routes: a phone got an error from each."""
    for needle in ("if (onPhone()) { toast('The permission mode is changed on the computer, not from a phone.'); return; }",
                   "if (!phoneMay('control')) { toast(PHONE_ONLY_HERE); return; }",   # the model, on a phone without full control
                   "const fixed = s.key === 'mode' && onPhone(); if (fixed) ctl.disabled = true;",
                   "onPhone() ? h('p', { class: 'muted' }, 'Rules are added and removed on the computer.')",
                   "p.requires_key && !onPhone() ? h('div', { class: 'formrow' }, key,",
                   "onPhone() ? h('p', { class: 'muted' }, 'Keys are added on the computer.') : h('div', { class: 'formrow' }, ckey)"):
        assert needle in APP_JS, needle


def test_every_place_that_sets_the_mode_asks_first():
    for needle in ("confirmBypass(C, v)", "confirmBypass(C, nx[0])", "confirmBypass(C, sel.value)",
                   "confirmBypass(UI.chat, modeSel.value)", "confirmBypass(UI.chat, v)"):
        assert needle in APP_JS, needle
