"""Read a recipe a person wrote, from the URL a person pasted.

Standard library only, and no client of any job, LLM or model: recipes are never
generated here (tests/test_recipe_importer.py holds it to that). What the page
does not say is left empty.

The fetch refuses any address that is not on the public internet, checks again
on every redirect, connects to the very address it checked, sends no cookies and
is bounded in size. One deadline covers the name lookup, the fetch and the
reading of the page, which is done in a process that can be killed.

Ports 80 and 443 are the defaults; an address that names another port is fetched
there, under the same public-address rule.
"""

import codecs
import http.client
import ipaddress
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

MAX_BYTES = 2_000_000
SECONDS = 15  # for the whole import: lookup, redirects, fetch and reading
MAX_REDIRECTS = 5
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# codec names; others (punycode, idna, ...) are not text encodings of a page
CHARSETS = frozenset(("utf-8", "iso8859-1", "cp1252", "ascii", "utf-16"))
PARSER = (sys.executable, "-m", "pomelo.recipe_parser")
_one_at_a_time = threading.Lock()  # each import may hold tens of megabytes


class ImportFailed(Exception):
    """The message is safe to show: it never repeats what a server said."""


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        # these carry an IPv4 address inside, which may be a private one
        elif ip.sixtofour or ip.teredo or ip in NAT64:
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)


def resolve(host: str, port: int) -> list[str]:
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [entry[4][0] for entry in found]


class _Pinned(http.client.HTTPConnection):
    """Connects to the address already checked, whatever DNS says by now."""

    def __init__(self, host, port, address, tls, timeout):
        super().__init__(host, port, timeout=timeout)
        self.address, self.tls = address, tls
        if tls:
            self.default_port = 443

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)
        if self.tls:
            context = ssl.create_default_context()
            self.sock = context.wrap_socket(self.sock, server_hostname=self.host)


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise ImportFailed("The site took too long.")
    return left


def _lookup(resolver, host: str, port: int, deadline: float) -> list[str]:
    """getaddrinfo has no timeout of its own, so wait for it from outside."""
    answer = []

    def ask():
        try:
            answer.append(resolver(host, port))
        except (OSError, ValueError):
            answer.append([])

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(_left(deadline))
    if not answer:
        raise ImportFailed("The site took too long.")
    if not answer[0]:
        raise ImportFailed("That site cannot be found.")
    return answer[0]


def _target(url: str, deadline: float, allowed, resolver):
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise ImportFailed("That is not a web address.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ImportFailed("Only http and https addresses can be imported.")
    if parts.username or parts.password:
        raise ImportFailed("The address must not hold a user name or password.")
    addresses = _lookup(resolver, parts.hostname, port, deadline)
    # one private answer is enough to refuse the name
    if not all(allowed(a) for a in addresses):
        raise ImportFailed("That address is not allowed.")
    return parts, port, list(dict.fromkeys(addresses))


def _connect(parts, port: int, addresses: list[str], deadline: float):
    """A connection to the first of the checked addresses that answers."""
    tls = parts.scheme == "https"
    for number, address in enumerate(addresses):
        # an address that never answers must leave time for the others
        share = _left(deadline) / (len(addresses) - number)
        try:
            connection = _Pinned(parts.hostname, port, address, tls, share)
            connection.connect()
        except (OSError, http.client.HTTPException, ValueError):
            continue
        connection.sock.settimeout(_left(deadline))
        return connection
    _left(deadline)
    raise ImportFailed("The page could not be fetched.")


def _get(url: str, deadline: float, allowed, resolver):
    """(status, headers, body) of one request, with no redirect followed."""
    parts, port, addresses = _target(url, deadline, allowed, resolver)
    connection = _connect(parts, port, addresses, deadline)
    cut = None
    try:
        sock = connection.sock

        def stop():  # a server that trickles bytes never trips the socket timeout
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        cut = threading.Timer(max(deadline - time.monotonic(), 0), stop)
        cut.daemon = True
        cut.start()
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        connection.request(
            "GET",
            quote(path, safe="/%?=&:;+,@!$'()*-._~[]"),
            headers={
                "User-Agent": "pomelo-recipe-import",
                "Accept": "text/html",
                "Accept-Encoding": "identity",
            },
        )
        response = connection.getresponse()
        body = bytearray()
        if response.status == 200:
            while chunk := response.read(65536):
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ImportFailed("The page is too big.")
                if time.monotonic() > deadline:
                    raise ImportFailed("The site took too long.")
        if time.monotonic() >= deadline:
            raise ImportFailed("The site took too long.")
        return response.status, response.headers, bytes(body)
    except (OSError, http.client.HTTPException, ValueError):
        if time.monotonic() >= deadline:
            raise ImportFailed("The site took too long.") from None
        raise ImportFailed("The page could not be fetched.") from None
    finally:
        if cut:
            cut.cancel()
        connection.close()


def fetch(url: str, *, allowed=is_public, resolver=resolve, deadline=None):
    """(final url, page text)."""
    deadline = deadline or time.monotonic() + SECONDS
    url = url.strip()
    for _ in range(MAX_REDIRECTS + 1):
        status, headers, body = _get(url, deadline, allowed, resolver)
        if status in (301, 302, 303, 307, 308) and headers.get("Location"):
            try:
                url = urljoin(url, headers["Location"])
            except ValueError:
                raise ImportFailed("The site sent a bad redirect.") from None
            continue
        if status != 200:
            raise ImportFailed("The site did not return the page.")
        if headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
            raise ImportFailed("That address is not a web page.")
        if headers.get("Content-Encoding", "identity") != "identity":
            raise ImportFailed("The page could not be read.")
        try:
            charset = codecs.lookup(headers.get_content_charset() or "utf-8").name
        except (LookupError, ValueError):
            charset = None
        if charset not in CHARSETS:
            raise ImportFailed("The page uses a character set that is not read.")
        return url.split("#")[0], body.decode(charset, "replace")
    raise ImportFailed("The page redirects too many times.")


def read_page(text: str, deadline: float) -> dict:
    """recipe_parser in a process of its own, killed at the deadline."""
    try:
        done = subprocess.run(
            PARSER,
            input=text.encode("utf-8", "replace"),
            capture_output=True,
            timeout=_left(deadline),
            cwd=Path(__file__).parents[1],
            env={},  # it needs no setting, so it is given no secret
        )
        result = json.loads(done.stdout)
    except subprocess.TimeoutExpired:
        raise ImportFailed("The page took too long to read.") from None
    except (OSError, ValueError):  # it died: out of memory, or a bug
        raise ImportFailed("The page could not be read.") from None
    if "error" in result:
        raise ImportFailed(result["error"])
    return result["recipe"]


def import_recipe(url: str, *, seconds=SECONDS, **options) -> dict:
    # no queue: a waiting request would hold a worker thread
    if not _one_at_a_time.acquire(blocking=False):
        raise ImportFailed("Another import is running, try again.")
    try:
        deadline = time.monotonic() + seconds
        final, text = fetch(url, deadline=deadline, **options)
        return read_page(text, deadline) | {"source_url": final}
    finally:
        _one_at_a_time.release()
