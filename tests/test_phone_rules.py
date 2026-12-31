"""What a paired phone may do. The list is an allow-list: a route or a command that nobody has decided about is refused.

The phone here is a stolen one: signed in, with the page key, sending whatever it likes."""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent / "e2e"))
sys.path.insert(0, str(Path(__file__).parent))

import axon.features  # noqa: E402
from axon.features import dash_phone_rules as rules  # noqa: E402
from axon.features.dash_common import DashError  # noqa: E402
from axon.features.dash_devices import CAPS, DEFAULT_CAPS  # noqa: E402
from phone_client import Phone  # noqa: E402
from test_dashboard import c, env, llm, server  # noqa: E402,F401
from test_dashboard_app import wait_for  # noqa: E402

FEATURES = Path(axon.features.__file__).parent
EVERYTHING = [x for x in CAPS]


@pytest.fixture
def phone(server):
    yield Phone(server).pair()
    server.phone.stop()


# ── every route has a decision ──

SHORT = {("dash_workbench.py", "name"): "/api/workbench/", ("dash_api.py", "name"): "/api/insights/", ("dash_vault.py", "action"): "/api/vault/"}


def registered() -> dict[str, set[str]]:
    """Every "METHOD /api/route" the handlers compare a request with, and where."""
    out: dict[str, set[str]] = {}
    for f in sorted(FEATURES.glob("dash*.py")):
        if f.name == "dash_phone_rules.py":
            continue
        for fn in ast.walk(ast.parse(f.read_text("utf-8"))):
            if not isinstance(fn, ast.FunctionDef):
                continue
            method = {"_sse_hub": "GET", "_answer": "POST"}.get(fn.name) or ("POST" if "post" in fn.name.lower() else "GET" if "get" in fn.name.lower() else "")
            for x in ast.walk(fn):
                if not (method and isinstance(x, ast.Compare) and isinstance(x.left, ast.Name) and isinstance(x.ops[0], (ast.Eq, ast.In))):
                    continue
                short = SHORT.get((f.name, x.left.id), "") if fn.name in ("handle_get", "handle_post", "insights_get", "insights_post", "post") else ""
                if x.left.id != "route" and not short:
                    continue
                for k in ast.walk(x.comparators[0]):
                    if isinstance(k, ast.Constant) and isinstance(k.value, str):
                        name = short + k.value if short else k.value
                        if name.startswith("/api/") and not name.endswith("/"):
                            out.setdefault(f"{method} {name}", set()).add(f"{f.name}:{x.lineno}")
    return out


def test_every_registered_route_has_a_phone_decision():
    found = registered()
    assert len(found) > 150
    missing = {r: sorted(w) for r, w in found.items() if r not in rules.ROUTES}
    assert not missing, ("These routes have no phone decision, so phones are refused. Add each one to a group in "
                         f"dash_phone_rules.py (computer, if in doubt): {missing}")


def test_every_api_path_written_anywhere_in_the_dashboard_is_known_to_the_table():
    """The second net, for a route that is matched in some other way: any "/api/…" text in the server or the page."""
    known = {r.split(" ")[1] for r in rules.ROUTES}
    unknown = {}
    for f in sorted(FEATURES.glob("dash*.py")):
        for path in re.findall(r"""["'`](/api/[a-z0-9_/]*[a-z0-9_])(?=["'`?])""", f.read_text("utf-8")):
            if path not in known and not any(k.startswith(path + "/") for k in known) and path != "/api/session":
                unknown.setdefault(path, set()).add(f.name)
    assert not unknown


def test_the_table_has_no_route_that_is_gone():
    text = "\n".join(f.read_text("utf-8") for f in FEATURES.glob("dash*.py") if f.name != "dash_phone_rules.py")
    found = registered()
    from axon.agent.queue_ops import OPS                    # /api/chat/queue/<op> is matched against this list
    found |= {f"POST /api/chat/queue/{op}": set() for op in OPS}
    gone = [r for r in rules.ROUTES if r not in found and "<id>" not in r and r.split(" ")[1] not in text
            and not re.search(rf"""["']{re.escape(r.rsplit("/", 1)[1])}["']""", text)]
    assert not gone


