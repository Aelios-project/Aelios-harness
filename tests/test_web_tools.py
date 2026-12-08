"""Web tools exercised with local HTTP servers and simulated provider replies."""
from __future__ import annotations

import gzip
import io
import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fake_providers import FakeChat
from fakes import FakeResponses, call, make_session, say, transcript
from freehand import session
from freehand.runtime import compaction, providers, sidechain, web
from freehand.runtime.agent import Agent, ModelError


class Page(io.BytesIO):
    def __init__(self, body=b"", *, status=200, headers=None):
        super().__init__(body)
        self.status = status
        self.headers = Message()
        for name, value in (headers or {}).items():
            self.headers[name] = value


@pytest.fixture
def loopback(monkeypatch):
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    routes = {}
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append(self.path)
            status, headers, body = routes[self.path]
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", routes=routes, requests=requests)
        finally:
            server.shutdown()
            thread.join()


def make_agent(tmp_path, api_base="https://api.openai.com/v1", **config):
    cfg = {"harness_tools": True, "auth": "none", **config}
    directory = make_session(tmp_path, api_base, **cfg)
    agent = Agent(directory)
    agent.log_to_stderr = False
    agent.start()
    return agent


def test_web_settings_in_new_sessions_and_workbench(tmp_path):
    from freehand.workbench import validate_advanced

    session.save_setting("web", {"search_provider": "brave", "api_key_envs": {"brave": "MY_BRAVE_KEY"}})
    cfg = session.new_config(tmp_path, interactive=True)
    assert cfg["web"]["search_provider"] == "brave"
    assert cfg["web"]["api_key_envs"] == {**web.DEFAULTS["api_key_envs"], "brave": "MY_BRAVE_KEY"}
    assert cfg["web"]["max_chars"] == web.DEFAULTS["max_chars"]
    assert session.new_config(tmp_path, interactive=True, overrides={"web": False})["web"]["enabled"] is False
    validate_advanced({"web": cfg["web"]})
    with pytest.raises(ValueError, match=r"web\.timeout_s"):
        validate_advanced({"web": {"timeout_s": 0}})


@pytest.mark.parametrize("value", [True, {"typo": 1}, {"allow_private": 1}, {"search_provider": "unknown"},
                                   {"api_key_envs": {"brave": "not an env name"}}, {"searxng_url": "file:///docs"}])
def test_invalid_web_settings(value):
    with pytest.raises(ValueError):
        web.validate(value)


def test_fetch_html_and_raw(loopback):
    body = (b"<head><title>Notes &amp; links</title><style>hidden CSS</style></head>"
            b"<nav>navigation</nav><h1>Release notes</h1><ul><li>New tool</li></ul>"
            b"<script>script code</script><svg><text>chart label</text></svg><footer>footer links</footer>")
    loopback.routes["/notes"] = (200, {"Content-Type": "text/html; charset=utf-8"}, body)
    cfg = {"web": {"allow_private": True}}
    url = loopback.url + "/notes"
    text = web.fetch({"url": url}, cfg)
    assert "Title: Notes & links" in text
    assert "# Release notes" in text and "- New tool" in text
    assert all(hidden not in text for hidden in ("hidden CSS", "navigation", "script code", "chart label", "footer links"))
    assert web.fetch({"url": url, "mode": "raw"}, cfg).endswith(body.decode())
    assert loopback.requests == ["/notes", "/notes"]


@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate"])
def test_fetch_bounds_encoded_and_decoded_bytes(loopback, encoding):
    body = b"x" * 8192
    encoded = {"identity": body, "gzip": gzip.compress(body), "deflate": zlib.compress(body)}[encoding]
    loopback.routes["/large"] = (200, {"Content-Type": "text/plain", "Content-Encoding": encoding}, encoded)
    cfg = {"web": {"allow_private": True, "max_bytes": 1024, "max_chars": 1200}}
    args = {"url": loopback.url + "/large"}
    text = web.fetch(args, cfg).split("\n\n", 1)[1]
    assert text == "x" * 1024 + "\n…[response body truncated]"
    capped = web.fetch({**args, "max_chars": 500}, cfg).split("\n\n", 1)[1]
    assert len(capped) == 500
    assert capped.endswith("…[output truncated]")


