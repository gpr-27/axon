"""The look of the Axon web app: restyles every screen without changing how any of them work.

Art direction "Conduction": a turn is a signal travelling along a fibre, one hairline with a node per tool call, and
everything else recedes. Neutrals are true grays, actions are the brand teal, and a light gray marks a signal in flight. ``DESIGN_CSS`` holds the tokens and base rules; ``FINISH_CSS`` is served after every other sheet and has the last word.
"""

from axon.features.dash_web_files import web_file  # noqa: E402

_DARK = (
    "--canvas:#0E0E0E;--page:#161616;--surface:#161616;--raised:#212121;--raised2:#2C2C2C;--float:#242424;--field:#1C1C1C;--you:#2A2A2A;--grid:#262626;"
    "--line:rgba(255,255,255,.09);--line2:rgba(255,255,255,.18);--ink:#EDEDED;--ink2:#A8A8A8;--muted:#A8A8A8;--link:#6FE6CE;"
    "--code-bg:#101010;--primary:#4FE3C4;--on-primary:#04221B;--accent:#CFCFCF;--info:#93BBFF;--ok:#74E0A0;--on-bad:#2B060E;"
    "--warn:#F4C25E;--bad:#FF8498;--add:#74E0A0;--del:#FF8498;--add-bg:#14332C;--del-bg:#3F1F24;"
    "--shadow:0 14px 44px rgba(0,0,0,.6);--tint-shadow:rgba(0,0,0,.32);--scrim:rgba(0,0,0,.6);--soft:rgba(79,227,196,.15);"
    "--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;--s5:#a3a3a3;--s6:#008300;--s7:#4cc0d4;--s8:#e66767;"
    "--grid-line:rgba(255,255,255,.09)"
)
_LIGHT = (
    "--canvas:#ECECEC;--page:#FAFAFA;--surface:#FAFAFA;--raised:#F0F0F0;--raised2:#E4E4E4;--float:#FFFFFF;--field:#FFFFFF;--you:#EAEAEA;--grid:#E3E3E3;"
    "--line:rgba(0,0,0,.09);--line2:rgba(0,0,0,.18);--ink:#1A1A1A;--ink2:#595959;--muted:#595959;--link:#006E5C;"
    "--code-bg:#F4F4F4;--primary:#00705E;--on-primary:#FFFFFF;--accent:#4A4A4A;--info:#2B58BC;--ok:#1B7340;--on-bad:#FFFFFF;"
    "--warn:#8A5600;--bad:#BC1F3F;--add:#1B7340;--del:#BC1F3F;--add-bg:#DCF3E4;--del-bg:#FBE4E4;"
    "--shadow:0 14px 44px rgba(0,0,0,.16);--tint-shadow:rgba(0,0,0,.07);--scrim:rgba(0,0,0,.32);--soft:rgba(0,112,94,.11);"
    "--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#7a7a7a;--s6:#008300;--s7:#0c8aa0;--s8:#e34948;"
    "--grid-line:rgba(0,0,0,.09)"
)

_UI_STACK = '"Avenir Next",Avenir,"Segoe UI Variable Text","Segoe UI",Cantarell,"Noto Sans",ui-sans-serif,-apple-system,system-ui,sans-serif'
_VARS = (
    f"--font-ui:{_UI_STACK};"
    "--font-response:var(--font-ui);"
    "--font-code:ui-monospace,SFMono-Regular,\"SF Mono\",Menlo,Consolas,monospace;"
    "--size-response:16px;--size-code:13px;--measure-chat:720px"
)


# ── type pass ──
# One interface face (--font-ui), one code face (--font-code, code only), sizes 12 13 14 15 17 22 (16 stays for form
# fields, which iOS would zoom otherwise), weights 400 500 600. The app's style sheets were written over time with
# half sizes and heavier weights, so the served sheet passes through ``snap_type`` instead of editing every rule.
import re as _re  # noqa: E402

_SIZE_STEPS = ((12.4, 12), (13.4, 13), (14.4, 14), (15.4, 15), (16.4, 16), (18.4, 17), (999, 22))