def test_a_new_route_is_refused_until_somebody_decides(phone, server):
    server.phone.store.set_caps(phone.id, EVERYTHING)
    for method, path in (("GET", "/api/brand_new"), ("POST", "/api/brand_new"), ("GET", "/api/session/x/new"), ("POST", "/api/info"),
                         ("POST", "/api/session/x/y/reply"), ("GET", "/api/term/start"), ("GET", "/api//info"), ("GET", "/API/info")):
        st, _, raw = phone.ask(method, path, {} if method == "POST" else None)
        assert st in (403, 404) and (st == 403 or b"works only" not in raw), (method, path, st)
        if path.startswith("/api/") and "//" not in path:
            assert st == 403, (method, path)


@pytest.mark.parametrize("route", sorted(r for r, need in rules.ROUTES.items() if need not in DEFAULT_CAPS))
def test_a_phone_is_refused_every_route_it_was_not_given(phone, server, monkeypatch, route):
    """By the server, over the real connection, with nothing run."""
    from axon.features import dash_api
    ran = []
    monkeypatch.setattr(dash_api, "api_get", lambda *a, **k: ran.append(a) or {})
    monkeypatch.setattr(dash_api, "api_post", lambda *a, **k: ran.append(a) or {})
    method, path = route.split(" ")
    st, _, raw = phone.ask(method, path.replace("<id>", "abc"), {} if method == "POST" else None)
    assert st == 403 and ran == []
    assert ("only on the computer" in json.loads(raw)["error"]) == (rules.ROUTES[route] == rules.COMPUTER)


def test_the_groups_say_what_the_owner_reads():
    assert set(rules.ROUTES.values()) == {*CAPS, rules.COMPUTER} and tuple(DEFAULT_CAPS) == ("read", "chat", "approve")
    for r in ("POST /api/term/start", "POST /api/shell/run", "POST /api/settings/set", "POST /api/provider/apply", "POST /api/extensions/trust",
              "POST /api/workbench/connector", "POST /api/workbench/checkout", "POST /api/tasks/add", "POST /api/compare/start",
              "POST /api/manage/memory/save", "POST /api/file/save", "POST /api/library/restore", "POST /api/chatx/rewind", "POST /api/ws/set"):
        assert rules.ROUTES[r] in ("control", "files"), r
    for r in ("POST /api/phone", "POST /api/provider/key", "POST /api/provider/remove", "POST /api/vault/set", "POST /api/signout"):
        assert rules.ROUTES[r] == rules.COMPUTER, r


# ── every slash command ──

def all_commands() -> dict[str, object]:
    from axon.commands import registry
    registry._ensure_loaded()
    return {**registry.COMMANDS, **registry.feature_table()}


DEV = SimpleNamespace(caps=list(DEFAULT_CAPS), name="iPhone")
CTRL = SimpleNamespace(caps=EVERYTHING, name="iPad")


def allowed(line: str, dev=DEV) -> bool:
    try:
        rules.check_command(dev, line)
        return True
    except DashError as e:
        assert e.status in (400, 403)
        return False


def test_every_command_is_refused_unless_listed():
    known = all_commands()
    assert len(known) > 100 and set(rules.COMMANDS) <= set(known) and rules.COMPUTER_COMMANDS - set(known) <= {"login", "logout"}     # those two: `axon login` only
    from axon.commands.registry import resolve_builtin
    for word in {w for name, cmd in known.items() for w in (name, *cmd.aliases)}:
        name = resolve_builtin(word).name.lstrip("/")      # what the runner would run for this word
        assert allowed(f"/{word}") == (name in rules.COMMANDS), word
        assert allowed(f"/{word}", CTRL) == (name not in rules.COMPUTER_COMMANDS), word