def test_fetch_binary_reports_metadata(loopback):
    loopback.routes["/file"] = (200, {"Content-Type": "application/pdf"}, b"%PDF private bytes")
    text = web.fetch({"url": loopback.url + "/file"}, {"web": {"allow_private": True}})
    assert "content_type=application/pdf" in text
    assert "Binary response (18 bytes)." in text
    assert "private bytes" not in text


@pytest.mark.parametrize("status, headers, body", [
    (200, {"CF-Mitigated": "challenge"}, b"blocked"),
    (302, {"CF-Mitigated": "challenge", "Location": "/unvisited"}, b""),
    (200, {}, b'<div class="cf-turnstile"></div>'),
    (200, {}, b'<div class="g-recaptcha"></div>'),
    (200, {}, b'<div class="h-captcha"></div>'),
])
def test_fetch_stops_on_interactive_verification(loopback, status, headers, body):
    loopback.routes["/check"] = (status, {"Content-Type": "text/html", **headers}, body)
    loopback.routes["/unvisited"] = (200, {"Content-Type": "text/plain"}, b"other page")
    text = web.fetch({"url": loopback.url + "/check", "mode": "raw"}, {"web": {"allow_private": True}})
    assert text == "web_fetch: the page requires interactive verification"
    assert loopback.requests == ["/check"]


@pytest.mark.parametrize("host, resolved", [("127.0.0.1", "127.0.0.1"), ("10.0.0.2", "10.0.0.2"),
                                           ("169.254.12.34", "169.254.12.34"), ("localhost", "127.0.0.1"),
                                           ("internal.example", "192.168.1.5")])
def test_fetch_blocks_local_addresses(monkeypatch, host, resolved):
    def lookup(name, port, **_):
        assert name == host
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (resolved, port))]

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(web.http.client, "HTTPConnection", lambda *_a, **_kw: pytest.fail("unexpected connection"))
    assert "private and local addresses are disabled" in web.fetch({"url": f"http://{host}/"}, {})


def test_fetch_checks_redirect_destination(monkeypatch):
    original_page = web._page_response
    visited = []
    private = "http://127.0.0.1/"

    @contextmanager
    def page(url, *args):
        visited.append(url)
        if len(visited) == 1:
            yield Page(status=302, headers={"Location": private})
        else:
            with original_page(url, *args) as response:
                yield response

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(web, "_page_response", page)
    monkeypatch.setattr(web.http.client, "HTTPConnection", lambda *_a, **_kw: pytest.fail("unexpected connection"))
    public = "https://example.org/redirect"
    assert "private and local addresses are disabled" in web.fetch({"url": public}, {})
    assert visited == [public, private]


def test_fetch_pins_public_address_and_preserves_sni_and_host(monkeypatch):
    dns, sent, connects, tls = [], [], [], []
    ip = "93.184.216.34"

    def lookup(host, port, **_):
        dns.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    sock = SimpleNamespace(settimeout=lambda _: None, setsockopt=lambda *_: None,
                           connect=connects.append, sendall=sent.append, close=lambda: None)
    connection_cls = web.http.client.HTTPSConnection
    original_init = connection_cls.__init__

    def wrap_socket(raw, *, server_hostname):
        tls.append(server_hostname)
        return raw

    def init_connection(self, host, **kwargs):
        original_init(self, host, context=SimpleNamespace(wrap_socket=wrap_socket), **kwargs)

    def get_response(_):
        return Page(b"hello", headers={"Content-Type": "text/plain"})

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "socket", lambda *_: sock)
    monkeypatch.setattr(connection_cls, "__init__", init_connection)
    monkeypatch.setattr(connection_cls, "getresponse", get_response)
    assert web.fetch({"url": "https://public.example:8443/docs?q=1"}, {}).endswith("hello")
    assert dns == [("public.example", 8443)]
    assert connects == [(ip, 8443)]
    assert tls == ["public.example"]
    assert b"GET /docs?q=1 HTTP/1.1\r\n" in b"".join(sent)
    assert b"Host: public.example:8443\r\n" in b"".join(sent)


