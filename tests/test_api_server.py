"""How the API is served (Waitress) and what API clients get back for unknown routes."""

from utils.config import Config


def test_served_by_waitress_on_localhost_with_room_for_every_presence_stream():
    from api import flask_api
    from utils.presence_hub import MAX_SUBSCRIBERS

    assert Config.API_HOST == "127.0.0.1"   # the Cloudflare Tunnel connects locally
    server = flask_api._serve("127.0.0.1", 0)
    try:
        adj = server.adj
        assert adj.threads >= MAX_SUBSCRIBERS + 8
        assert adj.connection_limit <= 500            # Windows select() handles at most 512 sockets
        assert adj.clear_untrusted_proxy_headers is False   # ProxyFix needs cloudflared's X-Forwarded-*
        assert adj.send_bytes == 1                    # server-sent events go out as written
        # Both loopbacks where the machine has IPv6: "localhost" is ::1 first on Windows, and a
        # refused ::1 cost every http://localhost:8100 call about 2 seconds
        hosts = {h for h, _ in getattr(server, "effective_listen", [])} or {"127.0.0.1"}
        assert hosts <= {"127.0.0.1", "::1"} and "127.0.0.1" in hosts
    finally:
        server.close()


def test_api_errors_are_json_and_pages_are_not():
    from api import flask_api

    c = flask_api.app.test_client()
    r = c.get("/api/definitely-not-here")
    assert r.status_code == 404 and r.get_json() == {"ok": False, "success": False, "error": "Not Found", "code": 404}
    r = c.delete("/api/health")
    assert r.status_code == 405 and r.get_json()["code"] == 405 and "GET" in r.headers["Allow"]
    assert c.get("/dashboard/api/nope").get_json()["code"] == 404
    assert c.get("/not-an-api-page").content_type.startswith("text/html")


def test_without_waitress_the_api_still_starts(monkeypatch):
    import builtins
    from api import flask_api

    real_import = builtins.__import__

    def no_waitress(name, *a, **k):
        if name == "waitress" or name.startswith("waitress."):
            raise ImportError("No module named 'waitress'")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_waitress)
    server = flask_api._serve("127.0.0.1", 0)
    try:
        assert type(server).__name__ == "ThreadedWSGIServer" and callable(server.run)
    finally:
        server.server_close()
