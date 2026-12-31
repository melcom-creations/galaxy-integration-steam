"""Shows the QR code for a Steam login, in the user's web browser and in Galaxy's own window.

Both load the page from a tiny web server that only this computer can reach.
The address contains a random part, so other programs and websites can't find
it, and it only ever serves the code: never a password or a login token.
"""
import asyncio
import json
import pathlib
import secrets
from typing import Dict, Optional, Tuple

from ..qr_code import to_svg

_PAGE = pathlib.Path(__file__).with_name("page.html")
_REQUEST_TIMEOUT_SECONDS = 5
_HEADERS = (
    "Cache-Control: no-store\r\n"
    "Connection: close\r\n"
    "Referrer-Policy: no-referrer\r\n"
    "X-Content-Type-Options: nosniff\r\n"
    "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'\r\n"
)


class QrLoginPage:
    def __init__(self):
        self._server: Optional[asyncio.Server] = None
        self._host = ""
        self._secret = secrets.token_urlsafe(24)
        self._challenge_url: Optional[str] = None
        self._status = {"state": "starting", "code": "", "message": "", "browser_opened": True}

    async def start(self):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=16 * 1024)
        self._host = "127.0.0.1:%d" % self._server.sockets[0].getsockname()[1]

    def close(self):
        if self._server is not None:
            self._server.close()
            self._server = None

    @property
    def browser_url(self) -> str:
        return f"http://{self._host}/{self._secret}/browser"

    @property
    def window_url(self) -> str:
        return f"http://{self._host}/{self._secret}/window"

    # what the page shows

    def show_code(self, challenge_url: str, scanned: bool = False):
        if challenge_url != self._challenge_url:
            self._challenge_url = challenge_url
            self._status["code"] = to_svg(challenge_url)
        self._status["state"] = "scanned" if scanned else "waiting"

    def show_approved(self):
        self._status.update(state="approved", code="")

    def show_failure(self, message: str):
        self._status.update(state="failed", code="", message=message)

    def browser_did_not_open(self):
        self._status["browser_opened"] = False

    # serving

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS):
                request = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                status, content_type, body = self._respond(request)
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: {content_type}; charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\n{_HEADERS}\r\n".encode("latin-1") + body)
                await writer.drain()
        except (TimeoutError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    def _respond(self, request: str) -> Tuple[str, str, bytes]:
        lines = request.split("\r\n")
        method, _, rest = lines[0].partition(" ")
        path = rest.partition(" ")[0].partition("?")[0]
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()

        _, _, path = path.partition("/")
        secret, _, name = path.partition("/")
        # Checking the host keeps out websites that point their own name at this computer.
        if (method != "GET" or headers.get("host") != self._host
                or not secrets.compare_digest(secret.encode("latin-1"), self._secret.encode("latin-1"))):
            return "404 Not Found", "text/plain", b"Not found"

        if name == "status":
            return "200 OK", "application/json", json.dumps(self._status).encode()
        if name in ("browser", "window"):
            page = _PAGE.read_text(encoding="utf-8").replace("$VIEW", name)
            return "200 OK", "text/html", page.encode("utf-8")
        if name.endswith("_finished"):
            # Galaxy closes its window at these addresses, so this is hardly ever seen.
            return "200 OK", "text/plain", b"Continue in GOG Galaxy."
        return "404 Not Found", "text/plain", b"Not found"