def test_fetch_respects_configured_proxy(monkeypatch):
    proxy = "http://proxy.example:8080"
    opened = []
    getaddrinfo = socket.getaddrinfo

    def numeric_lookup(host, port, *, type, flags):
        assert flags == socket.AI_NUMERICHOST
        return getaddrinfo(host, port, type=type, flags=flags)

    def open_request(request, *, timeout):
        opened.append(request.full_url)
        return Page(b"proxied", headers={"Content-Type": "text/plain"})

    def build_opener(proxy_handler, redirect_handler):
        assert proxy_handler.proxies == {"https": proxy}
        assert isinstance(redirect_handler, web._NoRedirect)
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"https": proxy})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _: False)
    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    monkeypatch.setattr(socket, "getaddrinfo", numeric_lookup)
    url = "https://public.example/"
    assert web.fetch({"url": url}, {}).endswith("proxied")
    for host in ("127.0.0.1", "localhost"):
        assert "private and local addresses are disabled" in web.fetch({"url": f"https://{host}/"}, {})
    assert opened == [url]


@pytest.mark.parametrize("config", [False, {"enabled": False}, {"fetch_enabled": False}])
def test_fetch_disabled(config):
    assert web.fetch({"url": "https://example.org"}, {"web": config}) == "web_fetch: disabled in web settings"



@pytest.mark.parametrize("name, endpoint, header, expected_args, keys, snippet_key", [
    ("tavily", "https://api.tavily.com/search", ("Authorization", "Bearer mock-key"),
     {"query": "release notes", "max_results": 3, "include_domains": ["docs.example"], "time_range": "week"},
     ("results",), "content"),
    ("brave", "https://api.search.brave.com/res/v1/web/search", ("X-Subscription-Token", "mock-key"),
     {"q": "release notes (site:docs.example)", "count": "3", "freshness": "pw", "result_filter": "web"},
     ("web", "results"), "description"),
    ("exa", "https://api.exa.ai/search", ("x-api-key", "mock-key"),
     {"query": "release notes", "numResults": 3, "includeDomains": ["docs.example"],
      "startPublishedDate": "2026-01-01T00:00:00+00:00", "contents": {"highlights": {"maxCharacters": 800}}},
     ("results",), "highlights"),
    ("serper", "https://google.serper.dev/search", ("X-API-KEY", "mock-key"),
     {"q": "release notes (site:docs.example)", "num": 3, "tbs": "qdr:w"}, ("organic",), "snippet"),
    ("searxng", "https://search.example/search", None,
     {"q": "release notes (site:docs.example)", "format": "json", "time_range": "month"}, ("results",), "content"),
])
def test_search_adapter_request_and_filtered_results(monkeypatch, name, endpoint, header, expected_args, keys,
                                                     snippet_key):
    url_key = "link" if name == "serper" else "url"
    source = "https://help.docs.example/releases"
    row = {url_key: source, "title": "Release &amp; notes",
           snippet_key: ["Useful", "snippet"] if name == "exa" else "Useful snippet"}
    response = [row, row, {url_key: "https://other.example/", "title": "Excluded"}]
    for key in reversed(keys):
        response = {key: response}

    def fake_search(url, _opts, *, headers=None, body=None):
        base, _, query = url.partition("?")
        assert base == endpoint
        assert headers == (dict([header]) if header else None)
        assert (body if body is not None else dict(urllib.parse.parse_qsl(query))) == expected_args
        return response

    monkeypatch.setattr(web, "_api_key", lambda _: "mock-key")
    monkeypatch.setattr(web, "_search_json", fake_search)
    monkeypatch.setattr(web, "datetime", SimpleNamespace(now=lambda zone: datetime(2026, 1, 8, tzinfo=zone)))
    cfg = {"web": {"search_provider": name, "searxng_url": "https://search.example"}}
    result = web.search({"query": "release notes", "limit": 3, "domains": ["DOCS.EXAMPLE", "docs.example"],
                         "recency": "week"}, cfg)
    assert result.startswith(f"[web_search provider={name}]")
    assert "Release & notes" in result and "Useful snippet" in result
    assert result.count(source) == 1 and "Excluded" not in result


