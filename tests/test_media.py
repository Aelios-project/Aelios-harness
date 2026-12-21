"""Image intake, pic-summary streaming, one-time folding, and provider tool image shapes."""
from __future__ import annotations

import base64
import json
import shutil
import struct
import sys
import zlib

import pytest

from fake_providers import FakeChat
from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
from freehand.runtime import media
from freehand.runtime import memory
from freehand.runtime import providers


def chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)


def png_bytes(width: int, height: int, color: tuple[int, int, int] = (220, 40, 40)) -> bytes:
    """A real RGB PNG made with the standard library, so sips has something to read."""
    header = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    row = b"\x00" + bytes(color) * width
    body = b"".join(row for _ in range(height))
    return header + chunk(b"IDAT", zlib.compress(body, 6)) + chunk(b"IEND", b"")


def png_header(width: int, height: int, filler: int = 0) -> bytes:
    return (b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
            + b"\x00\x00\x00\x00" + b"\x00" * filler)


def data_of(part: dict) -> bytes:
    return base64.b64decode(part["image_url"].split(",", 1)[1])


def test_magic_sniffing_ignores_extensions_and_parses_dimensions(tmp_path):
    html = tmp_path / "error.png"
    html.write_text("<html>upstream error</html>")
    assert media.image_mime(html.read_bytes()) == ""
    assert media.image_dimensions(png_header(2000, 1000)) == (2000, 1000)
    assert media.image_mime(b"\xff\xd8\xff\xe0" + b"\x00" * 20) == "image/jpeg"
    assert media.image_mime(b"GIF89a" + b"\x00" * 20) == "image/gif"

    jpeg = (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            b"\xff\xc0\x00\x11\x08\x04\x00\x05\x00\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00")
    assert media.image_dimensions(jpeg) == (1280, 1024)

    vp8x = b"RIFF" + struct.pack("<I", 22) + b"WEBP" + b"VP8X" + struct.pack("<I", 10) + b"\x00" * 4
    vp8x += (1599).to_bytes(3, "little") + (899).to_bytes(3, "little")
    assert media.image_dimensions(vp8x) == (1600, 900)


def test_media_store_keys_are_stable_and_originals_are_preserved(tmp_path):
    store = media.MediaStore(tmp_path / "media")
    original = png_bytes(40, 20)
    first = store.prepare(original, name="first.png")
    second = store.prepare(original, name="renamed.png")
    assert first.key == second.key == media.key_for(original)
    assert len(first.key) == 32 and all(c in "0123456789abcdef" for c in first.key)
    assert first.original_path.read_bytes() == original
    assert first.metadata_path.is_file()
    assert len(list(store.root.glob(f"{first.key}.*"))) == 2
    assert store.get(first.key)[0] == original
    assert store.prepare_key(first.key).data == original

    other = store.prepare(png_bytes(41, 20))
    assert other.key != first.key


