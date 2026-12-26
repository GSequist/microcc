"""Credential proxy: the agent calls http://127.0.0.1:.../erp/..., the cron process adds the key and forwards the call to the
real system. The agent's process never holds the key, and gets only the calls its item needs: text from outside can steer an
agent, so what it may do is decided here."""

import hashlib
import http.client
import os
import re
import secrets
import ssl
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NotRequired, TypedDict
from urllib.parse import quote, urlsplit

# importable because runner.py and proxy.py run only inside the image, where pip install has put micro-cc into the same Python.
from micro_cc.models.providers import PROVIDERS, active_provider, credentials, is_configured, region


class Call(TypedDict):
    """A call as the proxy saw it, handed to record() before it is forwarded and again with its answer."""
    id: str
    route: str
    method: str
    path: str                         # without the query string, which may hold a key
    writes: bool
    body_hash: str | None             # two equal ones are one write sent twice; None when it has an idempotency key
    status: int | None                # None: no answer (yet)
    error: str | None
    began: float                      # time.monotonic()
    ended: float | None


class Route(TypedDict):
    url: str                          # the real system: https://erp.example.com/api
    headers: dict[str, str]           # added to every call: {"Authorization": f"Bearer {os.environ['ERP_TOKEN']}"}
    allow: list[str]                  # the only calls let through, as "METHOD /path": see allowed()
    reads: NotRequired[list[str]]     # calls that change nothing though they aren't GET, like "POST /search": same form as allow
    key: NotRequired[str]             # for callers that place the key themselves: replaces STAND_IN in their headers and query


UPSTREAM_TIMEOUT_S = 600  # of silence; a model may think for minutes before its first byte
STAND_IN = "the-key-is-in-the-proxy"  # what a run has instead of each model key
_MODEL_CALLS = ["POST /v1/messages?*", "POST /v1/messages/count_tokens?*", "POST /chat/completions?*", "POST /responses?*", "HEAD /"]
# All that a run gets of our environment by itself (and LC_*, MICROCC_*, MICRO_CC_*).
_HARMLESS = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TERM", "VIRTUAL_ENV", "PYTHONPATH", "PYTHONNOUSERSITE",
             "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "LD_LIBRARY_PATH", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
             "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "OLLAMA_NUM_CTX", "OLLAMA_MAX_OUTPUT"}
_PER_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding",
            "upgrade", "host", "content-length", "expect"}


def allowed(allow: list[str], item_key: str, method: str, path: str, query: str) -> bool:
    """Is this call on the list? "GET /tickets/{item}" is that one path for the run's own item. In a path, * is any one segment
    and a final /** anything below; ?* at the end lets a query string through. Method * is any."""
    if not re.fullmatch(r"(/[\w.~%:@!$&'()+,;=-]*)*", path, re.ASCII) or re.search(r"/(\.|%2e){1,2}(/|$)|%(2f|5c|25|00)", path, re.I):
        return False  # no dot segments, and nothing that the real system could decode into another path
    for rule in allow:
        verb, _, shape = rule.partition(" ")
        shape, any_query = shape.removesuffix("?*"), shape.endswith("?*")
        shape, below = shape.removesuffix("/**"), shape.endswith("/**")
        wanted = re.escape(shape).replace(r"\{item\}", re.escape(quote(item_key, safe=""))).replace(r"\*", "[^/]+")
        if verb in ("*", method) and (any_query or not query) and re.fullmatch(wanted + ("(/.*)?" if below else ""), path):
            return True
    return False