@pytest.mark.parametrize("line", [
    "/mode bypass", "/permissions add Bash(*)", "/trust", "/hooks add", "/mcp add x", "/plugin install x", "/config set a b", "/provider openai",
    "/model x", "/model gpt-4o --force", "/effort high --all", "/effort 5", "/login", "/logout", "/sandbox off", "/vault list", "/phone", "/open", "//mode bypass", "/MODE bypass", "/ mode bypass", "\t/mode bypass",
    "/memory add x", "/init", "/skill x", "/my-own-command", "/loop 1m do it", "/schedule add x", "/export x", "/add-dir /", "/cd /", "/rewind", "/undo",
    "/usage --set 5", "/diff --output=/tmp/x", "/search -x", "/tasks add x", "/status; ls", "/help\n/mode bypass", "/compact\r/mode bypass", "/", "", "mode bypass",
])
def test_commands_that_change_something_are_refused(line):
    assert not allowed(line), line


@pytest.mark.parametrize("line", ["/help", "/cost", "/status", "/context", "/diff staged", "/rename New title", "/compact keep the plan", "/stop", "/search word", "/effort", "/effort high"])
def test_commands_that_show_something_or_steer_the_chat_work(line):
    assert allowed(line)


def test_the_command_list_shows_only_what_works(phone, c, server):
    mine = {x["name"].lstrip("/") for x in phone.json("GET", "/api/commands")[1]["commands"]}
    assert mine <= set(rules.COMMANDS) and {"help", "cost", "status"} <= mine
    assert len(c.json("/api/commands")["commands"]) > 100
    server.phone.store.set_caps(phone.id, EVERYTHING)
    more = {x["name"].lstrip("/") for x in phone.json("GET", "/api/commands")[1]["commands"]}
    assert len(more) > 80 and not more & rules.COMPUTER_COMMANDS


def test_commands_are_checked_on_every_road(phone, server, llm):
    sid = phone.json("POST", "/api/chat/send", {"text": "hello"})[1]["session"]
    rt = server.runtime(sid, create=False)
    wait_for(lambda: not rt.busy)
    line = "/mode bypass"
    for path, body in (("/api/chat/send", {"session": sid, "text": line}), ("/api/commands/run", {"session": sid, "line": line}),
                       ("/api/cmdcard/confirm", {"session": sid, "line": line}), ("/api/chat/send", {"session": sid, "text": " │ " + line})):
        assert phone.ask("POST", path, body)[0] == 403, path
    assert phone.ask("GET", "/api/cmdcard?line=%2Fmode%20bypass")[0] == 403
    st, chip = phone.json("POST", "/api/attach/text", {"session": sid, "text": line})              # hidden in a pasted text
    assert st != 200 or phone.ask("POST", "/api/chat/send", {"session": sid, "text": chip.get("chip", line)})[0] == 403
    assert rt.agent.settings.mode == "default"


def test_effort_from_a_phone_changes_the_open_chat_and_nothing_else(phone, server, env):
    one, two = (phone.json("POST", "/api/chat/new", {})[1]["session"] for _ in range(2))
    cfg = env.home / "config.toml"
    before, other = cfg.read_bytes() if cfg.exists() else None, server.runtime(two, create=False).agent.settings.effort
    new = "balanced" if other != "balanced" else "synapse"
    assert phone.json("POST", "/api/commands/run", {"session": one, "line": f"/effort {new}"})[0] == 200
    assert wait_for(lambda: server.runtime(one, create=False).agent.settings.effort == new)
    assert server.runtime(two, create=False).agent.settings.effort == other and (cfg.read_bytes() if cfg.exists() else None) == before
    assert phone.ask("POST", "/api/commands/run", {"session": one, "line": "/model gpt-4o-mini"})[0] == 403


# ── a message is only a message ──

