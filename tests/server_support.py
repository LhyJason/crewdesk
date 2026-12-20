"""Helpers for driving the local server over real HTTP in the tests: a server
on 127.0.0.1 with an ephemeral port in a thread, and a small client that sends
the token and Origin the way the page does."""

import http.client
import json
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from crewdesk.server import TOKEN_HEADER, Service, make_server

TEST_TOKEN = "test-token-0123456789-abcdefghijklmnopqrstuv"


class Client:
    def __init__(self, port: int, token: Optional[str] = TEST_TOKEN, host: str = "127.0.0.1") -> None:
        self.port = port
        self.token = token
        self.host = host

    def raw(self, method: str, path: str, body: Optional[bytes] = None,
            headers: Optional[Dict[str, str]] = None, token: Any = True, origin: Any = True,
            host_header: Optional[str] = None, timeout: float = 30.0
            ) -> Tuple[int, Dict[str, str], bytes]:
        """One request. ``token``/``origin``: True sends the right one, False
        none, a string that value. ``host_header`` replaces the Host header."""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", host_header or f"{self.host}:{self.port}")
            if token is True and self.token:
                conn.putheader(TOKEN_HEADER, self.token)
            elif isinstance(token, str):
                conn.putheader(TOKEN_HEADER, token)
            if origin is True:
                conn.putheader("Origin", f"http://{self.host}:{self.port}")
            elif isinstance(origin, str):
                conn.putheader("Origin", origin)
            for name, value in (headers or {}).items():
                conn.putheader(name, value)
            if body is not None and not any(k.lower() == "content-length" for k in (headers or {})):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            res = conn.getresponse()
            data = res.read()
            return res.status, {k.lower(): v for k, v in res.getheaders()}, data
        finally:
            conn.close()

    def get(self, path: str, **kw: Any) -> Tuple[int, Any]:
        status, _, data = self.raw("GET", path, origin=kw.pop("origin", False), **kw)
        return status, _json(data)

    def post(self, path: str, body: Any = None, **kw: Any) -> Tuple[int, Any]:
        payload = json.dumps({} if body is None else body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        headers.update(kw.pop("headers", {}))
        status, _, data = self.raw("POST", path, payload, headers=headers, **kw)
        return status, _json(data)

    def state(self, run_id: str) -> Dict[str, Any]:
        status, data = self.get(f"/api/runs/{run_id}")
        assert status == 200, (status, data)
        return data["state"]

    def wait(self, run_id: str, predicate, timeout: float = 20.0) -> Dict[str, Any]:
        """Poll the run until ``predicate(state)`` holds; return that state."""
        deadline = time.monotonic() + timeout
        state = self.state(run_id)
        while not predicate(state):
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out waiting; last state: {json.dumps(state)[:2000]}")
            time.sleep(0.03)
            state = self.state(run_id)
        return state

    def wait_pause(self, run_id: str, timeout: float = 20.0) -> Dict[str, Any]:
        """Wait until the run waits for the user and nothing works on it."""
        return self.wait(run_id, lambda s: (s["pending"] is not None or s["end"] is not None)
                         and not s["driver"].get("busy"), timeout)

    def events(self, run_id: str, after: Optional[int] = 0, seconds: float = 10.0,
               token: Any = True, last_event_id: Optional[str] = None
               ) -> Tuple[int, List[Tuple[str, Optional[str], Any]]]:
        """Read the event stream for at most ``seconds`` (or until it ends):
        the status and a list of (event, id, data). ``after=None`` leaves the
        query out (``last_event_id`` is then sent as a browser would)."""
        sock = socket.create_connection((self.host, self.port), timeout=seconds)
        try:
            query = "" if after is None else f"?after={after}"
            lines = [f"GET /api/runs/{run_id}/events{query} HTTP/1.1",
                     f"Host: {self.host}:{self.port}"]
            if last_event_id is not None:
                lines.append(f"Last-Event-ID: {last_event_id}")
            if token is True:
                lines.append(f"{TOKEN_HEADER}: {self.token}")
            elif isinstance(token, str):
                lines.append(f"{TOKEN_HEADER}: {token}")
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            buf = b""
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                sock.settimeout(max(0.01, deadline - time.monotonic()))
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
        finally:
            sock.close()
        head, _, body = buf.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1]) if head else 0
        out: List[Tuple[str, Optional[str], Any]] = []
        blocks = body.decode("utf-8", "replace").split("\n\n")
        for block in blocks[:-1]:  # the last one is unfinished (or empty)
            event, event_id, data = None, None, None
            for line in block.split("\n"):
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("id: "):
                    event_id = line[4:]
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
            if event:
                out.append((event, event_id, data))
        return status, out


def _json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError:
        return data


class Served:
    """A Service behind a real server on an ephemeral port, in a thread."""

    def __init__(self, home: str, settings_file: str, factory=None, port: int = 0,
                 token: str = TEST_TOKEN) -> None:
        self.service = Service(home, settings_file, factory)
        self.httpd = make_server(self.service, port, token)
        self.port = self.httpd.port
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.client = Client(self.port, token)
        self.closed = False

    def close(self, timeout: float = 20.0):
        """Shut down like Ctrl-C: returns the runs that were interrupted."""
        if self.closed:
            return []
        self.closed = True
        interrupted = self.service.shutdown(timeout)
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)
        return interrupted