def test_oversized_images_use_an_injected_resizer_and_enforce_limits(tmp_path):
    store = media.MediaStore(tmp_path / "media")
    small = png_bytes(80, 40)
    large = png_header(2200, 1200, filler=128)
    calls = []

    def fake_resize(data, edge, size):
        calls.append((edge, size))
        return small

    prepared = store.prepare(large, shrinker=fake_resize)
    assert calls == [(media.MAX_EDGE, media.SEND_MAX_BYTES)]
    assert prepared.resized and prepared.data == small
    assert prepared.width == 80 and prepared.height == 40
    assert media.key_for(large) == prepared.key
    assert store.get(prepared.key)[0] == large

    with pytest.raises(media.MediaError, match="still"):
        store.prepare(large, shrinker=lambda data, edge, size: large)

    too_big = png_header(10, 10, filler=media.SEND_MAX_BYTES)
    with pytest.raises(media.MediaError, match="after resizing"):
        store.prepare(too_big, shrinker=lambda data, edge, size: too_big)
    with pytest.raises(media.MediaError, match="source limit"):
        store.prepare(b"\x89PNG\r\n\x1a\n" + b"\x00" * media.SOURCE_MAX_BYTES)


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sips"), reason="macOS sips only")
def test_real_sips_resize_meets_edge_and_byte_limits(tmp_path):
    store = media.MediaStore(tmp_path / "media")
    prepared = store.prepare(png_bytes(2400, 1200))
    assert prepared.resized
    assert max(prepared.width, prepared.height) <= media.MAX_EDGE
    assert len(prepared.data) <= media.SEND_MAX_BYTES
    assert len(base64.b64encode(prepared.data)) <= 5 * 1024 * 1024
    assert media.image_mime(prepared.data) in ("image/png", "image/jpeg")


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Pillow 13 is installed only on Python 3.11+")
def test_pillow_resizes_when_neither_sips_nor_imagemagick_is_installed(tmp_path, monkeypatch):
    import random
    from io import BytesIO
    from PIL import Image
    monkeypatch.setattr(media.shutil, "which", lambda name: None)
    store = media.MediaStore(tmp_path / "media")
    wide = store.prepare(png_bytes(2400, 1200))
    assert wide.resized and media.image_mime(wide.data) == "image/png"
    assert (wide.width, wide.height) == (media.MAX_EDGE, media.MAX_EDGE // 2)
    # Noise stays over the byte cap as a PNG at the right size: it is sent as a smaller JPEG instead.
    out = BytesIO()
    Image.frombytes("RGB", (1500, 1000), random.Random(7).randbytes(1500 * 1000 * 3)).save(out, "PNG")
    noisy = store.prepare(out.getvalue(), shrinker=lambda data, edge, size: media.shrink_image(data, edge, 1_000_000))
    assert media.image_mime(noisy.data) == "image/jpeg" and len(noisy.data) <= 1_000_000
    assert max(noisy.width, noisy.height) <= media.MAX_EDGE
    with pytest.raises(media.MediaError, match="Pillow"):
        media.shrink_image(b"\x89PNG\r\n\x1a\n" + bytes(64), media.MAX_EDGE, media.SEND_MAX_BYTES)


@pytest.mark.skipif(sys.version_info < (3, 11), reason="Pillow 13 is installed only on Python 3.11+")
def test_pillow_resizes_when_the_installed_tools_fail(monkeypatch):
    def broken(*args):
        raise media.MediaError("sips could not resize the image")
    monkeypatch.setattr(media.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(media, "_sips_resize", broken)
    monkeypatch.setattr(media, "_magick_resize", broken)
    out = media.shrink_image(png_bytes(2400, 1200), media.MAX_EDGE, media.SEND_MAX_BYTES)
    assert media.image_mime(out) == "image/png"
    # When Pillow cannot help either, the first tool's reason is reported.
    with pytest.raises(media.MediaError, match="sips could not"):
        media.shrink_image(b"\x89PNG\r\n\x1a\n" + bytes(64), media.MAX_EDGE, media.SEND_MAX_BYTES)


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("sips"), reason="macOS sips only")
def test_agent_shrinks_direct_attachment_before_the_request(tmp_path):
    srv = FakeResponses([[say('Seen.<pic-summary n="1">A wide red image.</pic-summary>')]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        agent.submit("Look", [mod.image_part(png_bytes(2400, 1200))])
        parts = [p for item in srv.requests[0]["input"] if isinstance(item.get("content"), list)
                 for p in item["content"] if p.get("type") == "input_image"]
        assert len(parts) == 1
        sent = data_of(parts[0])
        assert len(sent) <= media.SEND_MAX_BYTES
        assert max(media.image_dimensions(sent)) <= media.MAX_EDGE
        assert len(base64.b64encode(sent)) <= 5 * 1024 * 1024
        assert "input_image" not in json.dumps(transcript(h))
    finally:
        srv.close()


def test_read_image_refuses_an_html_payload_renamed_png(tmp_path):
    h = make_session(tmp_path, "https://example.invalid/v1")
    mod = load_runtime(h)
    agent = mod.Agent(h)
    path = tmp_path / "error.png"
    path.write_text("<html>upstream error</html>")
    text, attachment = agent.tool_read_image({"path_or_key": str(path)})
    assert attachment is None
    assert "not a supported image" in text
    assert not list(agent.media_store.root.glob("*.json"))


def test_pic_summary_filter_never_exposes_partial_or_complete_tags():
    text = ('Before <pic-summary n="1">first secret</pic-summary> middle '
            '<pic-summary n="2">second secret</pic-summary> after')
    assert media.pic_summaries(text) == {1: "first secret", 2: "second secret"}
    assert media.without_pic_summaries(text) == "Before  middle  after"
    assert media.without_pic_summaries("Visible <pic-summary n=\"1\">unclosed") == "Visible"
    assert media.without_pic_summaries("Visible <pic-su", live=True) == "Visible"

    for split in range(len(text) + 1):
        f = media.PicSummaryFilter()
        shown = f.push(text[:split]) + f.push(text[split:]) + f.end()
        assert shown == "Before  middle  after", split
        assert "pic-summary" not in shown and "secret" not in shown

    f = media.PicSummaryFilter()
    assert f.push("Visible <pic-summary n=\"1\">hidden") == "Visible "
    assert f.end() == ""
    f = media.PicSummaryFilter()
    assert f.push("Visible <pic-su") == "Visible "
    assert f.end() == ""
    f = media.PicSummaryFilter()
    assert f.push("A < B") == "A < B"
    assert f.end() == ""


def assistant_text(items):
    out = []
    for item in items:
        if item.get("role") == "assistant":
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") in ("text", "output_text"):
                    out.append(block.get("text", ""))
    return "".join(out)


def test_direct_attachment_is_folded_once_with_summary_and_stream_is_filtered(tmp_path):
    reply = 'A red square.<pic-summary n="1">A red square.</pic-summary>'
    srv = FakeResponses([[say(reply)], [say("Second reply.")]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        streamed = []
        agent.stream_listener = lambda kind, data: streamed.append(data.get("delta", "")) \
            if kind == "response.output_text.delta" else None
        image = png_bytes(64, 32)
        status, shown = agent.submit("Look at this", [mod.image_part(image)])
        assert status == "replied" and shown == "A red square."
        assert "pic-summary" not in "".join(streamed)
        first = transcript(h)
        assert "input_image" not in json.dumps(first)
        user = next(i for i in first if i.get("role") == "user" and i.get("type") == "message")
        placeholder = next(p["text"] for p in user["content"]
                           if p.get("type") == "input_text" and "attached picture key=" in p["text"])
        assert "attached picture key=" in placeholder and "Picture 1" in placeholder
        assert '<pic-summary n="1">' in assistant_text(first)
        journal = (h / "log" / "journal.jsonl").read_text()
        assert '<pic-summary n="1">' not in journal

        before = placeholder
        prepare_calls = []
        original_prepare = agent.media_store.prepare

        def counted(*args, **kwargs):
            prepare_calls.append(1)
            return original_prepare(*args, **kwargs)

        agent.media_store.prepare = counted
        assert agent.submit("next")[0] == "replied"
        assert prepare_calls == []
        user_after = next(i for i in transcript(h) if i.get("role") == "user" and i.get("type") == "message")
        assert next(p["text"] for p in user_after["content"]
                    if p.get("type") == "input_text" and "attached picture key=" in p["text"]) == before
    finally:
        srv.close()


def test_missing_summary_uses_fixed_fallback_and_never_keeps_base64(tmp_path):
    srv = FakeResponses([[say("I cannot see enough to summarize.")]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        image = png_bytes(20, 20)
        agent.submit("Look", [mod.image_part(image)])
        items = transcript(h)
        assert "input_image" not in json.dumps(items)
        assert "base64" not in json.dumps(items)
        assert "no usable <pic-summary" in json.dumps(items)
        assert media.key_for(image) in json.dumps(items)
    finally:
        srv.close()


def test_read_image_tool_path_and_key_are_visible_only_in_their_turn(tmp_path):
    image = png_bytes(90, 45)
    path = tmp_path / "work" / "diagram.png"
    key = media.key_for(image)
    first_reply = 'A diagram.<pic-summary n="1">A diagram.</pic-summary>'
    srv = FakeResponses([
        [call("read_image", 1, path_or_key=str(path), question="what shape?")],
        [say(first_reply)],
        [call("read_image", 2, path_or_key=key, question="read it again")],
        [say('Again.<pic-summary n="1">A diagram.</pic-summary>')],
    ])
    try:
        h = make_session(tmp_path, srv.url, harness_tools=True)
        path.write_bytes(image)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        assert agent.run() == 0
        assert [t["name"] for t in srv.requests[0]["tools"]] == [
            "bash", "job", "read_image", "edit", "grep", "web_fetch", "web_search"]
        second = srv.requests[1]["input"]
        output = next(i for i in second if i.get("type") == "function_call_output")
        assert isinstance(output["output"], list)
        text = output["output"][0]["text"]
        assert key in text and "picture=1" in text and "what shape?" in text
        sent = [p for p in output["output"] if p.get("type") == "input_image"]
        assert len(sent) == 1 and data_of(sent[0]) == image
        first_items = transcript(h)
        assert "input_image" not in json.dumps(first_items)
        assert "attached picture key=" in json.dumps(first_items)
        assert '<pic-summary n="1">' in assistant_text(first_items)

        assert agent.submit("open it again") == ("replied", "Again.")
        third = srv.requests[3]["input"]
        reopened = [i for i in third if i.get("type") == "function_call_output"][-1]
        assert key in reopened["output"][0]["text"]
        assert any(p.get("type") == "input_image" for p in reopened["output"])
        final_items = transcript(h)
        assert "input_image" not in json.dumps(final_items)
        assert json.dumps(final_items).count(key) >= 2       # old placeholder and new one, same stable key
    finally:
        srv.close()


def test_provider_read_image_result_shapes_and_chat_follow_up(tmp_path):
    image = png_bytes(32, 24)
    prepared = media.MediaStore(tmp_path / "media").prepare(image)
    attachment = prepared.attachment(1)
    question = "[read_image key=%s picture=1]\nQuestion: what shape?" % prepared.key

    responses = providers.Responses().tool_result("call_1", question, image=attachment)
    assert responses["output"][0] == {"type": "input_text", "text": question}
    assert responses["output"][1]["type"] == "input_image"
    assert data_of(responses["output"][1]) == image

    anthropic = providers.Anthropic().tool_result("toolu_1", question, image=attachment)
    blocks = anthropic["content"][0]["content"]
    assert blocks[0] == {"type": "text", "text": question}
    assert blocks[1]["source"]["media_type"] == "image/png"
    assert base64.b64decode(blocks[1]["source"]["data"]) == image

    chat = providers.Chat()
    tool = chat.tool_result("call_1", question, image=attachment)
    assert tool["role"] == "tool" and tool["content"].startswith(f"[picture follows key={prepared.key}]")
    assert "image_url" not in json.dumps(tool)
    follow = chat.user([{"type": "input_text", "text": question},
                        {"type": "input_image", "image_url": prepared.data_url}])
    assert follow["content"][1] == {"type": "image_url", "image_url": {"url": prepared.data_url}}
    assert chat.tool_result_images is False


def test_chat_read_image_uses_fixed_marker_then_a_following_user_image(tmp_path):
    image = png_bytes(50, 30)
    path = tmp_path / "work" / "chat.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(image)
    srv = FakeChat([
        {"tool_calls": [("read_image", {"path_or_key": str(path), "question": "what color?"})]},
        {"content": 'Blue.<pic-summary n="1">A blue image.</pic-summary>'},
    ])
    try:
        h = make_session(tmp_path, srv.url + "/v1", provider="openai-chat", model="some/model",
                         harness_tools=True, pricing_per_token=None)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        assert agent.run() == 0
        messages = srv.requests[1]["messages"]
        tool = next(m for m in messages if m.get("role") == "tool")
        assert tool["content"].startswith("[picture follows key=")
        assert "what color?" not in tool["content"]
        following = messages[messages.index(tool) + 1]
        assert following["role"] == "user"
        assert any(p.get("type") == "image_url" for p in following["content"])
        assert "what color?" in json.dumps(following)
        assert "image_url" not in json.dumps(transcript(h))
    finally:
        srv.close()


def test_api_rejection_strips_residual_nested_tool_images(tmp_path):
    image = png_bytes(10, 10)
    url = media.data_url("image/png", image)
    responses = [{"type": "function_call_output", "call_id": "c", "output": [
        {"type": "input_text", "text": "look"}, {"type": "input_image", "image_url": url}]}]
    assert providers.Responses().strip_images(responses) == 1
    assert "input_image" not in json.dumps(responses)
    assert "removed because the API rejected it" in json.dumps(responses)

    chat = [{"role": "user", "content": [{"type": "text", "text": "look"},
                                          {"type": "image_url", "image_url": {"url": url}}]}]
    assert providers.Chat().strip_images(chat) == 1
    assert "image_url" not in json.dumps(chat)

    anthropic = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c", "content": [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": base64.b64encode(image).decode()}}]}]}]
    assert providers.Anthropic().strip_images(anthropic) == 1
    assert '"type": "image"' not in json.dumps(anthropic)