def _snap_size(px: float) -> int:
    for top, size in _SIZE_STEPS:
        if px <= top:
            return size
    return 22


def _snap_weight(w: int) -> int:
    return 400 if w <= 450 else 500 if w <= 550 else 600


TYPE_TAIL = web_file("css/type-tail.css")


def _snap_decls(decls: str) -> str:
    """The declarations of one rule that break the scale, rewritten on it (empty when the rule is already fine)."""
    out: list[str] = []
    for prop, val in _re.findall(r"(?:^|;)\s*(font(?:-size|-weight|-style|-family)?)\s*:\s*([^;]+)", decls):
        val = val.strip()
        if prop == "font-size":
            m = _re.fullmatch(r"(\d+(?:\.\d+)?)px", val)
            if m and _snap_size(float(m.group(1))) != float(m.group(1)):
                out.append(f"font-size:{_snap_size(float(m.group(1)))}px")
        elif prop == "font-weight":
            if val in ("bold", "bolder"):
                out.append("font-weight:600")
            elif val.isdigit() and _snap_weight(int(val)) != int(val):
                out.append(f"font-weight:{_snap_weight(int(val))}")
        elif prop == "font-style":
            if val == "italic":
                out.append("font-style:normal")
        elif prop == "font-family":
            if "monospace" in val and "var(" not in val:
                out.append("font-family:var(--font-code)")
        else:   # the font shorthand: [italic] [weight] size[/line-height] family
            m = _re.match(r"(italic\s+)?(?:(\d{3})\s+)?(\d+(?:\.\d+)?)px", val)
            if m:
                if m.group(1):
                    out.append("font-style:normal")
                if m.group(2) and _snap_weight(int(m.group(2))) != int(m.group(2)):
                    out.append(f"font-weight:{_snap_weight(int(m.group(2)))}")
                if _snap_size(float(m.group(3))) != float(m.group(3)):
                    out.append(f"font-size:{_snap_size(float(m.group(3)))}px")
            if "monospace" in val and "var(" not in val:
                out.append("font-family:var(--font-code)")
    return ";".join(out)


def type_overrides(css: str) -> str:
    """Rules, in the order they appear (inside their @media), that put every off-scale size, weight, italic and
    monospace label of ``css`` on the scale. The sheets themselves stay as they are; this goes after them."""
    out: list[str] = []
    stack: list[tuple[str, list[str]]] = []
    pos, n = 0, len(css)
    while pos < n:
        o, c = css.find("{", pos), css.find("}", pos)
        if o == -1 and c == -1:
            break
        if o != -1 and (c == -1 or o < c):
            head = css[pos:o].strip()
            # a rule block ends at the next "}" with no "{" between
            nxt_close = css.find("}", o + 1)
            nxt_open = css.find("{", o + 1)
            if head.startswith("@") or (nxt_open != -1 and nxt_open < nxt_close):
                stack.append((head, []))
                pos = o + 1
                continue
            body = css[o + 1:nxt_close]
            fix = _snap_decls(body)
            if fix and not any(s[0].startswith(("@keyframes", "@font-face")) for s in stack):
                rule = f"{head}{{{fix}}}"
                (stack[-1][1] if stack else out).append(rule)
            pos = nxt_close + 1
        else:
            if stack:
                head, rules = stack.pop()
                if rules and not head.startswith(("@keyframes", "@font-face")):
                    block = f"{head}{{{''.join(rules)}}}"
                    (stack[-1][1] if stack else out).append(block)
            pos = c + 1
    return "\n".join(out) + "\n"


DESIGN_CSS = (
    f":root{{{_VARS}}}\n"
    f":root{{{_DARK}}}\n"
    f"@media (prefers-color-scheme:light){{:root:not([data-theme=\"dark\"]){{{_LIGHT}}}}}\n"
    f":root[data-theme=\"dark\"]{{{_DARK}}}\n"
    f":root[data-theme=\"light\"]{{{_LIGHT}}}\n"
    + web_file("css/design.css")
)


FINISH_CSS = web_file("css/finish.css")