def key_routes() -> dict[str, Route]:
    """Routes for the keys micro-cc itself uses: the model provider our env names, and web search. It calls them with STAND_IN."""
    routes, name = {}, active_provider()
    p = PROVIDERS[name]
    if p.get("client") == "vertex" and is_configured(name):
        raise ValueError("Vertex signs in with Google credentials, not a key, so the proxy can't hold them: use another provider")
    if p.get("api_key_env") and is_configured(name):
        url, key = credentials(name)
        if p.get("client") == "bedrock":
            url = f"https://bedrock-mantle.{region(name)}.api.aws/anthropic"
        url = url or os.getenv("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        routes[f"model-{name}"] = Route(url=url.rstrip("/"), headers={}, allow=_MODEL_CALLS, key=key)
    if os.getenv("SERPAPI_KEY"):
        routes["serpapi"] = Route(url="https://serpapi.com", headers={}, allow=["GET /search?*"], key=os.environ["SERPAPI_KEY"])
    return routes


def run_env(base: str, keep: list[str]) -> dict[str, str]:
    """The environment for a run whose proxy is at base: of ours only the harmless part and the names in keep, the provider with
    STAND_IN as its key, and STAND_IN for web search. Anything else, known to be a secret or not, stays here."""
    env = {k: v for k, v in os.environ.items() if k in _HARMLESS or k in keep or k.startswith(("LC_", "MICROCC_", "MICRO_CC_"))}
    name = active_provider()
    p = PROVIDERS[name]
    env |= {p[k]: os.environ[p[k]] for k in ("model_env", "region_env", "project_env") if os.getenv(p.get(k, ""))}
    if is_configured(name):
        env["MICROCC_PROVIDER"] = name
        if p.get("api_key_env"):
            env[p["api_key_env"]] = STAND_IN
        if p.get("base_url_env"):  # one without a key (Ollama) is called directly
            env[p["base_url_env"]] = f"{base}/model-{name}" if p.get("api_key_env") else os.environ[p["base_url_env"]]
    if os.getenv("SERPAPI_KEY"):
        env["SERPAPI_KEY"] = STAND_IN
    return env | {"MICROCC_KEY_PROXY": base}


@contextmanager
def serve(routes: dict[str, Route], item_key: str, record: Callable[[Call], None] = lambda call: None) -> Iterator[str]:
    """Proxy routes for one item while the block runs; yields the address: route "erp" is at <address>/erp. record gets every
    call, also a refused one, on the thread that serves it."""
    token = secrets.token_urlsafe(16)  # in the path, so another run or user on this machine can't borrow the credentials

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _forward(self) -> None:
            self.close_connection = True
            path, _, query = self.path.partition("?")
            _, given, name, *rest = [*path.split("/", 3), "", ""][:4]
            route = routes.get(name)
            if not secrets.compare_digest(given.encode(), token.encode()) or route is None:
                return self.send_error(404, "No such route")
            tail = f"/{rest[0]}" if path.count("/") > 2 else ""
            writes = self.command not in ("GET", "HEAD", "OPTIONS") and not allowed(route.get("reads", []), item_key, self.command, tail or "/", query)
            call = Call(id=str(uuid.uuid4()), route=name, method=self.command, path=(tail or "/")[:500], writes=writes, body_hash=None,
                        status=None, error=None, began=time.monotonic(), ended=None)
            if not allowed(route["allow"], item_key, self.command, tail or "/", query):
                record(call | {"status": 403, "error": "refused: not in this job's allow list", "ended": time.monotonic()})
                print(f"proxy {name}: denied {self.command} {tail[:200]} (item {item_key})", file=sys.stderr)
                return self.send_error(403, "Not allowed in this run", "Allowed: " + ", ".join(route["allow"]).replace("{item}", quote(item_key, safe="")))

            target = urlsplit(route["url"])
            ours = {k.lower() for k in route["headers"]}
            headers = {k: v for k, v in self.headers.items() if k.lower() not in _PER_HOP | ours} | route["headers"]
            if "key" in route:
                headers = {k: v.replace(STAND_IN, route["key"]) for k, v in headers.items()}
                query = query.replace(STAND_IN, quote(route["key"], safe=""))
            headers["Connection"] = "close"
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                body, chunked = self._chunks(), True
            else:
                left, chunked = int(self.headers.get("Content-Length") or 0), False
                body = self._read(left) if left else None
                if left or self.command in ("POST", "PUT", "PATCH"):
                    headers["Content-Length"] = str(left)
            upstream = (http.client.HTTPSConnection(target.netloc, timeout=UPSTREAM_TIMEOUT_S, context=ssl.create_default_context())
                        if target.scheme == "https" else http.client.HTTPConnection(target.netloc, timeout=UPSTREAM_TIMEOUT_S))
            started, self.body, self.body_size = False, hashlib.sha256(), 0
            record(call)
            try:
                if chunked:
                    headers["Transfer-Encoding"] = "chunked"
                url = target.path.rstrip("/") + tail or "/"
                upstream.request(self.command, url + (f"?{query}" if query else ""), body, headers, encode_chunked=chunked)
                reply = upstream.getresponse()
                started = True
                hashed = self.body_size and not self.headers.get("Idempotency-Key")
                record(call | {"status": reply.status, "body_hash": self.body.hexdigest() if hashed else None, "ended": time.monotonic()})
                self.send_response(reply.status, reply.reason)
                for k, v in reply.getheaders():
                    if k.lower() == "location" and v.startswith(route["url"]):  # a redirect must stay on the proxy too
                        v = f"http://{self.headers['Host']}/{token}/{name}{v[len(route['url']):]}"
                    if k.lower() not in _PER_HOP:
                        self.send_header(k, v)
                # No length: in chunks, so that a reply cut off upstream (no last chunk) can't pass for a whole one.
                size = reply.getheader("Content-Length")
                chunks = size is None and self.command != "HEAD" and reply.status not in (204, 304)
                if size or chunks:
                    self.send_header(*(("Transfer-Encoding", "chunked") if chunks else ("Content-Length", size)))
                self.send_header("Connection", "close")
                self.end_headers()
                while data := reply.read1(65536):
                    self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data) if chunks else data)
                if chunks:
                    self.wfile.write(b"0\r\n\r\n")
            except (OSError, http.client.HTTPException) as e:
                if not started:
                    record(call | {"error": f"no answer: {type(e).__name__}", "ended": time.monotonic()})
                    self.send_error(502, f"{name} is unreachable: {type(e).__name__}")
            finally:
                upstream.close()

        def _read(self, left: int) -> Iterator[bytes]:
            while left and (data := self.rfile.read(min(left, 65536))):
                left -= len(data)
                self.body_size += len(data)
                self.body.update(data)
                yield data

        def _chunks(self) -> Iterator[bytes]:
            while size := int(self.rfile.readline().split(b";")[0], 16):
                yield from self._read(size)
                self.rfile.readline()
            while self.rfile.readline().strip():  # trailers
                pass

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()  # how often it checks for shutdown
    try:
        yield f"http://127.0.0.1:{server.server_port}/{token}"
    finally:
        server.shutdown()
        server.server_close()