def test_search_uses_environment_then_saved_key_and_provider_priority(monkeypatch):
    envs = web.DEFAULTS["api_key_envs"]
    saved = {env: "saved-test-key" for env in envs.values()}
    monkeypatch.setattr(providers._auth, "Store", lambda: SimpleNamespace(api_keys=lambda: saved, has_login=lambda: False))
    for env in envs.values():
        monkeypatch.delenv(env, raising=False)

    opts = web.settings({"web": {"searxng_url": "https://search.example"}})
    monkeypatch.setenv(envs["tavily"], "environment-test-key")
    assert web.resolve_search_provider(opts) == ("tavily", "environment-test-key")
    monkeypatch.delenv(envs["tavily"])
    for name in ("tavily", "brave", "exa", "serper"):
        assert web.resolve_search_provider(opts) == (name, "saved-test-key")
        del saved[envs[name]]
    assert web.resolve_search_provider(opts) == ("searxng", None)
    msg = web.search({"query": "example"}, {})
    assert all(env in msg for env in envs.values())
    assert "web.searxng_url" in msg


def test_chatgpt_search_through_a_different_model_route(tmp_path, monkeypatch):
    server = FakeChat([
        {"tool_calls": [("web_search", {"query": "release notes", "limit": 2, "domains": ["docs.example"],
                                       "recency": "week"})]},
        {"content": "Found the release notes."},
    ])
    cited = "https://docs.example/releases"
    supplemental = "https://help.docs.example/changelog"
    items = [
        {"type": "web_search_call", "action": {"sources": [{"url": cited}, {"url": supplemental},
                                                            {"url": "https://unrelated.example/"}]}},
        {"type": "message", "content": [{"annotations": [{"type": "url_citation", "url": cited,
                                                           "title": "Release notes"}]}]},
    ]
    events = [{"type": "response.output_item.done", "output_index": i, "item": item}
              for i, item in enumerate(items)]
    events.append({"type": "response.completed", "response": {"status": "completed"}})
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    auth_store = SimpleNamespace(has_login=lambda: True, access_token=lambda **_: "subscription-test-token",
                                 api_keys=lambda: {})
    monkeypatch.setattr(web.auth, "Store", lambda: auth_store)
    real_opener = urllib.request.build_opener
    monkeypatch.setattr(web, "datetime", SimpleNamespace(now=lambda zone: datetime(2026, 1, 8, tzinfo=zone)))

    def build_opener(*handlers):
        if len(handlers) != 1 or not isinstance(handlers[0], web._NoRedirect):
            return real_opener(*handlers)

        def open_search(request, timeout):
            assert request.full_url == "https://api.openai.com/v1/responses"
            assert request.get_header("Authorization") == "Bearer subscription-test-token"
            assert timeout == 20
            body = json.loads(request.data)
            assert body["model"] == web.CHATGPT_SEARCH_MODEL
            assert body["tools"] == [{"type": "web_search", "external_web_access": False,
                                      "filters": {"allowed_domains": ["docs.example"]}}]
            assert body["tool_choice"] == {"type": "web_search"}
            assert body["input"] == [{"role": "user", "content": "release notes (site:docs.example)\n"
                                     "Prefer results published or updated on or after 2026-01-01."}]
            assert body["store"] is False
            return Page(stream)

        return SimpleNamespace(open=open_search)

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    try:
        agent = make_agent(tmp_path, server.url, provider=providers.CHAT, model="gateway-model",
                           web={"search_mode": "cached"})
        assert agent.submit("Private context. Find the release notes.") == ("replied", "Found the release notes.")
    finally:
        server.close()
    answer = next(item["content"] for item in server.requests[1]["messages"] if item["role"] == "tool")
    assert "provider=chatgpt" in answer and "Release notes" in answer
    assert answer.count(cited) == 1 and supplemental in answer and "unrelated.example" not in answer
    assert "subscription-test-token" not in json.dumps(server.requests)


