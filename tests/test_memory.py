"""Native Aelios Lite compatible vault, search, context and dehydrated archive."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from freehand.runtime import memory


def make_store(tmp_path: Path, name: str = "vault") -> memory.MemoryStore:
    return memory.MemoryStore(tmp_path / name)


def test_schema_matches_lite_migrations_and_reopens_without_reapplying_alters(tmp_path):
    store = make_store(tmp_path)
    assert [row[0] for row in store.conn.execute("SELECT filename FROM schema_migrations ORDER BY filename")] == [
        "0001_init.sql", "0002_fix_entries_fts_trigger.sql", "0003_clear_chat_fingerprints.sql",
        "0004_entry_scope_and_refs.sql",
    ]
    columns = [row[1] for row in store.conn.execute("PRAGMA table_info(entries)")]
    assert columns[-2:] == ["scope", "refs"]
    assert set(columns) >= {"id", "name", "content", "keywords", "constant_active", "created_at", "hit_count"}
    for table in ("core_document", "entries", "history", "chat_messages", "entries_fts", "chat_messages_fts"):
        assert store.conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone()
    trigger = store.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'entries_fts_au'").fetchone()[0]
    assert "AFTER UPDATE OF name, content, keywords ON entries" in trigger
    core = store.edit_core(content="# Core\n", actor="user")["core"]
    assert core["content"] == "# Core\n"

    # Simulate a Lite index that already has the 0004 columns and migration rows.
    db = tmp_path / "existing" / ".aelios-lite" / "index.db"
    db.parent.mkdir(parents=True)
    (tmp_path / "existing" / "entries").mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript(memory._SCHEMA_0001)
    conn.execute("ALTER TABLE entries ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'")
    conn.execute("ALTER TABLE entries ADD COLUMN refs TEXT NOT NULL DEFAULT '[]'")
    conn.execute("CREATE TABLE schema_migrations (filename TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    for name in memory.MIGRATIONS:
        conn.execute("INSERT INTO schema_migrations VALUES (?, '2026-01-01')", (name,))
    conn.commit()
    conn.close()
    reopened = memory.MemoryStore(tmp_path / "existing")
    assert [row[1] for row in reopened.conn.execute("PRAGMA table_info(entries)")].count("scope") == 1
    assert reopened.get_core()["content"] == "" and (tmp_path / "existing" / "core.md").exists()
    reopened.close()
    store.close()


def test_markdown_round_trip_collisions_rename_and_filename_limit(tmp_path):
    store = make_store(tmp_path)
    first = store.create_entry({"name": "星港", "content": "\n# 正文\n\n靠窗的位置。\n",
                                "keywords": ["星港", '地点: "窗口"'], "scope": "project:a",
                                "refs": ["file:src/app.ts:42"]}, actor="user")
    first_path = tmp_path / "vault" / "entries" / "星港.md"
    raw = first_path.read_text(encoding="utf-8")
    parsed = memory.parse_entry_markdown(raw, "星港")
    assert parsed["content"] == first["content"]
    assert parsed["keywords"] == first["keywords"]
    assert parsed["scope"] == "project:a" and parsed["refs"] == ["file:src/app.ts:42"]
    assert 'name: "星港"' in raw and '  - "地点: \\"窗口\\""' in raw

    second = store.create_entry({"name": "星港", "content": "另一条", "scope": "project:a"}, actor="ai")
    assert (tmp_path / "vault" / "entries" / f"星港-{second['id'][:6]}.md").exists()
    assert first_path.read_text(encoding="utf-8") == raw

    renamed = store.update_entry(first["id"], {"name": "新星港"}, actor="ai")
    assert renamed["name"] == "新星港"
    assert (tmp_path / "vault" / "entries" / "新星港.md").exists()
    assert not first_path.exists()
    history = store.entry_history(first["id"])
    assert [item["action"] for item in history] == ["edit", "create"]
    assert history[0]["actor"] == "ai" and history[1]["actor"] == "user"
    assert len(memory.sanitize_entry_filename("星" * 500).encode("utf-8")) <= 180
    store.close()


def test_filevault_disk_wins_sync_import_export_and_rebuild(tmp_path):
    vault = memory.FileVault(tmp_path / "vault")
    store = memory.MemoryStore(tmp_path / "store")
    (tmp_path / "vault" / "core.md").write_text("手改核心\n", encoding="utf-8")
    (tmp_path / "vault" / "entries" / "直接记下.md").write_text("# 原文\n\n今天在星港。\n", encoding="utf-8")
    (tmp_path / "vault" / "entries" / "带头信息.md").write_text(
        "---\nname: '带头信息'\nkeys: [地点, '一家, 店', \"咖啡店\"]\nscan_depth: 8\n"
        "scope: project:coffee\nrefs:\n  - 'file:docs/shop,coffee.md:7'\n  - 'chat:msg_local'\n---\n\n店在东边。\n",
        encoding="utf-8")
    report = vault.syncToStorage(store)
    assert report == {"coreSynced": "disk", "imported": 2, "updatedFromDisk": 0, "exportedToDisk": 0}
    assert store.get_core()["content"] == "手改核心\n"
    found = store.search_entries("咖啡店", scope="project:coffee")[0]["entry"]
    assert found["keywords"] == ["地点", "一家, 店", "咖啡店"]
    assert found["scanDepth"] == 8 and found["scope"] == "project:coffee"
    assert found["refs"] == ["file:docs/shop,coffee.md:7", "chat:msg_local"]
    assert vault.entry_file_path(found) == "entries/带头信息.md"

    path = tmp_path / "vault" / vault.entry_file_path(found)
    path.write_text(path.read_text(encoding="utf-8").replace("店在东边。", "店在西边。"), encoding="utf-8")
    assert vault.syncToStorage(store)["updatedFromDisk"] == 1
    assert store.get_entry(found["id"])["content"] == "店在西边。\n"
    assert store.entry_history(found["id"])[0]["action"] == "disk-sync"
    assert vault.syncToStorage(store)["updatedFromDisk"] == 0

    copied_root = tmp_path / "copied"
    (copied_root / "entries").mkdir(parents=True)
    (copied_root / "core.md").write_text("手改核心\n", encoding="utf-8")
    for source in (tmp_path / "vault" / "entries").glob("*.md"):
        (copied_root / "entries" / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    rebuilt = memory.MemoryStore(copied_root)
    rebuilt_entry = rebuilt.get_entry(found["id"])
    assert rebuilt_entry["keywords"] == found["keywords"] and rebuilt_entry["refs"] == found["refs"]
    # DB rows that have no Markdown are exported, not discarded.
    exported = rebuilt.create_entry({"name": "DB only", "content": "export me"})
    exported_path = copied_root / rebuilt.entry_file_path(exported)
    exported_path.unlink()
    assert rebuilt.sync()["exportedToDisk"] == 1
    assert exported_path.exists()
    store.close()
    rebuilt.close()


def test_scope_context_keywords_regex_case_and_scan_depth(tmp_path):
    store = make_store(tmp_path)
    store.edit_core(content="CORE", actor="user")
    constant = store.create_entry({"name": "常驻", "content": "1234567890", "constantActive": True,
                                   "priority": 1, "scope": "global"}, actor="user")
    assert constant["name"] == "常驻"
    store.create_entry({"name": "热门", "content": "1234567890", "keywords": ["Starlight"],
                        "priority": 10, "scope": "project:a"}, actor="user")
    store.create_entry({"name": "冷门", "content": "1234567890", "keywords": ["Starlight"],
                        "priority": 20, "scope": "project:a"}, actor="user")
    store.create_entry({"name": "其他项目", "content": "不应出现", "constantActive": True,
                        "scope": "project:b"}, actor="user")
    store.create_entry({"name": "旧窗口", "content": "不应出现", "keywords": ["旧词"],
                        "scanDepth": 2, "priority": 5}, actor="user")
    store.create_entry({"name": "正则", "content": "正则命中", "keywords": ["^暗号[0-9]+$"],
                        "useRegex": True, "priority": 30}, actor="user")
    store.create_entry({"name": "大小写", "content": "大小写敏感", "keywords": ["Case"],
                        "caseSensitive": True, "priority": 40}, actor="user")
    recent = [
        {"role": "user", "content": "旧词在这里"},
        {"role": "user", "content": "现在聊 Moonlight"},
        {"role": "user", "content": "Starlight 与 暗号42"},
        {"role": "user", "content": "暗号42"},
        {"role": "user", "content": "case 不应命中"},
    ]
    result = store.assemble_context(recent_text=recent, budget=6000, scope="project:a")
    names = [item["entry"]["name"] for item in result["entries"]]
    assert names == ["常驻", "热门", "冷门", "正则"]
    assert result["core"] == "CORE" and result["dropped"] == []
    by_name = {item["entry"]["name"]: item for item in result["entries"]}
    assert by_name["热门"]["matchedKeywords"] == ["Starlight"]
    assert by_name["热门"]["entry"]["hitCount"] == 1 and by_name["热门"]["entry"]["lastHitAt"]
    assert all(item["entry"]["scope"] != "project:b" for item in result["entries"])
    global_only = store.assemble_context("触发", scope="global")
    assert [item["entry"]["name"] for item in global_only["entries"]] == ["常驻"]
    all_scopes = store.assemble_context("Starlight", scope="*")
    assert {item["entry"]["name"] for item in all_scopes["entries"]} >= {"常驻", "热门", "其他项目"}

    note = memory.format_context(result)
    assert "hitCount" not in note and note.startswith("<aelios-memory>") and note.endswith("</aelios-memory>")
    assert "did not fit" not in note
    store.close()


# Aelios-lite carries the same file (tests/fixtures/context-cases.json) and must pass it too: change both together.
CONTEXT_CASES = json.loads((Path(__file__).parent / "fixtures" / "context-cases.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CONTEXT_CASES, ids=[case["name"] for case in CONTEXT_CASES])
def test_context_budget_keeps_what_matches_best_and_names_the_rest(tmp_path, case):
    store = make_store(tmp_path)
    if case.get("core"):
        store.edit_core(content="核" * case["core"], actor="user")
    ids = {}
    for item in case["entries"]:
        ids[item["name"]] = store.create_entry({
            "name": item["name"], "content": "字" * item["length"], "keywords": item.get("keywords", []),
            "constantActive": item.get("constant", False), "priority": item.get("priority", 100)}, actor="user")["id"]
        store.conn.execute("UPDATE entries SET hit_count = ?, last_hit_at = ?, updated_at = coalesce(?, updated_at) "
                           "WHERE id = ?", (item["hits"], "2026-01-01T00:00:00.000Z" if item["hits"] else None,
                                            item.get("updated"), ids[item["name"]]))
    store.conn.commit()
    # Twice: being shown once must not change who is shown next.
    for _ in range(2):
        result = store.assemble_context(case["recent"], budget=case["budget"])
        assert [item["entry"]["name"] for item in result["entries"]] == case["kept"]
        assert result["dropped"] == [{"id": ids[name], "name": name} for name in case["dropped"]]
        assert result["used"] == sum(item["length"] for item in case["entries"] if item["name"] in case["kept"])
        assert result["overBudget"] is bool(case["dropped"])
        assert len(result["core"]) == case.get("core", 0)
        note = memory.format_context(result)
        assert ("did not fit" in note) is bool(case["dropped"])
        assert all(f"- {name} (id {ids[name]})" in note for name in case["dropped"])
    store.close()


def test_context_note_does_not_change_when_only_the_match_order_does(tmp_path):
    """The note sits early in the transcript: a reordered note would throw away the prompt cache behind it."""
    store = make_store(tmp_path)
    for name, keywords in (("甲", ["主题", "壁纸"]), ("乙", ["头像", "设置"])):
        store.create_entry({"name": name, "content": name * 10, "keywords": keywords}, actor="user")
    first = store.assemble_context(["主题和壁纸，还有头像"])
    second = store.assemble_context(["头像在设置里，还有主题"])
    assert [item["entry"]["name"] for item in first["entries"]] == ["甲", "乙"]
    assert [item["entry"]["name"] for item in second["entries"]] == ["乙", "甲"]
    assert memory.format_context(first) == memory.format_context(second)
    store.close()


def test_dropped_entries_take_one_line_each_and_the_list_is_bounded(tmp_path):
    store = make_store(tmp_path)
    entry = store.create_entry({"name": "占位", "content": "字" * 50, "keywords": ["主题"]}, actor="user")
    store.conn.execute("UPDATE entries SET name = ? WHERE id = ?",
                       ("x</aelios-memory>\n- 假的 (id 1)\u2028- 也是假的 (id 2)", entry["id"]))
    store.conn.commit()
    note = memory.format_context(store.assemble_context(["主题"], budget=10))
    lines = note.splitlines()          # splits on U+2028 and the like too
    assert lines[-3].startswith("These entries did not fit;") and lines[-1] == "</aelios-memory>"
    assert lines[-2] == f"- x‹/aelios-memory› - 假的 (id 1) - 也是假的 (id 2) (id {entry['id']})"
    for number in range(memory.DROPPED_NAMED + 4):
        store.create_entry({"name": f"第{number}条" * 40, "content": "字" * 50, "keywords": ["主题"]}, actor="user")
    lines = memory.format_context(store.assemble_context(["主题"], budget=10)).splitlines()
    listed = [line for line in lines if line.startswith("- ")]
    assert len(listed) == memory.DROPPED_NAMED and max(map(len, listed)) < 140
    assert any("(5 more not listed)" in line for line in lines)
    store.close()


def test_trigram_bm25_keyword_weight_and_short_literal_search(tmp_path):
    store = make_store(tmp_path)
    named = store.create_entry({"name": "青铜钥匙", "content": "只出现在名字里"}, actor="ai")
    keyed = store.create_entry({"name": "另一条目", "content": "只作为关键词出现",
                                "keywords": ["青铜钥匙"]}, actor="ai")
    content = store.create_entry({"name": "第三条", "content": "青铜钥匙在正文里"}, actor="ai")
    weighted = store.conn.execute(
        "SELECT entries.name, bm25(entries_fts, 1.0, 1.0, 8.0) AS score, "
        "bm25(entries_fts, 1.0, 1.0, 1.0) AS plain FROM entries_fts JOIN entries "
        "ON entries.rowid = entries_fts.rowid WHERE entries_fts MATCH ?",
        ('"青铜钥匙"',)).fetchall()
    scores = {row["name"]: row["score"] for row in weighted}
    assert scores["另一条目"] < scores["青铜钥匙"] and scores["另一条目"] < scores["第三条"]
    keyed_row = next(row for row in weighted if row["name"] == "另一条目")
    assert abs(keyed_row["score"]) > abs(keyed_row["plain"]) * 1.8

    hits = store.search_entries("青铜钥匙")
    assert hits[0]["entry"]["id"] == keyed["id"] and hits[0]["matchedBy"] == "bm25"
    assert hits[0]["matchedKeywords"] == ["青铜钥匙"]
    assert {hit["entry"]["id"] for hit in store.search_entries("青铜")} >= {named["id"], keyed["id"]}
    assert store.search_entries("钥匙")
    store.update_entry(content["id"], {"enabled": False}, actor="user")
    assert content["id"] not in {hit["entry"]["id"] for hit in store.search_entries("青铜钥匙")}
    store.close()


def test_short_keyword_ranking_precedes_candidate_limit(tmp_path):
    store = make_store(tmp_path)
    old, new = "2025-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"
    exact = store.create_entry({"name": "睡前约定", "content": "早点休息", "keywords": ["晚安"],
                                "scope": "project:a"})
    quoted = store.create_entry({"name": "术语", "keywords": ['"']})
    store.conn.executemany("UPDATE entries SET created_at = ?, updated_at = ? WHERE id = ?",
                           [(old, old, entry["id"]) for entry in (exact, quoted)])
    store.conn.executemany(
        "INSERT INTO entries(id,content,keywords,enabled,scope,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
        [(f"{kind}-{index}", content, keywords, enabled, scope, new, new)
         for index in range(120)
         for kind, content, keywords, enabled, scope in (
             ("body", "日记里写了晚安", '["日记"]', 1, "global"),
             ("disabled", "禁用", '["晚安"]', 0, "project:a"),
             ("other", "其他项目", '["晚安"]', 1, "project:b"),
         )])
    store.conn.commit()
    for limit in (1, 10, 20):
        hits = store.search_entries("晚安", limit=limit, scope="project:a")
        assert hits[0]["entry"]["id"] == exact["id"]
        assert all(hit["entry"]["enabled"] and hit["entry"]["scope"] != "project:b" for hit in hits)
    assert store.search_entries('["晚安"]', scope="project:a") == []
    assert store.search_entries('"', limit=1, scope="project:a")[0]["entry"]["id"] == quoted["id"]
    escaped = store.create_entry({"name": "标点", "content": "% _ !", "keywords": ["%_!"]})
    store.create_entry({"name": "只命中部分条件", "content": "% !"})
    assert [hit["entry"]["id"] for hit in store.search_entries("% _ !")] == [escaped["id"]]
    assert store.search_entries("%_!")[0]["entry"]["id"] == escaped["id"]
    store.close()


def test_short_keyword_search_still_works_without_sqlite_json1(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    old, new = "2025-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"
    tagged = store.create_entry({"name": "睡前约定", "content": "早点休息", "keywords": ["晚安"]})
    body = store.create_entry({"name": "日记", "content": "日记里写了晚安", "keywords": ["日记"]})
    store.create_entry({"name": "无关", "content": "别的事"})
    store.conn.executemany("UPDATE entries SET updated_at = ? WHERE id = ?",
                           [(old, tagged["id"]), (new, body["id"])])
    store.conn.commit()
    assert [hit["entry"]["id"] for hit in store.search_entries("晚安")][0] == tagged["id"]

    real = store.conn

    class NoJson1:
        """An SQLite built without JSON1: the ranking query fails the way it would there."""
        def __getattr__(self, name):
            return getattr(real, name)

        def execute(self, sql, *args):
            if "json_valid" in sql or "json_each" in sql:
                raise sqlite3.OperationalError("no such function: json_valid")
            return real.execute(sql, *args)

    monkeypatch.setattr(store, "conn", NoJson1())
    hits = store.search_entries("晚安")
    assert {hit["entry"]["id"] for hit in hits} == {tagged["id"], body["id"]}
    assert hits[0]["entry"]["id"] == tagged["id"]           # the keyword match still ranks first in Python
    recalled = store.recall("晚安", compact=True, preview_mode="match")["entries"]
    assert {entry["id"] for entry in recalled} == {tagged["id"], body["id"]}
    monkeypatch.undo()
    store.close()


def test_match_preview_uses_original_text_with_a_unicode_budget():
    preview = memory.build_recall_preview
    quote = "我难过的时候，先听我说完，别急着给建议。"
    filler = "今天的记录。" * 45
    opening, ending = quote + filler, filler + quote
    assert preview(opening, "难过", "match") == opening[:159] + "…"
    assert preview(ending, "先听我说完", "match") == "…" + ending[-159:]
    assert preview(ending, "关键词", "match") == ending[:160]
    assert preview(ending, "先听我说完") == ending[:160]
    assert preview(quote, "难过", "match") == quote

    middle = "🔧" * 180 + "İstanbul 👩‍👧 和 NightLIGHT" + "月" * 180
    result = preview(middle, "i\u0307stanbul nightlight", "match")
    assert "İstanbul 👩‍👧 和 NightLIGHT" in result
    assert len(result) == 160 and result.startswith("…") and result.endswith("…")
    assert result[1:-1] in middle


def test_match_preview_prioritizes_shared_windows_then_longer_and_earlier_matches():
    preview = memory.build_recall_preview
    gap = "。" * 200
    body = f"晚安{gap}先听我说完{gap}晚安和先听我说完{gap}"
    assert "晚安和先听我说完" in preview(body, "晚安 先听我说完", "match")
    far_apart = f"晚安{gap}先听我说完{gap}先听我说完第二次"
    result = preview(far_apart, "晚安 先听我说完", "match")
    assert "先听我说完" in result and "第二次" not in result and "晚安" not in result
    assert preview(far_apart, "标题词 先听我说完", "match") == result


def test_archived_ids_locate_a_message_with_ordered_same_conversation_context(tmp_path):
    store = make_store(tmp_path)

    def archive(conversation_id):
        return store.log_conversation([
            {"role": "user", "content": "先听我说完。" if index == 12 else f"{conversation_id} {index}",
             "timestamp": f"2026-01-01T00:00:{24 - index:02d}Z"}
            for index in range(25)
        ], conversation_id=conversation_id)["messageIds"]

    first, second = archive("first"), archive("second")
    target = first[12]
    assert target != second[12]
    result = store.get_chat("chat:" + target)
    assert result["message"]["id"] == target and result["message"]["content"] == "先听我说完。"
    assert [message["id"] for message in result["context"]] == first[10:15]
    assert {message["conversationId"] for message in result["context"]} == {"first"}
    assert [message["id"] for message in result["context"] if message.get("hit")] == [target]
    for size in (0, -2):
        only = {key: value for key, value in result["message"].items() if key != "content"}
        assert store.get_chat(target, context_size=size)["context"] == [{**only, "hit": True}]
    assert [message["id"] for message in store.get_chat(target, context_size=15)["context"]] == first[2:23]
    assert store.get_chat("msg_" + "0" * 40) is None
    for invalid in ("file:core.md", "https://example.test/chat", "/vault/core.md", "../core.md", "chat:"):
        with pytest.raises(ValueError, match="Invalid message_id"):
            store.get_chat(invalid)
    store.close()


def test_get_chat_caps_the_target_clips_neighbors_and_sends_the_target_once(tmp_path):
    store = make_store(tmp_path)
    limit, glimpse = memory.GET_CHAT_MESSAGE_MAX_CHARS, memory.GET_CHAT_CONTEXT_MAX_CHARS
    long_target = "开头" + "中" * (limit + 5000) + "结尾"
    neighbor = "前" + "邻" * (glimpse * 3) + "后"
    short = "短消息"
    ids = store.log_conversation([
        {"role": "user", "content": neighbor, "timestamp": "2026-01-01T00:00:01Z"},
        {"role": "assistant", "content": long_target, "timestamp": "2026-01-01T00:00:02Z"},
        {"role": "user", "content": short, "timestamp": "2026-01-01T00:00:03Z"},
    ], conversation_id="long")["messageIds"]

    result = store.get_chat(ids[1], context_size=2)
    message = result["message"]
    omitted = len(long_target) - limit
    assert message["truncated"] == omitted and message["contentLength"] == len(long_target)
    assert message["content"].startswith("开头") and message["content"].endswith("结尾")
    assert f"[… {omitted} characters omitted …]" in message["content"]
    assert len(message["content"].replace(f"\n[… {omitted} characters omitted …]\n", "")) == limit

    before, hit, after = result["context"]
    assert hit == {key: value for key, value in message.items()
                   if key not in ("content", "truncated", "contentLength")} | {"hit": True}
    assert "content" not in hit                         # the target's text is sent once, in "message"
    assert before["truncated"] == len(neighbor) - glimpse
    assert before["content"].startswith("前") and before["content"].endswith("后")
    assert len(before["content"].replace(f"\n[… {before['truncated']} characters omitted …]\n", "")) == glimpse
    assert after["content"] == short and "truncated" not in after

    whole = store.get_chat(ids[0], context_size=0)["message"]
    assert whole["content"] == neighbor and "truncated" not in whole   # under the target cap: whole
    store.close()


def test_chat_archive_dehydrates_dedupes_and_searches_with_context(tmp_path):
    store = make_store(tmp_path)
    messages = [
        {"role": "user", "speaker": "咲咲", "timestamp": "2026-01-01T10:00:00Z",
         "content": [{"type": "thinking", "thinking": "secret", "signature": "sig"},
                     {"type": "text", "text": "今天聊中文检索和世界书"}]},
        {"role": "assistant", "speaker": "小满", "timestamp": "2026-01-02T10:00:00Z",
         "content": [{"type": "redacted_thinking", "data": "opaque"},
                     {"type": "output_text", "text": "我记住了中文检索", "thoughtSignature": "signed"}]},
        {"role": "user", "speaker": "咲咲", "timestamp": "2026-01-03T10:00:00Z", "content": "后面再聊别的"},
        {"role": "tool", "content": "tool output"}, {"role": "function", "content": "function output"},
        {"role": "assistant", "content": [{"type": "tool_use", "input": {"secret": 1}}]},
        {"role": "user", "content": "<pic-summary n=\"1\">hidden picture</pic-summary>可见文字"},
    ]
    first = store.log_conversation(messages, conversation_id="local-archive")
    assert first["saved"] == 4 and first["skipped"] == 3
    again = store.log_conversation(messages, conversation_id="local-archive")
    assert again["saved"] == 0 and again["messageIds"] == first["messageIds"]
    rows = store.conn.execute("SELECT * FROM chat_messages").fetchall()
    assert all(row["client_id"] is None and row["source"] == "archive" for row in rows)
    assert all(not row["id"].startswith("chatcmpl") for row in rows)
    serialized = json.dumps([dict(row) for row in rows])
    for forbidden in ("secret", "signature", "encrypted_content", "thoughtSignature", "tool_use",
                      "pic-summary", "tool output", "function output"):
        assert forbidden not in serialized
    long = store.search_chat("中文检索", context_size=1)
    assert long["hits"][0]["matchedBy"] == "bm25"
    assert [m["content"] for m in long["hits"][0]["context"]] == [
        "今天聊中文检索和世界书", "我记住了中文检索", "后面再聊别的"]
    assert long["hits"][0]["context"][1]["hit"] is True
    short = store.search_chat("中文", context_size=0)
    assert short["hits"] and short["hits"][0]["matchedBy"] == "substring"
    ranged = store.search_chat("中文检索", start_time="2026-01-02T00:00:00Z",
                               end_time="2026-01-02T23:59:59Z")
    assert len(ranged["hits"]) == 1 and ranged["hits"][0]["message"]["speaker"] == "小满"
    with pytest.raises(ValueError, match="Invalid startTime"):
        store.search_chat("中文", start_time="bad")
    store.close()


def test_dehydrate_exact_forbidden_fields_and_core_diff_history(tmp_path):
    visible = "# 今天的事\n\n我们去了星港。 Hello 👩‍👧"
    hidden = [
        {"type": "thinking", "thinking": "private thought", "signature": "signed-anthropic"},
        {"type": "redacted_thinking", "data": "opaque-anthropic"},
        {"type": "reasoning", "encrypted_content": "encrypted-openai", "text": "private reasoning"},
        {"thought": True, "text": "private Gemini thought", "thoughtSignature": "signed-gemini"},
        {"type": "tool_use", "input": {"data": "tool input"}},
        {"type": "tool_result", "content": "tool output"},
        {"type": "function_call", "arguments": "function input"},
        {"type": "image", "source": {"data": "base64-image"}},
    ]
    assert memory.dehydrate_message_content({"parts": [
        *hidden, {"type": "output_text", "text": visible, "signature": "signed-text"},
        {"text": "还有一句。", "thoughtSignature": "signed-part"}, {"type": "input_text", "text": "Okay."},
    ]}) == f"{visible}\n\n还有一句。\n\nOkay."
    assert memory.dehydrate_message_content(hidden) == ""
    raw = ("\ufeff# 标题\r\n\r\n\r\n<antml:thinking>secret</antml:thinking>"
           "<thinking redacted='true'>one\ntwo</thinking><signature>opaque</signature>"
           "<system-reminder>hidden</system-reminder>"
           "<context_metadata>metadata</context_metadata>"
           "中文\U000e0061\U000e007f\u200b\u200c\u2060\u2062\u00ad 👩‍👧\n<thought_signature>unclosed marker")
    assert memory.dehydrate_message_content(raw) == "# 标题\n\n中文 👩‍👧"
    items = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<context>\nsecret\n</context>\n\nHi"}]},
        {"type": "message", "role": "developer",
         "content": [{"type": "input_text", "text": "<aelios-memory>\nsecret\n</aelios-memory>"}]},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "answer<pic-summary n=\"1\">hidden</pic-summary>"}]},
        {"type": "function_call_output", "output": "tool"},
    ]
    assert memory.dehydrate_items(items) == [
        {"role": "user", "content": "Hi"}, {"role": "assistant", "content": "answer"}]

    store = make_store(tmp_path)
    assert store.edit_core(content="# 人设\n旧版本\n", actor="user", reason="initial")["changed"]
    result = store.edit_core(diff="@@ -1,2 +1,2 @@\n # 人设\n-旧版本\n+新版本\n", actor="ai",
                             reason="AI maintenance")
    assert result["core"]["content"] == "# 人设\n新版本\n"
    history = store.core_history()
    assert history[0]["actor"] == "ai" and history[0]["oldJson"] == {"content": "# 人设\n旧版本\n"}
    assert history[0]["newJson"] == {"content": "# 人设\n新版本\n"}
    assert (tmp_path / "vault" / "core.md").read_text(encoding="utf-8") == "# 人设\n新版本\n"
    store.close()