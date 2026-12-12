// Aelios: what this fork adds, made visible. "Today" gathers the sessions, background jobs, handoffs, memory passes
// and pictures (/api/workbench/overview); the sidebar's Workbench opens jobs, memory and pictures beside the
// conversation; a meter under the title shows the context and where the next handoff is due. Everything here only
// reads, except stopping a job, which a person asks for by a click. A handoff letter's text is never shown.
"use strict";
(() => {
  const tr = (en, zh) => document.documentElement.lang === "zh-CN" ? zh || en : en;
  Object.assign(ICONS, {
    today: "M4 4h7v7H4zM13 4h7v4h-7zM13 10h7v10h-7zM4 13h7v7H4z",
    jobs: "M4 5h16v14H4zM8 10l2.5 2L8 14M13 14h3",
    memory: "M12 6c-2-1.5-5-1.5-7 0v12c2-1.5 5-1.5 7 0 2-1.5 5-1.5 7 0V6c-2-1.5-5-1.5-7 0zM12 6v12",
    picture: "M4 5h16v14H4zM4 16l4.5-4.5 3.5 3.5 2.5-2.5L20 18M15.5 9.5h.01",
  });
  const kilo = (n) => n >= 1000 ? `${Math.round(n / 1000)}k` : `${n || 0}`;
  const percent = (n, of) => of ? Math.round((n || 0) / of * 100) : null;
  const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const ago = (ts) => {
    const m = Math.round(Math.max(Date.now() / 1000 - ts, 0) / 60);
    return m < 1 ? tr("just now", "刚刚") : m < 60 ? tr(`${m} min ago`, `${m} 分钟前`)
      : m < 1440 ? tr(`${Math.round(m / 60)} h ago`, `${Math.round(m / 60)} 小时前`)
        : tr(`${Math.round(m / 1440)} d ago`, `${Math.round(m / 1440)} 天前`);
  };
  const lasted = (from, to) => {
    const t = Math.max(0, Math.round((to || Date.now() / 1000) - from));
    return t < 60 ? `${t}s` : t < 3600 ? `${Math.floor(t / 60)}m ${t % 60}s`
      : `${Math.floor(t / 3600)}h ${Math.floor(t / 60) % 60}m`;
  };
  const statusText = (s) => ({ running: tr("Running", "运行中"), stopping: tr("Stopping", "正在停止"),
    completed: tr("Done", "已完成"), failed: tr("Failed", "失败"), stopped: tr("Stopped", "已停止"),
    unknown: tr("Lost track", "状态未知") })[s] || s;
  const btn = (label, run, cls = "") => {
    const node = el("button", `btn ${cls}`.trim(), label);
    node.type = "button";
    node.addEventListener("click", async (event) => {
      event.stopPropagation();
      node.disabled = true;
      try { await run(); } catch (error) { toast(error.message); } finally { node.disabled = false; }
    });
    return node;
  };
  const card = (cls, title, more) => {
    const box = el("section", `ov-card ${cls}`.trim()), head = el("h2", "", title);
    if (more) {
      const link = el("button", "more", more[0]);
      link.type = "button";
      link.addEventListener("click", more[1]);
      head.append(link);
    }
    box.append(head);
    return box;
  };
  const go = (id) => { hide(); openSession(id); };

  // ---- the sidebar ----
  const nav = [["today", "today", () => show()], ["jobs-nav", "jobs", () => panel("jobs")],
    ["memory-nav", "memory", () => panel("memory")], ["pictures-nav", "picture", () => panel("pictures")]];
  for (const [id, glyph, run] of nav) {
    const node = $(id);
    node.prepend(icon(glyph));
    node.addEventListener("click", run);
  }
  function panel(key) {
    hide();
    window.freehandWorkbench?.open(key);
  }
  const badge = $("jobs-nav").querySelector(".badge");
  function drawBadge(items) {
    const running = items.filter((j) => j.status === "running").length;
    const failed = items.filter((j) => j.status === "failed" && j.ended > Date.now() / 1000 - 86400).length;
    badge.hidden = !running && !failed;
    badge.textContent = running ? String(running) : failed ? "!" : "";
    badge.className = running ? "badge live" : "badge bad";
    badge.title = running ? tr(`${running} running`, `${running} 个运行中`) : tr(`${failed} failed today`,
      `今天 ${failed} 个失败`);
  }
  let polling = null;
  async function poll() {
    clearTimeout(polling);
    if (!document.hidden) {
      try { drawBadge((await api("/api/workbench/jobs")).items || []); } catch { /* the next look tries again */ }
    }
    polling = setTimeout(poll, 8000);
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  poll();

  // ---- the context meter under the title ----
  const meter = el("div", "ctxbar"), track = el("span", "track"), fill = el("span", "fill"), mark = el("span", "mark");
  const words = el("span", "words");
  track.append(fill, mark);
  meter.append(track, words);
  meter.hidden = true;
  document.querySelector("#head .head-context").append(meter);
  function drawMeter() {
    const st = view.state, size = st?.context_window, used = st?.context_tokens;
    meter.hidden = !st || !size || !used;
    if (meter.hidden) return;
    const share = Math.min(100, used / size * 100);
    const at = st.handoff_at ? Math.min(100, st.handoff_at / size * 100) : null;
    fill.style.width = `${share}%`;
    mark.hidden = at === null;
    if (at !== null) mark.style.left = `${at}%`;
    meter.classList.toggle("near", at !== null && share >= at - 8);
    // in English: i18n.js puts it in Chinese, and again when the language changes
    words.textContent = at === null ? `Context ${Math.round(share)}% · ${kilo(used)} / ${kilo(size)}`
      : `Context ${Math.round(share)}% · hands off at ${Math.round(at)}%`;
    meter.title = tr(`${used.toLocaleString()} of ${size.toLocaleString()} tokens`,
      `${used.toLocaleString()} / ${size.toLocaleString()} tokens`);
  }
  addEventListener("freehand-state", drawMeter);

  // ---- Today ----
  const page = el("section");
  page.id = "overview";
  page.hidden = true;
  page.setAttribute("aria-label", "Today");
  page.tabIndex = -1;
  document.querySelector("main").append(page);
  let drawing = 0;
  async function show() {
    page.hidden = false;
    $("app").classList.add("overview-open");
    $("today").setAttribute("aria-current", "page");
    if (window.matchMedia("(max-width: 900px)").matches) $("app").classList.remove("nav");
    const run = ++drawing;
    if (!page.firstChild) page.append(el("p", "ov-empty", tr("Loading…", "加载中…")));
    try {
      const data = await api("/api/workbench/overview");
      if (run === drawing && !page.hidden) draw(data);
    } catch (error) {
      if (run === drawing) page.replaceChildren(el("p", "ov-empty", error.message));
    }
    page.focus({ preventScroll: true });
  }
  function hide() {
    if (page.hidden) return;
    page.hidden = true;
    drawing++;
    $("app").classList.remove("overview-open");
    $("today").removeAttribute("aria-current");
  }
  // anything else in the sidebar, or a session opened by its address, leaves Today
  $("side").addEventListener("click", (event) => {
    if (!event.target.closest("#today, #workbench-nav, #hide-side, .side-foot")) hide();
  }, true);
  addEventListener("popstate", hide);
  addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !page.hidden && !document.querySelector("dialog[open], .pop")) hide();
  });

  function draw(d) {
    const box = el("div", "ov");
    const head = el("div", "ov-head"), words = el("div");
    words.append(el("h1", "", tr("Today", "今天")), el("div", "date", new Date(d.now * 1000).toLocaleDateString(
      document.documentElement.lang === "zh-CN" ? "zh-CN" : undefined,
      { weekday: "long", month: "long", day: "numeric" })));
    head.append(words, btn(tr("New conversation", "新建会话"), () => { hide(); $("new").click(); }, "ink"));
    box.append(head);
    if (d.current) box.append(hero(d.current));
    box.append(stats(d));
    const grid = el("div", "ov-grid"), left = el("div", "ov-col"), right = el("div", "ov-col");
    if (d.jobs.failed.length) left.append(attention(d.jobs.failed));
    left.append(jobsCard(d.jobs), picturesCard(d.pictures));
    right.append(handoffsCard(d.handoffs), memoryCard(d.memory, d.remember));
    grid.append(left, right);
    box.append(grid);
    page.replaceChildren(box);
  }
  function hero(c) {
    const box = card("ov-hero", "");
    box.querySelector("h2").remove();
    const main = el("div"), eyebrow = el("div", "eyebrow");
    if (c.busy) eyebrow.append(el("span", "live"));
    eyebrow.append(el("span", "", c.busy ? tr("Working now", "正在工作") : tr("Last used", "最近使用")));
    if (c.project) eyebrow.append(el("span", "", `· ${c.project}`));
    if (c.model) eyebrow.append(el("span", "", `· ${c.model}`));
    main.append(eyebrow, el("div", "title", c.title || tr("Untitled", "未命名")));
    const size = c.context_window, share = percent(c.context_tokens, size), at = percent(c.handoff_at, size);
    if (size) {
      const bar = el("div", "meter"), fillBar = el("span", "fill");
      fillBar.style.width = `${Math.min(100, share)}%`;
      bar.append(fillBar);
      if (at !== null && c.handoff_at) {
        const line = el("span", "mark");
        line.style.left = `${Math.min(100, at)}%`;
        line.append(el("span", "", tr(`handoff ${at}%`, `交接 ${at}%`)));
        bar.append(line);
      }
      main.append(bar);
    }
    const legend = el("div", "legend");
    const item = (label, value) => { const s = el("span", "", label + " "); s.append(el("b", "", value)); return s; };
    if (size) legend.append(item(tr("Context", "上下文"), `${share}% · ${kilo(c.context_tokens)} / ${kilo(size)}`));
    if (c.handoff_at) legend.append(item(tr("Next handoff at", "下次交接"), kilo(c.handoff_at)));
    else legend.append(el("span", "", tr("Handoff is off", "交接未开启")));
    legend.append(item(tr("Steps", "步数"), String(c.steps || 0)));
    main.append(legend);
    const open = btn(tr("Open", "打开"), () => go(c.id));
    box.append(main, open);
    box.addEventListener("click", () => go(c.id));
    return box;
  }
  function stat(label, num, sub, run) {
    const box = el("section", "ov-card ov-stat");
    box.append(el("div", "label", label), el("div", "num", String(num)), el("div", "sub", sub));
    if (run) {
      box.classList.add("link");
      box.tabIndex = 0;
      box.setAttribute("role", "button");
      box.addEventListener("click", run);
      box.addEventListener("keydown", (event) => { if (event.key === "Enter") run(); });
    }
    return box;
  }
  function stats(d) {
    const row = el("div", "ov-stats"), c = d.jobs.counts;
    const jobSub = [c.failed && tr(`${c.failed} failed`, `${c.failed} 个失败`),
      c.completed && tr(`${c.completed} done`, `${c.completed} 个完成`)].filter(Boolean).join(" · ")
      || tr("nothing in the background", "后台没有任务");
    const last = d.handoffs.items.find((h) => h.ok);
    const mem = d.memory;
    row.append(
      stat(tr("Sessions today", "今天的会话"), d.sessions.today,
        d.sessions.latest ? tr(`latest ${ago(d.sessions.latest)}`, `最近 ${ago(d.sessions.latest)}`) : "—"),
      stat(tr("Running in the background", "后台运行中"), d.jobs.running, jobSub, () => panel("jobs")),
      stat(tr("Handoffs today", "今天的交接"), d.handoffs.today,
        last ? tr(`last ${ago(last.at)}`, `上次 ${ago(last.at)}`) : tr("none this week", "本周还没有")),
      stat(tr("Memory entries", "记忆条目"), mem.enabled ? mem.entries : "—",
        !mem.enabled ? tr("memory is off", "记忆未开启")
          : mem.auto_remember ? tr(`remembers every ${mem.remember_every} turns`, `每 ${mem.remember_every} 轮自动记一次`)
            : tr("remembers when asked", "手动 /remember"), () => panel("memory")));
    return row;
  }
  function jobRow(j, onStop) {
    const row = el("div", "ov-row go"), main = el("div", "main"), side = el("div", "side");
    main.append(el("code", "what", j.command),
      el("div", "sub", [j.title || j.session, ago(j.started)].filter(Boolean).join(" · ")));
    side.append(el("span", "", j.status === "running" ? lasted(j.started) : statusText(j.status)));
    if (j.status === "failed" && j.exit_code !== null) side.append(el("span", "", `exit ${j.exit_code}`));
    if (j.status === "running" && onStop) side.append(btn(tr("Stop", "停止"), onStop));
    row.append(el("span", `dot ${j.status}`), main, side);
    row.addEventListener("click", () => { jobsFocus = j.id; panel("jobs"); });
    return row;
  }
  const stopJob = async (j) => {
    await api("/api/workbench/job-stop", { id: j.id });
    toast(tr("Stopped", "已停止"));
  };
  function attention(failed) {
    const box = card("ov-attn", tr("Needs you", "需要你处理")), list = el("div", "ov-list");
    for (const j of failed) list.append(jobRow(j));
    box.append(list);
    return box;
  }
  function jobsCard(jobs) {
    const box = card("", tr("Background jobs", "后台任务"), [tr("All", "全部"), () => panel("jobs")]);
    const list = el("div", "ov-list");
    for (const j of jobs.items) list.append(jobRow(j, async () => { await stopJob(j); show(); }));
    if (!jobs.items.length) list.append(el("p", "ov-empty", tr(
      "Nothing has run in the background yet. A command the model starts with background on shows up here.",
      "还没有后台任务。模型用 background 启动的命令会出现在这里。")));
    box.append(list);
    return box;
  }
  function handoffsCard(handoffs) {
    const box = card("", tr("Handoffs", "交接记录")), list = el("div", "ov-list");
    for (const h of handoffs.items) {
      const row = el("div", "ov-row go"), main = el("div", "main"), side = el("div", "side");
      main.append(el("div", "what", h.title || tr("Untitled", "未命名")), el("div", "sub",
        `${clock(h.at)} · ${h.ok ? (h.manual ? tr("by hand", "手动") : tr("automatically", "自动"))
          : tr("skipped", "未完成")}`));
      if (h.ok) {
        const from = percent(h.before, h.window), to = percent(h.after, h.window);
        side.append(el("span", "", from !== null ? `${from}% → ${to}%` : `${kilo(h.before)} → ${kilo(h.after)}`));
      } else if (h.error) row.title = h.error;
      row.append(el("span", `dot ${h.ok ? "completed" : "failed"}`), main, side);
      row.addEventListener("click", () => go(h.session));
      list.append(row);
    }
    if (!handoffs.items.length) list.append(el("p", "ov-empty", tr(
      "No handoff this week. When a conversation nears its window, the model writes its next self a letter.",
      "本周还没有交接。会话接近上下文上限时，模型会给下一个自己写一封交接信。")));
    box.append(list);
    return box;
  }
  function memoryCard(mem, remember) {
    const box = card("ov-memory", tr("Automatic memory", "自动记忆"), [tr("Open the vault", "打开记忆库"),
      () => panel("memory")]);
    const facts = el("div", "facts");
    const fact = (value, label) => { const f = el("div", "fact"); f.append(el("b", "", value), el("span", "", label));
      return f; };
    facts.append(
      fact(mem.enabled ? String(mem.entries) : "—", tr("entries in the vault", "条记忆")),
      fact(String(remember.today), tr("passes today", "今天记了几次")),
      fact(mem.auto_remember ? tr(`every ${mem.remember_every}`, `每 ${mem.remember_every} 轮`) : tr("off", "关"),
        tr("turns between passes", "自动记忆间隔")),
      fact(mem.remember_idle_s ? `${Math.round(mem.remember_idle_s / 60)} min` : "—",
        tr("quiet before a pass", "空闲多久后记")));
    box.append(facts);
    const last = remember.last;
    box.append(el("div", "last", !last ? tr("No /remember pass yet.", "还没有 /remember 记录。")
      : last.ok ? tr(`Last pass ${ago(last.at)} in “${last.title || "untitled"}”: ${last.writes} saved`,
        `上次 ${ago(last.at)}，在「${last.title || "未命名"}」里存了 ${last.writes} 条`)
        : tr(`Last pass ${ago(last.at)} did not finish (${last.status})`, `上次 ${ago(last.at)} 没有完成（${last.status}）`)));
    return box;
  }
  function picturesCard(p) {
    const box = card("", tr("Pictures", "图片收件"), p.count ? [tr("All", "全部"), () => panel("pictures")] : null);
    if (!p.items.length) {
      box.append(el("p", "ov-empty", tr("No pictures yet. Paste or drop one into the composer.",
        "还没有图片。把图片粘贴或拖进输入框即可。")));
      return box;
    }
    box.append(thumbs(p.items.slice(0, 8), "ov-pics"));
    box.append(el("div", "ov-pics-note", tr(
      `${p.count} kept on this machine · the model gets a copy at most ${p.max_edge}px on its long edge`,
      `本机保存 ${p.count} 张 · 发给模型的副本长边不超过 ${p.max_edge}px`)));
    return box;
  }
  // /api/media needs the Authorization header, which <img src> and window.open cannot send: the picture is fetched
  // with it and shown from a blob: URL, revoked as soon as the picture is decoded or its preview closes.
  const pictureURL = async (key) => URL.createObjectURL(await fetchBlob(`/api/media/${encodeURIComponent(key)}`));
  const loadThumb = async (img, key) => {
    let url = "";
    try {
      url = await pictureURL(key);
    } catch {
      return;                                                    // the alt text stays, as for a missing picture
    }
    const free = () => URL.revokeObjectURL(url);
    img.addEventListener("load", free, { once: true });
    img.addEventListener("error", free, { once: true });
    img.src = url;
  };
  const waiting = new Set();
  const seen = "IntersectionObserver" in window ? new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      seen.unobserve(entry.target);
      waiting.delete(entry.target);
      void loadThumb(entry.target, entry.target.dataset.key);
    }
  }) : null;
  const watch = (img) => { waiting.add(img); seen.observe(img); };
  const forgetDetached = () => {
    // A redrawn overview drops its old thumbnails before they were seen; stop watching those.
    for (const old of waiting) if (!old.isConnected) { seen.unobserve(old); waiting.delete(old); }
  };
  const openPicture = async (pic) => {
    let url = "";
    try {
      url = await pictureURL(pic.key);
      // In the page, not window.open: the desktop shell refuses to open blob: windows.
      await showPicture(url, pic.name || pic.key);
    } catch (err) {
      notice(err.message);
    } finally {
      if (url) URL.revokeObjectURL(url);
    }
  };
  function thumbs(items, cls) {
    if (seen) forgetDetached();
    const grid = el("div", cls);
    for (const pic of items) {
      const b = el("button"), img = el("img");
      b.type = "button";
      img.dataset.key = pic.key;
      if (seen) watch(img); else void loadThumb(img, pic.key);   // thumbnails load lazily
      img.alt = pic.name || "";
      b.title = `${pic.name || pic.key} · ${pic.width}×${pic.height}`;
      b.append(img, el("span", "size", `${pic.width}×${pic.height}`));
      b.addEventListener("click", () => { void openPicture(pic); });
      if (cls === "pic-grid") {
        const fig = el("figure");
        fig.append(b, el("figcaption", "", pic.name || pic.key));
        grid.append(fig);
      } else grid.append(b);
    }
    return grid;
  }

  // ---- the panels beside the conversation ----
  let jobsFocus = null;
  async function jobsPanel(body, sid) {
    let only = false;
    const tabs = el("div", "wb-tabs"), list = el("div", "job-list");
    const tab = (label, value) => {
      const b = el("button", "btn", label);
      b.type = "button";
      b.addEventListener("click", () => { only = value; load(); });
      return b;
    };
    const all = tab(tr("Every session", "所有会话"), false), mine = tab(tr("This session", "当前会话"), true);
    tabs.append(all, mine);
    mine.hidden = !sid;
    body.replaceChildren(el("p", "lede", tr(
      "Commands the model started in the background. Stopping one ends its whole process group.",
      "模型放到后台运行的命令。停止会结束整个进程组。")), tabs, list);
    async function load() {
      all.classList.toggle("on", !only);
      mine.classList.toggle("on", only);
      const query = only && sid ? `?only=session&session=${encodeURIComponent(sid)}` : "";
      const items = (await api(`/api/workbench/jobs${query}`)).items || [];
      if (!only) drawBadge(items);
      list.replaceChildren(...items.map(job));
      if (!items.length) list.append(el("p", "ov-empty", tr("No background jobs.", "没有后台任务。")));
      const focused = jobsFocus && list.querySelector(`[data-id="${CSS.escape(jobsFocus)}"]`);
      jobsFocus = null;
      if (focused) { focused.querySelector(".log-toggle")?.click(); focused.scrollIntoView({ block: "nearest" }); }
    }
    function job(j) {
      const box = el("div", "job"), top = el("div", "job-top"), tools = el("div", "job-tools");
      box.dataset.id = j.id;
      top.append(el("span", `dot ${j.status}`), el("code", "", j.command), tools);
      const meta = el("div", "job-meta");
      meta.append(el("span", "", statusText(j.status)));
      if (j.status === "running" || j.ended) meta.append(el("span", "", lasted(j.started, j.ended)));
      if (j.exit_code !== null && j.exit_code !== undefined) meta.append(el("span", "", `exit ${j.exit_code}`));
      if (j.title) meta.append(el("span", "", j.title));
      meta.append(el("span", "", j.id));
      const log = el("pre", "job-log");
      log.hidden = true;
      const toggle = btn(tr("Output", "输出"), async () => {
        if (!log.hidden) { log.hidden = true; return; }
        const data = await api(`/api/workbench/job-log?id=${encodeURIComponent(j.id)}`);
        log.textContent = (data.cut ? tr("… earlier output left out\n", "…… 更早的输出已省略\n") : "")
          + (data.text || tr("(no output yet)", "（还没有输出）"));
        log.hidden = false;
        log.scrollTop = log.scrollHeight;
      }, "log-toggle");
      tools.append(toggle);
      if (j.status === "running") tools.append(btn(tr("Stop", "停止"), async () => { await stopJob(j); load(); }));
      if (j.session) {
        const open = btn(tr("Session", "会话"), () => go(j.session));
        tools.append(open);
      }
      box.append(top, meta, log);
      return box;
    }
    await load();
  }
  async function picturesPanel(body) {
    const data = await api("/api/workbench/pictures");
    body.replaceChildren(el("p", "lede", tr(
      `Pictures you pasted or dropped in. The originals stay on this machine; a model only ever got a copy at most `
        + `${data.max_edge}px on its long edge.`,
      `你粘贴或拖进来的图片。原图只留在本机；模型拿到的只是长边不超过 ${data.max_edge}px 的副本。`)));
    if (!data.items.length) { body.append(el("p", "ov-empty", tr("No pictures yet.", "还没有图片。"))); return; }
    body.append(thumbs(data.items, "pic-grid"));
    if (data.count > data.items.length) body.append(el("p", "fine-print", tr(
      `The newest ${data.items.length} of ${data.count}.`, `显示最新的 ${data.items.length} 张，共 ${data.count} 张。`)));
  }
  window.freehandWorkbench?.register("jobs", "Background jobs", "后台任务", jobsPanel);
  window.freehandWorkbench?.register("pictures", "Pictures", "图片", picturesPanel);
  window.freehandOverview = { show, hide };
})();