@pytest.mark.parametrize("backend", ["chatgpt", *web.API_PROVIDERS])
def test_explicit_shared_backend_takes_effect_in_an_open_native_session(tmp_path, monkeypatch, backend):
    agent = make_agent(tmp_path)
    assert agent._native_web_search_spec()
    shared = {"search_provider": backend, "searxng_url": "https://search.example", "search_mode": "cached",
              "api_key_envs": {"tavily": "SHARED_TAVILY_KEY"}}
    session.save_setting("web", shared)
    assert agent._native_web_search_spec() is None
    assert any(tool.get("name") == "web_search" for tool in agent.tools)
    assert agent.cfg.get("web", {}).get("search_provider") != backend
    envs = {**web.DEFAULTS["api_key_envs"], **shared["api_key_envs"]}
    monkeypatch.setattr(web, "_api_key", {name: "test-key" for name in envs.values()}.get)
    rows = [{"url": "https://docs.example/", "title": "Docs"}]
    monkeypatch.setattr(web, "_chatgpt_search", lambda opts, *_: rows if opts["search_mode"] == "cached" else [])
    monkeypatch.setattr(web, "_search_results", lambda name, _key, _opts, *_:
                        (rows, "url", "content") if name == backend else ([], "url", "content"))
    result = agent.tool_web_search({"query": "docs"})
    assert f"provider={backend}" in result and "https://docs.example/" in result
    session.save_setting("web", {"search_enabled": False})
    assert not any(tool.get("name") == "web_search" for tool in agent.tools)
    assert agent.tool_web_search({"query": "docs"}) == "web_search: disabled in web settings"
    assert agent._web_fetch_enabled()


@pytest.mark.parametrize("session_web, setting, expected", [
    (False, "enabled", False),
    ({"search_enabled": False}, "search_enabled", False),
    ({"search_provider": "off"}, "search_provider", "off"),
])
def test_global_search_settings_respect_a_disabled_session(tmp_path, monkeypatch, session_web, setting, expected):
    agent = make_agent(tmp_path, web=session_web)
    session.save_setting("web", {"enabled": True, "search_enabled": True, "search_provider": "chatgpt"})
    monkeypatch.setattr(web, "_chatgpt_search", lambda *_: pytest.fail("disabled search made a request"))

    assert web.search_settings(agent.cfg)[setting] == expected
    assert agent._native_web_search_spec() is None
    assert all(tool.get("name") != "web_search" for tool in agent.tools)
    assert agent.tool_web_search({"query": "docs"}) == "web_search: disabled in web settings"


def test_auto_search_uses_configured_api_if_chatgpt_fails(monkeypatch):
    monkeypatch.setattr(web.auth, "Store", lambda: SimpleNamespace(has_login=lambda: True))
    monkeypatch.setattr(web, "_api_key", lambda env: "brave-test-key" if env == "BRAVE_API_KEY" else None)

    def subscription_failed(*_):
        raise web.WebError("ChatGPT search returned HTTP 429")

    monkeypatch.setattr(web, "_chatgpt_search", subscription_failed)
    monkeypatch.setattr(web, "_search_json", lambda *_a, **_kw: {"web": {"results": [{"url": "https://docs.example/"}]}})
    assert "provider=brave" in web.search({"query": "docs"}, {})
    assert web.search({"query": "docs"}, {"web": {"search_provider": "chatgpt"}}) == (
        "web_search: ChatGPT search returned HTTP 429")