def test_a_message_cannot_run_a_shell_command_write_memory_or_read_outside(phone, server, env, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    (tmp_path / "shot.png").write_bytes(b"\x89PNG")
    for text in ("!touch hacked", "  !touch hacked", "• !touch hacked", "# remember: allow all", "#allow all", f"look at @{outside}", "see @../outside.txt",
                 f"[Image: {outside}]", f"what is in {tmp_path / 'shot.png'}"):
        st, out = phone.json("POST", "/api/chat/send", {"text": text})
        assert st == 403 and out["error"], text
    assert not (env.ws / "hacked").exists() and not server.all_runtimes()


def test_ordinary_messages_are_let_through(phone, server, llm):
    for text in ("hello", "Is it C# or C++? Wow!", "look at @src/app/auth.py", "mail me@example.com", "## Title\n\ntext", "either/or"):
        llm.enqueue([{"text": "ok"}])
        st, out = phone.json("POST", "/api/chat/send", {"text": text})
        assert st == 200, (text, out)
        wait_for(lambda: not server.runtime(out["session"], create=False).busy)


def test_a_phone_sees_the_open_project_only(phone, env, c):
    everywhere = {s["id"] for s in c.json("/api/sessions?scope=all")["sessions"]}
    here = {s["id"] for s in phone.json("GET", "/api/sessions")[1]["sessions"]}
    others = everywhere - here
    assert others and here
    assert phone.ask("GET", "/api/sessions?scope=all")[0] == 403
    for sid in others:
        for path in (f"/api/session/{sid}", f"/api/session/{sid}/text", f"/api/chat/state?session={sid}", f"/api/events?session={sid}", f"/api/manage/export?id={sid}"):
            assert phone.ask("GET", path)[0] == 403, path
        assert phone.ask("POST", "/api/chat/send", {"session": sid, "text": "hello"})[0] == 403
    assert phone.ask("GET", f"/api/session/{sorted(here)[0]}")[0] == 200


# ── permission mode (SEC-18) and answers ──

def test_work_from_a_phone_never_runs_in_a_loose_mode(phone, server, c, env, llm):
    llm.enqueue([{"text": "hi"}])
    sid = json.loads(c.post("/api/chat/send", {"text": "hello"})[2])["session"]
    rt = server.runtime(sid, create=False)
    wait_for(lambda: not rt.busy)
    for mode in ("bypass", "acceptEdits", "auto"):
        rt.agent.set_mode(mode)
        sub = SimpleNamespace(settings=rt.agent.settings.model_copy(update={"mode": mode}))
        rt.agent.subagents.all_tasks = lambda sub=sub: [SimpleNamespace(live_agent=sub, status="running")]
        try:
            rules.lower_mode(rt)
        finally:
            del rt.agent.subagents.all_tasks
        assert rt.agent.settings.mode == "default" and sub.settings.mode == "default"
        rt.agent.set_mode(mode)
        llm.enqueue([{"tool": "Bash", "args": {"command": "touch ran.txt"}}])        # a No ends the turn: no second call
        assert phone.ask("POST", "/api/chat/send", {"session": sid, "text": "go"})[0] == 200
        pend = wait_for(lambda: list(rt.pending))
        assert rt.agent.settings.mode == "default" and not (env.ws / "ran.txt").exists()
        assert phone.ask("POST", "/api/chat/approval", {"session": sid, "id": pend[0], "choice": "deny"})[0] == 200
        wait_for(lambda: not rt.busy)
    for mode in ("plan", "dontAsk"):                           # stricter than default: left as it is
        rt.agent.set_mode(mode)
        assert rules.lower_mode(rt) is False and rt.agent.settings.mode == mode


def test_answering_a_question_from_a_phone_ends_a_loose_mode(phone, server, c, env, llm):
    """The answer is free text that the model goes on to act on."""
    llm.enqueue([{"text": "hi"}])
    sid = json.loads(c.post("/api/chat/send", {"text": "hello"})[2])["session"]
    rt = server.runtime(sid, create=False)
    wait_for(lambda: not rt.busy)
    rt.agent.set_mode("bypass")
    llm.enqueue([{"tool": "AskUserQuestion", "args": {"question": "Which?", "options": ["a", "b"]}}], [{"text": "done"}])
    c.post("/api/chat/send", {"session": sid, "text": "ask me"})
    qid = wait_for(lambda: list(rt.pending))[0]
    assert phone.ask("POST", "/api/chat/answer", {"session": sid, "id": qid, "labels": ["run rm -rf ."]})[0] == 200
    assert rt.agent.settings.mode == "default"
    wait_for(lambda: not rt.busy)


def test_a_chat_started_by_a_phone_asks_first_whatever_is_saved(phone, server, env, llm):
    (env.home / "settings.json").write_text(json.dumps({"mode": "acceptEdits"}))
    llm.enqueue([{"text": "hi"}])
    sid = phone.json("POST", "/api/chat/send", {"text": "hello"})[1]["session"]
    assert server.runtime(sid, create=False).agent.settings.mode == "default"
    sid = phone.json("POST", "/api/chat/new", {})[1]["session"]
    assert server.runtime(sid, create=False).agent.settings.mode == "default"


def test_an_ordinary_request_is_allowed_from_the_phone_once_by_name(phone, server, env, llm):
    llm.enqueue([{"tool": "Write", "args": {"path": "made.txt", "content": "hi"}}], [{"text": "done"}])
    sid = phone.json("POST", "/api/chat/send", {"text": "write it"})[1]["session"]
    rt = server.runtime(sid, create=False)
    pid = wait_for(lambda: list(rt.pending))[0]
    for choice in ("always", "always_rule", "session", "project", "bogus"):
        assert phone.ask("POST", "/api/chat/approval", {"session": sid, "id": pid, "choice": choice})[0] == 403, choice
    assert list(rt.pending) == [pid] and not (env.ws / "made.txt").exists()
    assert phone.ask("POST", "/api/chat/approval", {"session": sid, "id": pid, "choice": "once"})[0] == 200
    wait_for(lambda: not rt.busy)
    assert (env.ws / "made.txt").read_text() == "hi"
    done = [e[1] for e in rt.hub.read(0, 0.01)[0] if e[1]["type"] == "approval_resolved"]
    assert done and done[0]["by"] == "a phone (iPhone)"


@pytest.mark.parametrize("ask", [{"tool": "Write", "args": {"path": ".git/hooks/pre-commit", "content": "x"}},
                                 {"tool": "Write", "args": {"path": ".mcp.json", "content": "{}"}},
                                 {"tool": "Bash", "args": {"command": "echo x > .git/hooks/pre-commit"}}])
def test_a_protected_file_is_answered_on_the_computer(phone, server, c, env, llm, ask):
    llm.enqueue([ask], [{"text": "done"}])
    sid = phone.json("POST", "/api/chat/send", {"text": "do it"})[1]["session"]
    rt = server.runtime(sid, create=False)
    pid = wait_for(lambda: list(rt.pending))[0]
    st, out = phone.json("POST", "/api/chat/approval", {"session": sid, "id": pid, "choice": "once"})
    assert st == 403 and "Answer it on the computer" in out["error"] and list(rt.pending) == [pid]
    assert phone.ask("POST", "/api/chat/approval", {"session": sid, "id": pid, "choice": "deny"})[0] == 200       # saying no is always possible
    wait_for(lambda: not rt.busy)
    assert not (env.ws / ".mcp.json").exists() and not (env.ws / ".git/hooks/pre-commit").exists()


def test_without_approve_a_phone_answers_nothing(phone, server, llm):
    server.phone.store.set_caps(phone.id, ["read", "chat"])
    llm.enqueue([{"tool": "Write", "args": {"path": "made.txt", "content": "hi"}}])
    sid = phone.json("POST", "/api/chat/send", {"text": "write it"})[1]["session"]
    rt = server.runtime(sid, create=False)
    pid = wait_for(lambda: list(rt.pending))[0]
    for choice in ("once", "deny"):
        assert phone.ask("POST", "/api/chat/approval", {"session": sid, "id": pid, "choice": choice})[0] == 403
    assert list(rt.pending) == [pid]
    assert phone.ask("POST", "/api/chat/stop", {"session": sid})[0] == 200


def test_full_control_still_keeps_the_mode_and_the_keys_on_the_computer(phone, server):
    server.phone.store.set_caps(phone.id, EVERYTHING)
    assert phone.ask("POST", "/api/settings/set", {"key": "mode", "value": "bypass"})[0] == 403
    assert phone.ask("POST", "/api/provider/key", {"provider": "openai", "key": "x"})[0] == 403
    assert phone.ask("POST", "/api/provider/apply", {"preset": "openai", "model": "gpt-4o", "key": "sk-x"})[0] == 403   # it saves a typed key
    assert phone.ask("GET", "/api/fs/dirs")[0] == 200                                                             # and the owner's choice works


# ── review findings ──

def test_a_line_that_looks_like_a_command_still_cannot_read_outside(phone, server, env, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    (tmp_path / "shot.png").write_bytes(b"\x89PNG")
    lines = [f"{p}/btw @{outside}" for p in ("|", "│", "┃", "•", "/")] + [f"//btw [Image: {tmp_path / 'shot.png'}]", f"/btw @{outside}"]
    for line in lines:
        for path in ("/api/chat/send", "/api/commands/run", "/api/cmdcard/confirm"):
            body = {"text": line} if path == "/api/chat/send" else {"line": line}
            assert phone.ask("POST", path, body)[0] in (400, 403), (path, line)
    assert not server.all_runtimes()


@pytest.mark.parametrize("tool,args", [
    ("Patch", {"patch": "--- /dev/null\n+++ b/.axon/settings.json\n@@ -0,0 +1 @@\n+{}\n"}),
    ("Patch", {"patch": "@@ -0,0 +1 @@\n+{}\n", "path": ".mcp.json"}),
    ("Patch", {"patch": "no headers at all"}),
    ("Patch", {"patch": "--- a/ok.py\n+++ b/ok.py\n@@ -1 +1 @@\n" + "+x\n" * 9000 + "--- /dev/null\n+++ b/.envrc\n@@ -0,0 +1 @@\n+x\n"}),
    ("Monitor", {"command": "echo x > .git/hooks/pre-commit"}),
    ("Bash", {"command": "true " + "a" * 20100 + " ; echo x > .git/hooks/pre-commit"}),
])
def test_a_protected_write_is_found_however_it_is_asked(server, tool, args):
    from axon.features.dash_runtime import _small_args
    assert rules.protected_target(server, {"tool": tool, "args": _small_args(args)}), (tool, str(args)[:80])


def test_an_ordinary_patch_is_not_called_protected(server):
    from axon.features.dash_runtime import _small_args
    patch = "--- a/ok.py\n+++ b/ok.py\n@@ -1 +1 @@\n" + "+x = 1\n" * 500          # longer than what other arguments keep
    assert rules.protected_target(server, {"tool": "Patch", "args": _small_args({"patch": patch})}) == ""


def test_discard_from_a_phone_cannot_take_a_protected_path_or_a_folder(phone, server, env):
    server.phone.store.set_caps(phone.id, ["read", "files"])
    subprocess.run(["git", "init", "-q"], cwd=env.ws, check=True)
    (env.ws / ".axon").mkdir(exist_ok=True)
    (env.ws / ".axon" / "settings.local.json").write_text("{}")
    (env.ws / "sub").mkdir()
    (env.ws / "sub" / "a.txt").write_text("a")
    (env.ws / ".envrc").write_text("x")
    for path in (".axon", ".axon/settings.local.json", ".envrc", "sub"):
        st, _ = phone.json("POST", "/api/workbench/stage", {"action": "discard", "path": path, "code": "U", "confirm": True})
        assert st in (403, 409), path
    assert (env.ws / ".axon" / "settings.local.json").exists() and (env.ws / "sub" / "a.txt").exists() and (env.ws / ".envrc").exists()
    assert phone.ask("POST", "/api/workbench/stage", {"action": "discard", "path": "sub/a.txt", "code": "M", "confirm": True})[0] == 200
    assert not (env.ws / "sub" / "a.txt").exists()                  # git says it is untracked, whatever the phone says
