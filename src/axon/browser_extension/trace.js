/* Axon turn trace for the side panel: renders SSE events as a step timeline.
   window.AxonTrace.create(container, { renderMarkdown(el, text) }) -> { onEvent, finish, reset, scrollHint } */
(function () {
  "use strict";
  var PREVIEW_LINES = 6, MAX_CHARS = 4000;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = String(text);
    return e;
  }
  function str(v) { return v == null ? "" : typeof v === "string" ? v : (function () { try { return JSON.stringify(v); } catch (e) { return String(v); } })(); }
  function trim(s, n) { s = String(s == null ? "" : s).replace(/\s+/g, " ").trim(); return s.length > n ? s.slice(0, n - 1) + "…" : s; }
  function num(v) { v = Number(v); return isFinite(v) ? v : 0; }
  function fmtTok(n) { n = num(n); return n >= 10000 ? (n / 1000).toFixed(0) + "k" : n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(Math.round(n)); }
  function fmtDur(s) { s = num(s); return s < 1 ? Math.round(s * 1000) + "ms" : s < 60 ? s.toFixed(1) + "s" : Math.floor(s / 60) + "m" + Math.round(s % 60) + "s"; }
  function plural(n, w) { return n + " " + w + (n === 1 ? "" : "s"); }

  function summarize(name, input) {
    input = input && typeof input === "object" ? input : {};
    var n = String(name || "");
    if (n === "BrowserFill") {
      var f = input.fields || input.values || input.items;
      var c = Array.isArray(f) ? f.length : f && typeof f === "object" ? Object.keys(f).length : (input.ref ? 1 : 0);
      return plural(c, "field");
    }
    if (n === "BrowserClick") return trim((input.right ? "right-click " : input.double ? "double-click " : "") + (input.text ? "“" + input.text + "”" : input.ref || ""), 80);
    if (n === "BrowserAct") return trim([input.action === "click_at" ? "click at " + input.x + ", " + input.y : String(input.action || "").replace("_", " "), input.direction || input.key || input.text || input.ref || ""].join(" "), 80);
    if (n === "BrowserNavigate") return trim(input.url || "", 80);
    if (n === "BrowserRead") return trim(input.mode || "", 80);
    var keys = Object.keys(input);
    for (var i = 0; i < keys.length; i++) if (typeof input[keys[i]] === "string" && input[keys[i]]) return trim(input[keys[i]], 80);
    return "";
  }

  function cleanContent(c) {
    var s;
    if (Array.isArray(c)) {
      s = c.map(function (b) {
        if (b && typeof b === "object") {
          if (b.type === "image" || b.source) return "[image omitted]";
          if (typeof b.text === "string") return b.text;
        }
        return str(b);
      }).join("\n");
    } else s = str(c);
    s = s.replace(/<\/?page-text \w+>\n?/g, "")          // the marks around page text are for the model
         .replace(/data:[a-z]+\/[a-z0-9.+-]+;base64,[A-Za-z0-9+\/=]+/gi, "[image omitted]")
         .replace(/[A-Za-z0-9+\/=]{400,}/g, "[binary omitted]");
    if (s.length > MAX_CHARS) s = s.slice(0, MAX_CHARS) + "\n… (" + (s.length - MAX_CHARS) + " more chars)";
    return s;
  }

  function create(container, opts) {
    opts = opts || {};
    var root = el("div", "ax-trace");
    container.appendChild(root);
    var S, raf = 0;

    function fresh() {
      S = { step: null, bubble: null, bubbleText: "", think: null, thinkText: "", tools: {}, order: [], timing: {}, steps: 0, done: false, dirty: false };
    }
    fresh();

    function hint() { try { if (api.scrollHint) api.scrollHint(); } catch (e) {} }
    function add(node) { root.appendChild(node); return node; }
    function note(text, cls) { var n = add(el("div", "ax-note" + (cls ? " " + cls : ""), text)); hint(); return n; }

    function paintBubble() {
      raf = 0;
      if (S.bubble && S.dirty) {
        S.dirty = false;
        try { if (opts.renderMarkdown) opts.renderMarkdown(S.bubble, S.bubbleText); else S.bubble.textContent = S.bubbleText; }
        catch (e) { S.bubble.textContent = S.bubbleText; }
        hint();
      }
    }
    function flushBubble() { if (raf) { cancelAnimationFrame(raf); } paintBubble(); }
    function closeBubble() { flushBubble(); S.bubble = null; S.bubbleText = ""; }
    function closeThink() { S.think = null; S.thinkText = ""; }

    function onText(d) {
      var t = str(d.text); if (!t) return;
      closeThink();
      if (!S.bubble) { S.bubble = add(el("div", "ax-answer")); S.bubbleText = ""; }
      S.bubbleText += t; S.dirty = true; S.bubble.axText = S.bubbleText;
      if (!raf) raf = requestAnimationFrame(paintBubble);
    }
    function onThink(d, kind) {
      var t = str(d.text); if (!t) return;
      closeBubble();
      if (!S.think) {
        var det = add(el("details", "ax-think"));
        det.appendChild(el("summary", null, "Thinking"));
        S.think = det.appendChild(el("div", "ax-think-body")); S.thinkText = "";
      }
      S.thinkText += (kind === "rationale" && S.thinkText ? "\n" : "") + t;
      S.think.textContent = S.thinkText; hint();
    }

    function resultBlock(card, content, isErr) {
      var text = cleanContent(content);
      var lines = text.split("\n");
      var det = el("details", "ax-res" + (isErr ? " ax-res-err" : ""));
      if (isErr) det.open = true;
      det.appendChild(el("summary", null, isErr ? "error" : lines.length > 1 ? "result · " + lines.length + " lines" : "result"));
      var pre = det.appendChild(el("pre", "ax-pre"));
      var more = lines.length > PREVIEW_LINES;
      pre.textContent = more ? lines.slice(0, PREVIEW_LINES).join("\n") : text;
      if (more) {
        var b = det.appendChild(el("button", "ax-more", "show " + (lines.length - PREVIEW_LINES) + " more lines"));
        b.type = "button"; var open = false;
        b.addEventListener("click", function () {
          open = !open;
          pre.textContent = open ? text : lines.slice(0, PREVIEW_LINES).join("\n");
          b.textContent = open ? "show less" : "show " + (lines.length - PREVIEW_LINES) + " more lines";
        });
      }
      card.root.appendChild(det);
    }

    function makeCard(id, name, input, server) {
      var r = el("div", "ax-tool ax-run");
      var head = r.appendChild(el("div", "ax-tool-head"));
      // mcp__gmail__send_message is "gmail: send_message", as in the permission card
      head.appendChild(el("span", "ax-tool-name", (server ? server + ": " : "") + String(name || "tool").replace(/^mcp__.+?__/, "")));
      var sum = head.appendChild(el("span", "ax-tool-sum", summarize(name, input)));
      sum.title = sum.textContent;
      var st = head.appendChild(el("span", "ax-status"));
      st.appendChild(el("span", "ax-spin"));
      add(r);
      var card = { root: r, status: st, done: false, name: name };
      if (id != null) S.tools[id] = card;
      S.order.push(card);
      return card;
    }

    function finishCard(card, d, id) {
      var isErr = !!d.is_error;
      card.done = true;
      card.root.className = "ax-tool " + (isErr ? "ax-err" : "ax-ok");
      var ms = d.duration_ms != null ? num(d.duration_ms) : S.timing[id] != null ? S.timing[id] * 1000 : null;
      card.dur = ms;
      card.status.textContent = (isErr ? "✗" : "✓") + (ms != null ? " " + fmtDur(ms / 1000) : "");
      card.status.setAttribute("aria-label", isErr ? "failed" : "done");
      var c = d.content;
      if (c != null && (!Array.isArray(c) ? str(c) !== "" : c.length)) resultBlock(card, c, isErr);
    }

    function onToolResult(d) {
      var id = d.tool_use_id != null ? d.tool_use_id : d.id;
      var card = S.tools[id];
      if (!card) {
        for (var i = 0; i < S.order.length; i++) if (!S.order[i].done && S.order[i].name === d.name) { card = S.order[i]; break; }
      }
      if (!card) card = makeCard(id, d.name, {}, d.server);
      if (card.done) return;
      finishCard(card, d, id);
    }

    function usageLine(u) {
      if (!u) return "";
      var s = fmtTok(u.input_tokens) + " in / " + fmtTok(u.output_tokens) + " out";
      if (num(u.cache_read_tokens)) s += " · " + fmtTok(u.cache_read_tokens) + " cached";
      return s;
    }

    function onEvent(type, d) {
      try {
        d = d && typeof d === "object" ? d : {};
        switch (type) {
          case "system": case "init":
            if (d.model) note("session · " + d.model); break;
          case "llm_call_start":
            closeBubble(); closeThink(); S.steps++;
            S.step = add(el("div", "ax-step", "Step " + (d.iteration != null ? d.iteration : S.steps) + (d.model ? " · " + d.model : "")));
            if (d.tokens_in) S.step.title = "about " + fmtTok(d.tokens_in) + " tokens sent";
            if (d.fed_back && (Array.isArray(d.fed_back) ? d.fed_back.length : true)) {
              var fb = Array.isArray(d.fed_back) ? d.fed_back.map(function (x) { return typeof x === "string" ? x : (x && x.name) || ""; }).filter(Boolean).join(", ") : str(d.fed_back);
              if (fb) S.step.title += (S.step.title ? "\n" : "") + "it saw the result of " + trim(fb, 60);
            }
            hint(); break;
          case "text_delta": onText(d); break;
          case "thinking_delta": onThink(d, "thinking"); break;
          case "tool_rationale": onThink(d, "rationale"); break;
          case "tool_batch": case "tool_batch_start":
            closeBubble(); closeThink();
            if (num(d.count) > 1) note("running " + d.count + " tools in parallel" + (Array.isArray(d.tools) ? ": " + d.tools.map(function (t) { return t.name; }).join(", ") : "")); break;
          case "tool_use":
            closeBubble(); closeThink();
            makeCard(d.id, d.name, d.input, d.server); hint(); break;
          case "tool_result": onToolResult(d); hint(); break;
          case "tool_timing":
            if (d.id != null) {
              S.timing[d.id] = num(d.duration_s);
              var c = S.tools[d.id];
              if (c && c.done && c.dur == null) c.status.textContent += " " + fmtDur(d.duration_s);
            } break;
          case "permission":
            var o = d.outcome || "";
            if (o === "allow") break;            // nothing was asked: the step itself is enough
            var how = d.rule ? "rule " + d.rule : d.source ? d.source : "";
            if (d.approval && d.approval !== "deny" && o === "ask") o = "allowed by you";
            note((o === "deny" ? "denied" : o) + (d.tool ? " " + d.tool : "") + (how ? ": " + trim(how, 60) : "") +
              (o === "deny" && d.reason ? " — " + trim(d.reason, 80) : ""), o === "deny" ? "ax-note-bad" : ""); break;
          case "hook":
            note("hook " + (d.event || "") + (d.tool_name ? " " + d.tool_name : "") + (d.blocked ? " blocked" : " ran " + num(d.ran)) +
              (d.message ? ": " + trim(d.message, 80) : ""), d.blocked ? "ax-note-bad" : ""); break;
          case "llm_call_end":
            closeBubble();
            if (S.step) {
              var bits = [];
              if (d.usage) S.step.title += (S.step.title ? "\n" : "") + usageLine(d.usage) + " tokens";
              if (num(d.duration_s)) bits.push(fmtDur(d.duration_s));
              if (d.outcome && d.outcome !== "ok") { bits.push(d.outcome); if (d.error) S.step.title += "\n" + trim(d.error, 200); }
              if (bits.length) S.step.appendChild(el("span", "ax-step-sub", " · " + bits.join(" · ")));
            } break;
          case "retry":
            note("retry " + (d.attempt != null ? d.attempt + (d.max_attempts ? "/" + d.max_attempts : "") + " " : "") + "in " +
              (num(d.delay_s) % 1 ? num(d.delay_s).toFixed(1) : num(d.delay_s)) + "s" + (d.error ? " — " + trim(d.error, 80) : ""), "ax-note-warn"); break;
          case "compaction":
            if (d.phase === "start") note("compacting context…");
            else if (d.phase) note("compaction " + d.phase);
            else note("context compacted" + (d.tokens_before ? " (" + fmtTok(d.tokens_before) + " → " + fmtTok(d.tokens_after) + " tokens)" : "")); break;
          case "subagent":
            note("subagent " + (d.phase || "") + (d.agent_type ? " " + d.agent_type : "") + (d.title ? ": " + trim(d.title, 60) : "") +
              (d.phase === "end" ? " · " + (d.status || "done") + (d.duration_s ? " " + fmtDur(d.duration_s) : "") : "") +
              (d.detail ? " — " + trim(d.detail, 80) : ""), d.status === "error" ? "ax-note-bad" : ""); break;
          case "budget":
            note("budget " + (d.action || "") + (d.scope ? " (" + d.scope + ")" : "") + (d.message ? ": " + trim(d.message, 100) : ""),
              d.action === "stop" || d.action === "paused" ? "ax-note-bad" : "ax-note-warn"); break;
          case "result": result(d); break;
          default: break;
        }
      } catch (e) { try { if (window.console) console.warn("AxonTrace", type, e); } catch (_) {} }
    }

    function result(d) {
      closeBubble(); closeThink();
      // Answer text that never streamed (e.g. replayed turn): show it once.
      if (!root.querySelector(".ax-answer") && d.result && !d.is_error) { onText({ text: d.result }); closeBubble(); }
      // Anything still spinning will not finish now.
      S.order.forEach(function (c) { if (!c.done) { c.root.className = "ax-tool ax-stop"; c.status.textContent = "–"; } });
      var u = d.usage || {};
      var parts = ["Done in " + fmtDur(d.duration_s)];
      if (d.iterations != null) parts.push(plural(num(d.iterations), "step"));
      if (d.tool_calls != null) parts.push(plural(num(d.tool_calls), "tool call"));
      if (d.is_error) parts[0] = "Stopped after " + fmtDur(d.duration_s) + (d.stop_reason === "interrupted" ? " by you" : "");
      var foot = add(el("div", "ax-foot", parts.join(" · ")));
      if (d.usage) foot.title = usageLine(u) + " tokens";
      if (d.is_error && d.stop_reason !== "interrupted") {
        var why = plainError(str(d.error) || str(d.result) || d.stop_reason), box = add(el("div", "ax-error", why.text));
        box.setAttribute("role", "alert");
        if (why.said) { var more = box.appendChild(el("details", "ax-said")); more.appendChild(el("summary", null, "What it said")); more.appendChild(el("div", null, why.said)); }
      }
      S.done = true; hint();
    }

    // One line of the service worker: what a command does in the page. It belongs to the tool call that runs, and says it
    // better than the name of the tool. Returns the element that a picture of it comes after.
    var lines = {};
    function step(key, text, title) {
      var bad = /^✗/.test(text), words = text.replace(/^[✓✗] /, "");
      var at = lines[key];
      if (!at) {
        var card = null;
        for (var i = S.order.length - 1; i >= 0 && !card; i--) if (!S.order[i].done && /^Browser/.test(S.order[i].name)) card = S.order[i];
        if (!card) at = { el: note(words), root: null };
        else if (!card.told) { card.told = true; at = { el: card.root.querySelector(".ax-tool-sum"), root: card.root }; }
        else at = { el: card.root.appendChild(el("div", "ax-note")), root: card.root };
        lines[key] = at;
      }
      if (!bad || !at.root) at.el.textContent = words;         // an error stands in the result of the card already
      at.el.title = title || "";
      hint();
      return at.root || at.el;
    }

    var api = {
      onEvent: onEvent,
      step: step,
      finish: function () {
        try {
          closeBubble();
          S.order.forEach(function (c) { if (!c.done) { c.root.className = "ax-tool ax-stop"; c.status.textContent = "–"; } });
        } catch (e) {}
      },
      reset: function () {
        if (raf) { cancelAnimationFrame(raf); raf = 0; }
        while (root.firstChild) root.removeChild(root.firstChild);
        fresh();
      },
      scrollHint: null
    };
    return api;
  }

  window.AxonTrace = { create: create };
})();