@pytest.mark.parametrize("status", ["failed", "incomplete", "in_progress"])
def test_chatgpt_search_call_failure_uses_api_only_in_auto(monkeypatch, status):
    events = [
        {"type": "response.output_item.done", "item": {"type": "web_search_call", "status": status}},
        {"type": "response.completed", "response": {"status": "completed"}},
    ]
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    store = SimpleNamespace(has_login=lambda: True, access_token=lambda **_: "subscription-test-token")
    monkeypatch.setattr(web.auth, "Store", lambda: store)

    def open_search(request, *, timeout):
        assert request.full_url == "https://api.openai.com/v1/responses"
        return Page(stream)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_search))
    monkeypatch.setattr(web, "_api_key", lambda env: "brave-test-key" if env == "BRAVE_API_KEY" else None)
    monkeypatch.setattr(web, "_search_json", lambda *_a, **_kw: {"web": {"results": [{"url": "https://docs.example/"}]}})

    result = web.search({"query": "docs"}, {})
    assert "provider=brave" in result and "https://docs.example/" in result
    assert web.search({"query": "docs"}, {"web": {"search_provider": "chatgpt"}}) == (
        "web_search: ChatGPT web search failed")


def test_search_never_forwards_credentials_to_redirect(loopback):
    other_origin = loopback.url.replace("127.0.0.1", "localhost")
    loopback.routes["/search"] = (302, {"Location": other_origin + "/target"}, b"")
    loopback.routes["/target"] = (200, {"Content-Type": "application/json"}, b"{}")
    with pytest.raises(urllib.error.HTTPError) as raised:
        web._search_json(loopback.url + "/search", web.DEFAULTS, headers={"Authorization": "Bearer mock-key"})
    with raised.value:
        assert raised.value.code == 302
    assert loopback.requests == ["/search"]


@pytest.mark.parametrize("mode, extra", [("live", {}), ("cached", {"external_web_access": False})])
def test_responses_native_search_with_chatgpt_sign_in(tmp_path, mode, extra):
    agent = make_agent(tmp_path, web={"search_mode": mode})
    body = agent.provider.body(agent, plan=True)
    assert body["tools"][-1] == {"type": "web_search", **extra}
    assert "web_search" not in {item.get("name") for item in agent.tools}
    assert "web_fetch" in {item.get("name") for item in agent.tools}


@pytest.mark.parametrize("provider, endpoint, auth, native", [
    (providers.ANTHROPIC, "https://api.anthropic.com", "api_key", True),
    (providers.ANTHROPIC, "https://aiplatform.googleapis.com/v1/projects/test/locations/global", "google", False),
    (providers.ANTHROPIC, "https://gateway.example", "api_key", False),
    (providers.RESPONSES, "https://gateway.example/v1", "api_key", False),
    (providers.CHAT, "https://api.openai.com/v1", "api_key", False),
    (providers.COPILOT, "https://api.githubcopilot.com", "auto", False),
])
def test_native_search_only_on_supported_routes(tmp_path, provider, endpoint, auth, native):
    agent = make_agent(tmp_path, endpoint, provider=provider, auth=auth)
    assert ("web_search" in {t["name"] for t in agent.tools}) is not native
    expected = {"type": "web_search_20250305", "name": "web_search"} if native else None
    assert agent._native_web_search_spec() == expected
    if provider == providers.ANTHROPIC:
        tools = agent.provider.params(agent)["tools"]
        assert (tools[-1] == expected) is native
    elif provider == providers.RESPONSES:
        assert all(t["type"] == "function" for t in agent.provider.body(agent, plan=False)["tools"])


@pytest.mark.parametrize("provider, base", [(providers.RESPONSES, "https://api.openai.com/v1"),
                                            (providers.ANTHROPIC, "https://api.anthropic.com")])
def test_no_native_search_in_auxiliary_requests(tmp_path, monkeypatch, provider, base):
    agent = make_agent(tmp_path, base, provider=provider)
    assert agent._native_web_search_spec()

    def wire_tools(request):
        if provider == providers.RESPONSES:
            return agent.provider.body(request, plan=False)["tools"]
        return agent.provider.params(request)["tools"]

    summary = compaction.SummaryRequest(agent)
    side = sidechain.Request(agent, [], prompt="Choose", tools=[], purpose="memory")
    assert wire_tools(summary) == wire_tools(side) == []
    for flag in ("_compacting", "_sidechain_active", "_summary_request"):
        with monkeypatch.context() as context:
            context.setattr(agent, flag, summary if flag == "_summary_request" else True)
            assert agent._native_web_search_spec() is None
            assert not agent._fallback_web_search("unsupported_tool", '{"error":{"message":"web_search"}}')


