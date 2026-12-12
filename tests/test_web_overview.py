"""The Aelios overview and Workbench in a real browser: today's sessions, background jobs, handoffs shown without
their letter, memory, pictures and the context meter; no model APIs."""
from __future__ import annotations

import json
import subprocess

from freehand import server, session
from freehand.runtime import auth, jobs, media
import test_web_e2e as e2e
import test_workbench as wb
from test_dashboard import journal, png, spoken
from repl_driver import wait_until

chrome_page = e2e.chrome_page
client = wb.client


def start(page, client, sid):
    page.navigate(server.address(client.httpd, client.hub) + "#" + sid)
    page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.state) && Boolean(window.freehandOverview)")


def test_today_and_the_workbench_show_what_the_fork_adds_but_never_a_handoff_letter(client, chrome_page):
    sid = spoken(client)
    folder = session.sessions_dir() / sid
    config = json.loads((folder / "config.json").read_text())
    (folder / "config.json").write_text(json.dumps({**config, "context_window": 200_000}))
    letter = folder / "handoffs" / "handoff-1.md"
    letter.parent.mkdir(parents=True)
    letter.write_text("SECRET-LETTER-BODY\n", encoding="utf-8")
    journal(sid, {"kind": "handoff", "tokens_before": 158_000, "estimated_tokens_after": 44_000,
                  "reason": "threshold", "letter": str(letter)},
            {"kind": "memory_remember", "reason": "every", "status": "completed", "writes": 2})
    store = jobs.JobStore(auth.home())
    store.log_dir.mkdir(parents=True, exist_ok=True)
    log = store.log_dir / "server.log"
    log.write_text("hello from the job\n")
    sleeper = subprocess.Popen(["sleep", "60"], start_new_session=True)
    try:
        running = store.create_job(session_id=sid, command="npm run dev", cwd=str(client.hub.cwd), pid=sleeper.pid,
                                   pgid=sleeper.pid, start_identity=jobs.process_identity(sleeper.pid),
                                   timeout_s=60, log_path=log)
        done = subprocess.Popen(["true"])
        done.wait()
        failed = store.create_job(session_id=sid, command="pytest -q tests/test_media.py", cwd=str(client.hub.cwd),
                                  pid=done.pid, pgid=done.pid, start_identity=None, timeout_s=60)
        store.finish(failed["id"], 1)
        media.MediaStore(auth.home() / "media").put(png(4, 3), "reference.png")

        start(chrome_page, client, sid)
        chrome_page.wait_for("document.querySelector('#jobs-nav .badge').textContent === '1'")
        # in the conversation: a rule with the shares of the window, and nothing of the letter
        chrome_page.wait_for("Boolean(document.querySelector('#log .handoff-rule'))")
        rule = chrome_page.eval("document.querySelector('#log .handoff-rule').textContent")
        assert "79% → 22%" in rule and "automatically" in rule
        page_text = "document.documentElement.outerHTML"
        assert "handoff-1.md" not in chrome_page.eval(page_text) and "SECRET" not in chrome_page.eval(page_text)

        chrome_page.eval("document.getElementById('today').click()")
        chrome_page.wait_for("Boolean(document.querySelector('#overview .ov-stats'))")
        today = chrome_page.eval("document.getElementById('overview').textContent")
        assert "npm run dev" in today and "pytest -q tests/test_media.py" in today and "Needs you" in today
        assert "79% → 22%" in today and "2 saved" in today
        assert "SECRET" not in chrome_page.eval(page_text) and "handoff-1.md" not in chrome_page.eval(page_text)
        chrome_page.eval("document.querySelector('.ov-pics').scrollIntoView()")       # thumbnails load lazily
        chrome_page.wait_for("document.querySelector('.ov-pics img')?.naturalWidth === 4")
        assert chrome_page.eval("getComputedStyle(document.getElementById('log')).visibility") == "hidden"
        # leaving it: a session row in the sidebar
        chrome_page.eval("document.querySelector('#sessions .row').click()")
        chrome_page.wait_for("document.getElementById('overview').hidden")

        chrome_page.eval("document.getElementById('jobs-nav').click()")
        chrome_page.wait_for("document.querySelectorAll('#drawer .job').length === 2")
        job = f"document.querySelector('#drawer .job[data-id={json.dumps(running['id'])}]')"
        chrome_page.eval(f"{job}.querySelector('.log-toggle').click()")
        chrome_page.wait_for(f"{job}.querySelector('.job-log').textContent.includes('hello from the job')")
        chrome_page.eval(f"[...{job}.querySelectorAll('button')].find((b) => b.textContent === 'Stop').click()")
        wait_until(lambda: sleeper.poll() is not None, timeout=10)
        assert store.get(running["id"])["status"] in ("stopped", "unknown")

        chrome_page.eval("document.getElementById('pictures-nav').click()")
        chrome_page.wait_for("document.querySelector('#drawer .pic-grid img')?.naturalWidth === 4")
        assert "reference.png" in chrome_page.eval("document.querySelector('#drawer .pic-grid').textContent")
        # opened in the page from a blob: URL; /api/media needs the header a new window could not send
        chrome_page.eval("document.querySelector('#drawer .pic-grid button').click()")
        chrome_page.wait_for("document.querySelector('dialog.picture[open] .picture-stage img')?.naturalWidth === 4")
        assert chrome_page.eval("document.querySelector('dialog.picture[open] .picture-stage img').src") \
            .startswith("blob:")
        chrome_page.eval("document.querySelector('dialog.picture[open] .picture-close').click()")
        chrome_page.wait_for("!document.querySelector('dialog.picture[open]')")

        # the meter under the title: the share of the window, and the mark where the next handoff is due
        chrome_page.eval("setState({...view.state, context_tokens: 50000, context_window: 100000, handoff_at: 78000})")
        chrome_page.wait_for("!document.querySelector('#head .ctxbar').hidden")
        assert chrome_page.eval("document.querySelector('#head .ctxbar .words').textContent") \
            == "Context 50% · hands off at 78%"
        assert chrome_page.eval("document.querySelector('#head .ctxbar .mark').style.left") == "78%"
        chrome_page.eval("showEvent({type: 'memory_remember', writes: 2, reason: 'idle'})")
        assert chrome_page.eval("document.querySelector('#log .note.remembered').textContent") == "Saved 2 to memory"
        assert client.hub.controller(sid).agent.meta["model_calls"] == 0
        assert not chrome_page.exceptions
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