def test_failed_turn_folds_direct_image_before_the_next_request(tmp_path):
    srv = FakeResponses([[say("recovered")]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        original_call_model = agent.call_model

        def fail():
            raise mod.ModelError(400, "boom")

        agent.call_model = fail
        status, _ = agent.submit("Look", [mod.image_part(png_bytes(32, 32))])
        assert status == "error"
        saved = transcript(h)
        assert "input_image" not in json.dumps(saved)
        assert "base64" not in json.dumps(saved)
        assert "attached picture key=" in json.dumps(saved)

        agent.call_model = original_call_model
        assert agent.submit("next")[0] == "replied"
        assert "input_image" not in json.dumps(transcript(h))
        assert "base64" not in json.dumps(srv.requests[0]["input"])
    finally:
        srv.close()


def test_cancelled_turn_folds_direct_image_and_interrupted_is_idempotent(tmp_path):
    srv = FakeResponses([[say("next")]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        original_call_model = agent.call_model

        def cancel():
            raise mod.Cancelled()

        agent.call_model = cancel
        with pytest.raises(mod.Cancelled):
            agent.submit("Look", [mod.image_part(png_bytes(24, 24))])
        agent.interrupted()
        saved = transcript(h)
        assert "input_image" not in json.dumps(saved)
        assert "base64" not in json.dumps(saved)
        assert "attached picture key=" in json.dumps(saved)

        agent.call_model = original_call_model
        assert agent.submit("next")[0] == "replied"
        assert "base64" not in json.dumps(srv.requests[0]["input"])
    finally:
        srv.close()


def test_memory_note_removal_does_not_move_direct_image_out_of_fold(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path / "home"))
    vault = tmp_path / "vault"
    store = memory.MemoryStore(vault)
    store.create_entry({
        "name": "scan-depth marker",
        "content": "scan-depth-marker",
        "keywords": ["zephyrscan"],
        "scope": "project:demo",
        "scanDepth": 1,
    }, actor="user")
    store.close()
    reply = 'A red square.<pic-summary n="1">A red square.</pic-summary>'
    srv = FakeResponses([[say("First reply.")], [say(reply)]])
    try:
        h = make_session(tmp_path, srv.url, project_scope="project:demo", memory={
            "enabled": True, "vault": str(vault), "auto_archive": False,
            "auto_remember": False, "remember_idle_s": 0,
        })
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.log_to_stderr = False
        agent.start()
        image = png_bytes(64, 32)

        assert agent.submit("please use zephyrscan")[0] == "replied"
        first_request = json.dumps(srv.requests[0]["input"])
        assert memory.MEMORY_MARKER in first_request and "scan-depth-marker" in first_request

        assert agent.submit("an unrelated request", [mod.image_part(image)])[0] == "replied"
        second_request = json.dumps(srv.requests[1]["input"])
        assert "scan-depth-marker" not in second_request
        assert "input_image" in second_request

        saved = transcript(h)
        serialized = json.dumps(saved)
        assert "input_image" not in serialized
        assert "base64" not in serialized
        assert "attached picture key=" in serialized
        user = next(item for item in saved if item.get("role") == "user" and any(
            part.get("type") == "input_text" and "attached picture key=" in part.get("text", "")
            for part in item.get("content") or []))
        assert "Picture 1" in json.dumps(user)

        journal = [json.loads(line) for line in (h / "log" / "journal.jsonl").read_text().splitlines()]
        fold = next(event for event in reversed(journal) if event.get("kind") == "image_fold")
        assert fold["images"] == 1 and fold["folded"] == 1 and fold["summaries"] == 1
    finally:
        srv.close()


def test_resumed_transcript_images_stay_while_new_direct_images_fold(tmp_path):
    """Only this turn's images are prepared and folded; pictures already in the transcript are history."""
    historical = png_bytes(40, 20)
    fresh = png_bytes(20, 40)
    reply = 'A new picture.<pic-summary n="1">A new picture.</pic-summary>'
    srv = FakeResponses([[say(reply)]])
    try:
        h = make_session(tmp_path, srv.url)
        mod = load_runtime(h)
        agent = mod.Agent(h)
        agent.start()
        old_part = mod.image_part(historical)
        assert old_part == {"type": "input_image", "image_url": media.data_url("image/png", historical),
                            "detail": "auto"}
        agent.items.append(agent.provider.user([
            {"type": "input_text", "text": "Historical picture."}, old_part]))
        agent.save_transcript()
        agent.save_meta()

        resumed = mod.Agent(h)
        resumed.start()
        prepare_calls = []
        original_prepare = resumed.media_store.prepare

        def counted(*args, **kwargs):
            prepare_calls.append(1)
            return original_prepare(*args, **kwargs)

        resumed.media_store.prepare = counted
        assert resumed.submit("New picture", [mod.image_part(fresh)])[0] == "replied"
        assert len(prepare_calls) == 1                       # only the new picture, not the historical one
        saved = transcript(h)
        contents = [p for item in saved if item.get("role") == "user" for p in item.get("content") or []]
        assert old_part in contents
        assert sum("attached picture key=" in p.get("text", "") for p in contents) == 1
        assert any("Picture 1" in p.get("text", "") for p in contents)
    finally:
        srv.close()


def test_responses_image_parts_keep_detail_but_chat_omits_default(tmp_path):
    """Responses input_image requires detail (auto); Chat Completions leaves the default out of image_url."""
    image = png_bytes(12, 10)
    url = media.data_url("image/png", image)
    assert media.image_part(image) == {"type": "input_image", "image_url": url, "detail": "auto"}

    prepared = media.MediaStore(tmp_path / "media").prepare(image)
    assert prepared.part() == {"type": "input_image", "image_url": url, "detail": "auto"}
    result = providers.Responses().tool_result("call_1", "look", image=prepared.attachment(1))
    assert result["output"][1] == {"type": "input_image", "image_url": url, "detail": "auto"}

    items = [{"role": "user", "content": [{"type": "input_image", "image_url": url, "detail": "auto"}]}]
    assert providers.Chat.normalize_parts(items)[0]["content"][0] == {
        "type": "image_url", "image_url": {"url": url}}
    high = [{"role": "user", "content": [{"type": "input_image", "image_url": url, "detail": "high"}]}]
    assert providers.Chat.normalize_parts(high)[0]["content"][0] == {
        "type": "image_url", "image_url": {"url": url, "detail": "high"}}