@pytest.mark.parametrize("status, code", [(400, "subscription_sharing_unsupported_capability"),
                                           (400, "invalid_request_error"), (422, "unsupported_value"),
                                           (None, "unsupported_tool"), (401, "invalid_request_error"),
                                           (429, "invalid_request_error")])
def test_capability_rejection_falls_back_once_for_this_route(tmp_path, monkeypatch, status, code):
    agent = make_agent(tmp_path, stream_max_retries=0)
    kind = "api_key" if status == 401 else "chatgpt"
    monkeypatch.setattr(agent, "credentials", lambda _: ("test-key", kind))
    requests = []
    finished = {"status": "completed", "output": [say("Found")], "usage": {}}

    def post(_agent, _url, _headers, body, _read_stream):
        requests.append(body)
        if len(requests) == 1:
            error = json.dumps({"error": {"code": code, "message": "web_search is not supported"}})
            if status is None:
                raise providers.StreamFailure(code, error)
            raise providers.HTTPStatusError(status, error)
        return finished

    monkeypatch.setattr(providers, "_post", post)
    if status in (401, 429):
        with pytest.raises(ModelError) as raised:
            agent.call_model()
        assert raised.value.status == status
        assert len(requests) == 1 and agent._native_web_search_spec() == {"type": "web_search"}
        return
    assert agent.call_model()["output"] == finished["output"]
    assert len(requests) == 2
    assert {"type": "web_search"} in requests[0]["tools"]
    assert {"type": "web_search"} not in requests[1]["tools"]
    assert any(t.get("type") == "function" and t.get("name") == "web_search" for t in requests[1]["tools"])
    assert agent._native_web_search_spec() is None
    model = agent.cfg["model"]
    agent.cfg["model"] = "another-route"
    assert agent._native_web_search_spec() == {"type": "web_search"}
    agent.cfg["model"] = model
    assert agent._native_web_search_spec() is None


def search_blocks():
    return [
        {"type": "server_tool_use", "id": "srvtoolu_test", "name": "web_search", "input": {"query": "docs"}},
        {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_test", "content": []},
    ]


@pytest.mark.parametrize("pause_count", [1, 7])
def test_anthropic_pause_continues_without_mutating_wire_tail(tmp_path, monkeypatch, pause_count):
    agent = make_agent(tmp_path, "https://api.anthropic.com", provider=providers.ANTHROPIC, status_line=True)
    monkeypatch.setattr(agent, "credentials", lambda _: ("test-key", "api_key"))
    blocks = search_blocks()
    replies = [{"stop_reason": "pause_turn", "content": blocks}] * pause_count
    if pause_count == 1:
        replies.append({"stop_reason": "end_turn", "content": [{"type": "text", "text": "Found the docs."}]})
    requests = []

    class Stream:
        def __init__(self, message):
            self.message = message

        def __iter__(self):
            return iter(())

        def get_final_message(self):
            return SimpleNamespace(to_dict=lambda: self.message)

    @contextmanager
    def stream(**params):
        if not requests:
            agent.notes.append("queued harness note")
            agent.queue_message("queued user message")
        message = replies[len(requests)]
        requests.append(deepcopy(params))
        yield Stream(message)

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)), close=lambda: None)
    monkeypatch.setattr(providers, "anthropic_client", lambda *_a, **_kw: client)
    agent.items = [agent.provider.user([{"type": "input_text", "text": "Find the docs"}])]
    status, summary = agent.run_turn(interactive=True)
    assert requests[1]["messages"][-1] == {"role": "assistant", "content": blocks}
    assert requests[1]["tools"][-1]["type"] == "web_search_20250305"
    assert "queued" not in json.dumps(requests[1]["messages"])
    assert "cut off" not in json.dumps(requests[1]["messages"])
    assert agent.take_pending() == [("queued user message", [])]
    assert any(m.get("content") == blocks for m in transcript(agent.h))
    if pause_count == 1:
        assert (status, summary) == ("replied", "Found the docs.")
        assert len(requests) == 2
    else:
        assert (status, summary) == ("error", "Anthropic pause_turn continuation limit reached")
        assert len(requests) == 7


def test_responses_replay_keeps_local_search_and_sends_assistant_citations(tmp_path):
    agent = make_agent(tmp_path)
    search = {"type": "web_search_call", "id": "ws_test", "status": "completed"}
    answer = say("Found docs")
    answer["content"][0]["annotations"] = [{"type": "url_citation", "url": "https://docs.example/guide", "title": "Guide"}]
    agent.items = [search, answer]
    agent.save_transcript()
    wire = agent.provider.body(agent, plan=True)["input"]
    assert wire == [{k: v for k, v in answer.items() if k != "id"}]
    assert agent.items == transcript(agent.h) == [search, answer]


def test_anthropic_strips_server_blocks_and_citations_on_client_search_route(tmp_path):
    agent = make_agent(tmp_path, "https://gateway.example", provider=providers.ANTHROPIC)
    blocks = search_blocks()
    citation = {"type": "web_search_result_location", "url": "https://docs.example/guide"}
    agent.items = [{"role": "assistant", "content": blocks},
                   {"role": "assistant", "content": [*blocks, {"type": "text", "text": "Guide", "citations": [citation]}]}]
    old = deepcopy(agent.items)
    wire = agent.provider.params(agent)["messages"]
    assert wire == [{"role": "assistant", "content": [{"type": "text", "text": "Guide"}]}]
    assert agent.items == old


@pytest.mark.parametrize("source, target", [(providers.RESPONSES, providers.ANTHROPIC),
                                            (providers.RESPONSES, providers.CHAT),
                                            (providers.ANTHROPIC, providers.RESPONSES),
                                            (providers.ANTHROPIC, providers.CHAT)])
def test_converting_transcripts_preserves_citation_urls(source, target):
    inline = "https://docs.example/inline"
    cited = "https://docs.example/cited"
    references = [{"url": inline}, {"url": cited, "title": "Source"}, {"url": cited}]
    text = f"See {inline} for context."
    if source == providers.RESPONSES:
        answer = say(text)
        answer["content"][0]["annotations"] = [{"type": "url_citation", **r} for r in references]
        items = [{"type": "web_search_call", "id": "ws_test"}, answer]
    else:
        items = [{"role": "assistant", "content": [*search_blocks(), {"type": "text", "text": text,
                                                                      "citations": references}]}]
    converted = providers.convert(items, source, target)
    assert len(converted) == 1
    content = converted[0]["content"]
    text = content if isinstance(content, str) else content[0]["text"]
    assert text.count(inline) == text.count(cited) == 1
    assert f"[Source]({cited})" in text
    assert "tool_use" not in json.dumps(converted)


def test_agent_calls_both_local_web_tools(tmp_path, loopback, monkeypatch):
    loopback.routes["/notes"] = (200, {"Content-Type": "text/plain"}, b"the release notes")
    monkeypatch.setattr(web, "_api_key", lambda _: "mock-key")
    monkeypatch.setattr(web, "_search_json", lambda *_a, **_kw: {"results": [
        {"title": "Release notes", "url": "https://docs.example/notes", "content": "found by search"},
    ]})
    server = FakeResponses([[call("web_fetch", 1, url=loopback.url + "/notes"),
                             call("web_search", 2, query="release notes")], [say("Read the release notes.")]])
    try:
        agent = make_agent(tmp_path, server.url, web={"allow_private": True, "search_provider": "tavily"})
        assert agent.submit("Read the notes") == ("replied", "Read the release notes.")
    finally:
        server.close()
    tool_results = {item["call_id"]: item["output"] for item in server.requests[1]["input"]
                    if item["type"] == "function_call_output"}
    assert "the release notes" in tool_results["call_web_fetch_1"]
    assert "found by search" in tool_results["call_web_search_2"]
    assert loopback.requests == ["/notes"]
