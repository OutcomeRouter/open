#!/usr/bin/env python3
"""Independent-verifier check: send the output to a verifier and accept its verdict.

Two ways to reach a verifier, one verdict format {"pass": bool, "evidence": str}:

  A2A (verifiers that are agents, e.g. an audit firm's agent). Pass its agent card URL
  (or a2a:<endpoint>). We send A2A SendMessage with a data part {check, files} and read
  the verdict from the reply (a data part, or exact JSON in a text part, of the message or of
  the task's artifacts):
      python3 tools/verify.py https://auditor.example/.well-known/agent-card.json --check "..." out.csv

  HTTP (simple deterministic services, e.g. a buyer's reconciliation endpoint). Any other
  URL gets a JSON POST {check, files}:
      python3 tools/verify.py https://ci.example/verify --check "..." out.csv

Exit 0 = pass, 1 = fail, 2 = no verdict (unreachable, malformed or unclear reply), which fails
the check. OR_VERIFIER_TOKEN, if set, is sent as a bearer token (never forwarded cross-origin).
"""
import argparse
import errno
import http.client
import ipaddress
import json
import os
import socket
import stat
import string
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

MAX = 200_000
MAX_RESPONSE = 1_000_000
MAX_REDIRECTS = 5
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def _parse_port(parsed: urllib.parse.SplitResult, scheme: str) -> int:
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid verifier URL port") from exc
    if port is not None:
        if not (1 <= port <= 65535):
            raise ValueError(f"disallowed verifier URL port: {port}")
        return port
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    raise ValueError(f"disallowed verifier URL scheme: {scheme or '<empty>'}")


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = _parse_port(parsed, scheme)
    return scheme, host, port


def _is_disallowed_ip(ip) -> bool:
    if getattr(ip, "scope_id", None) is not None:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_disallowed_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and _is_disallowed_ip(ip.sixtofour):
            return True
        if ip.teredo is not None and any(_is_disallowed_ip(addr) for addr in ip.teredo):
            return True
        if ip in _NAT64_WELL_KNOWN_PREFIX:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if _is_disallowed_ip(embedded):
                return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or getattr(ip, "is_site_local", False)
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url(url: str, *, allow_localhost_http: bool = False) -> tuple[str, tuple[str, ...]]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or parsed.username is not None or parsed.password is not None:
        raise ValueError("invalid verifier URL")
    if "%" in host or "%" in (parsed.netloc or ""):
        raise ValueError("disallowed zone identifier or percent-encoding in verifier host")
    port = _parse_port(parsed, scheme)
    is_explicit_localhost = allow_localhost_http and host in _LOOPBACK_HOSTS
    if scheme == "https":
        pass
    elif scheme == "http" and is_explicit_localhost:
        pass
    else:
        raise ValueError(f"disallowed verifier URL scheme: {scheme or '<empty>'}")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if getattr(literal, "scope_id", None) is not None:
            raise ValueError(f"disallowed scoped verifier host IP: {host}")
        if scheme == "http":
            if not (is_explicit_localhost and literal.is_loopback):
                raise ValueError(f"plain HTTP verifier requires loopback IP: {host}")
            return url, (str(literal),)
        if is_explicit_localhost and literal.is_loopback:
            return url, (str(literal),)
        if _is_disallowed_ip(literal):
            raise ValueError(f"disallowed verifier host IP: {host}")
        return url, (str(literal),)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"verifier host did not resolve: {host}")
    resolved_ips: list[str] = []
    for _, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0]
        if "%" in ip_str:
            raise ValueError(f"verifier host resolves to scoped IP: {host}")
        ip = ipaddress.ip_address(ip_str)
        if getattr(ip, "scope_id", None) is not None:
            raise ValueError(f"verifier host resolves to scoped IP: {host}")
        if scheme == "http":
            if not (is_explicit_localhost and ip.is_loopback):
                raise ValueError(f"plain HTTP verifier host resolves to non-loopback IP: {host}")
            if ip_str not in resolved_ips:
                resolved_ips.append(ip_str)
            continue
        if is_explicit_localhost and ip.is_loopback:
            if ip_str not in resolved_ips:
                resolved_ips.append(ip_str)
            continue
        if _is_disallowed_ip(ip):
            raise ValueError(f"verifier host resolves to disallowed IP: {host}")
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)
    if not resolved_ips:
        raise ValueError(f"verifier host did not resolve: {host}")
    return url, tuple(resolved_ips)


def _dial_pinned_ip(ip_str: str, port: int, timeout, source_address=None) -> socket.socket:
    ip_obj = ipaddress.ip_address(ip_str)
    af = socket.AF_INET6 if isinstance(ip_obj, ipaddress.IPv6Address) else socket.AF_INET
    infos = socket.getaddrinfo(ip_str, port, af, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST)
    last_err: OSError | None = None
    for family, socktype, proto, _, sa in infos:
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                sock.close()
    if last_err is not None:
        raise last_err
    raise OSError(f"unable to connect to pinned IP {ip_str}")


def _connect_pinned_ips(
    pinned_ips: dict[tuple[str, str, int], tuple[str, ...]],
    scheme: str,
    host: str,
    port: int,
    timeout,
    source_address=None,
) -> socket.socket:
    ips = pinned_ips.get((scheme, host.lower(), port))
    if not ips:
        raise ValueError(f"unvalidated verifier connection target: {scheme}://{host}:{port}")
    last_err: OSError | None = None
    for ip_str in ips:
        try:
            return _dial_pinned_ip(ip_str, port, timeout, source_address=source_address)
        except OSError as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    raise OSError(f"unable to connect to pinned IPs for {host}")


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_ips: dict[tuple[str, str, int], tuple[str, ...]], *, allow_localhost_http: bool):
        super().__init__()
        self._pinned_ips = pinned_ips
        self._allow_localhost_http = allow_localhost_http

    def http_open(self, req):
        pinned = self._pinned_ips
        allow = self._allow_localhost_http

        class _PinnedHTTPConnection(http.client.HTTPConnection):
            def connect(self):
                if not allow:
                    raise ValueError("plain HTTP is disallowed for verifier requests")
                if self._tunnel_host:
                    raise ValueError("HTTP CONNECT tunneling is disallowed for verifier requests")
                self.sock = _connect_pinned_ips(
                    pinned, "http", self.host, self.port, self.timeout, self.source_address
                )

        return self.do_open(_PinnedHTTPConnection, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, pinned_ips: dict[tuple[str, str, int], tuple[str, ...]], context=None):
        super().__init__(context=context)
        self._pinned_ips = pinned_ips

    def https_open(self, req):
        pinned = self._pinned_ips

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self):
                if self._tunnel_host:
                    raise ValueError("HTTP CONNECT tunneling is disallowed for verifier requests")
                self.sock = _connect_pinned_ips(
                    pinned, "https", self.host, self.port, self.timeout, self.source_address
                )
                self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)

        return self.do_open(_PinnedHTTPSConnection, req, context=self._context)


class _RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTP redirects on POST requests without reading unbounded 3xx bodies."""

    def http_error_302(self, req, fp, code, msg, headers):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise ValueError(f"redirects are disallowed for verifier POST requests (HTTP {code})")

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(
        self,
        *,
        allow_localhost_http: bool = False,
        pinned_ips: dict[tuple[str, str, int], tuple[str, ...]] | None = None,
        initial_origin: tuple[str, str, int] | None = None,
    ):
        super().__init__()
        self._allow_localhost_http = allow_localhost_http
        self._pinned_ips = pinned_ips if pinned_ips is not None else {}
        self._initial_origin = initial_origin

    def http_error_302(self, req, fp, code, msg, headers):
        if "location" in headers:
            newurl = headers["location"]
        elif "uri" in headers:
            newurl = headers["uri"]
        else:
            return
        try:
            urlparts = urllib.parse.urlparse(newurl)
            if urlparts.scheme.lower() not in ("http", "https", ""):
                raise ValueError(f"disallowed redirect URL scheme: {urlparts.scheme or '<empty>'}")
            if not urlparts.path and urlparts.netloc:
                urlparts = list(urlparts)
                urlparts[2] = "/"
            newurl = urllib.parse.urlunparse(urlparts)
            newurl = urllib.parse.quote(newurl, encoding="iso-8859-1", safe=string.punctuation)
            newurl = urllib.parse.urljoin(req.full_url, newurl)
            new = self.redirect_request(req, fp, code, msg, headers, newurl)
            if new is None:
                return
            if hasattr(req, "redirect_dict"):
                visited = new.redirect_dict = req.redirect_dict
                if visited.get(newurl, 0) >= self.max_repeats or sum(visited.values()) >= self.max_redirections:
                    raise urllib.error.HTTPError(req.full_url, code, self.inf_msg + msg, headers, fp)
            else:
                visited = new.redirect_dict = req.redirect_dict = {}
            visited[newurl] = visited.get(newurl, 0) + 1
        except Exception:
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
            raise
        # Never call unbounded fp.read() on a 3xx body before following redirect.
        if fp is not None:
            fp.close()
        return self.parent.open(new, timeout=getattr(req, "timeout", socket._GLOBAL_DEFAULT_TIMEOUT))

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        target_origin = _origin(resolved)
        orig_origin = self._initial_origin or _origin(req.full_url)
        allow_localhost_for_redirect = (
            self._allow_localhost_http
            and target_origin == orig_origin
            and orig_origin[1] in _LOOPBACK_HOSTS
        )
        _, ips = validate_url(resolved, allow_localhost_http=allow_localhost_for_redirect)
        self._pinned_ips[target_origin] = ips
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        if target_origin != _origin(req.full_url):
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_map):
                    if key.lower() in {"authorization", "cookie"}:
                        del hdr_map[key]
        return new_req


def _build_opener(
    *,
    allow_localhost_http: bool = False,
    pinned_ips: dict[tuple[str, str, int], tuple[str, ...]] | None = None,
    allow_redirects: bool = False,
    initial_origin: tuple[str, str, int] | None = None,
) -> urllib.request.OpenerDirector:
    pins = pinned_ips if pinned_ips is not None else {}
    redirect_handler = (
        _SafeRedirectHandler(
            allow_localhost_http=allow_localhost_http,
            pinned_ips=pins,
            initial_origin=initial_origin,
        )
        if allow_redirects
        else _RejectRedirectHandler()
    )
    opener = urllib.request.OpenerDirector()
    for handler in (
        _PinnedHTTPHandler(pins, allow_localhost_http=allow_localhost_http),
        _PinnedHTTPSHandler(pins),
        redirect_handler,
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def _read_bounded_response(resp, limit: int = MAX_RESPONSE) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"verifier response exceeds {limit} bytes")
    return data


def _reject_json_constant(token: str):
    raise ValueError(f"non-standard JSON constant: {token}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _strict_json_loads(data: bytes | str):
    return json.loads(
        data,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_keys,
    )


def _split_workspace_relpath(path: str) -> list[str]:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("invalid artifact path")
    if os.path.isabs(path) or path.startswith("/") or (os.altsep and path.startswith(os.altsep)):
        raise ValueError(f"absolute artifact path is not allowed: {path}")
    if path.endswith("/") or (os.altsep and path.endswith(os.altsep)):
        raise ValueError(f"artifact path must name a regular file: {path}")
    raw_parts = path.replace(os.altsep, "/").split("/") if os.altsep else path.split("/")
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"parent traversal is not allowed in artifact path: {path}")
    parts = [part for part in raw_parts if part not in ("", ".")]
    if not parts:
        raise ValueError(f"artifact path must name a regular file: {path}")
    return parts


def read_regular_text(path: str, max_bytes: int = MAX) -> str:
    parts = _split_workspace_relpath(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    file_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    cur_fd = os.open(".", dir_flags)
    fd = -1
    try:
        for seg in parts[:-1]:
            next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            old_fd = cur_fd
            cur_fd = next_fd
            os.close(old_fd)
        fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
    finally:
        os.close(cur_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path)
        if st.st_nlink != 1:
            raise ValueError(f"refusing hardlinked artifact: {path}")
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"artifact exceeds {max_bytes} bytes: {path}")
        return b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def post(url: str, body: dict, extra: dict | None = None, *, allow_localhost_http: bool = False) -> dict:
    _, ips = validate_url(url, allow_localhost_http=allow_localhost_http)
    h = {"Content-Type": "application/json", **(extra or {})}
    if os.environ.get("OR_VERIFIER_TOKEN"):
        h["Authorization"] = f"Bearer {os.environ['OR_VERIFIER_TOKEN']}"
    req = urllib.request.Request(
        url, data=json.dumps(body, allow_nan=False).encode(), headers=h, method="POST"
    )
    opener = _build_opener(
        allow_localhost_http=allow_localhost_http,
        pinned_ips={_origin(url): ips},
        allow_redirects=False,
    )
    with opener.open(req, timeout=600) as r:
        return _strict_json_loads(_read_bounded_response(r))


def _is_verdict(obj) -> bool:
    return isinstance(obj, dict) and type(obj.get("pass")) is bool


def _parse_exact_json_verdict(text: str) -> dict | None:
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        parsed = _strict_json_loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if _is_verdict(parsed) else None


def _find_verdict(obj, *, allow_text: bool) -> dict | None:
    if _is_verdict(obj):
        return obj
    if isinstance(obj, dict):
        if _is_verdict(obj.get("data")):
            return obj["data"]
        if allow_text and isinstance(obj.get("text"), str):
            parsed = _parse_exact_json_verdict(obj["text"])
            if parsed is not None:
                return parsed
        for k in ("artifacts", "message", "task", "parts", "status", "result"):
            if k in obj:
                v = _find_verdict(obj[k], allow_text=allow_text)
                if v is not None:
                    return v
    if isinstance(obj, list):
        for x in reversed(obj):
            v = _find_verdict(x, allow_text=allow_text)
            if v is not None:
                return v
    return None


def verdict_in(obj) -> dict | None:
    """Find structured {"pass": bool, ...} in an A2A data part, exact JSON text part, or plain JSON."""
    return _find_verdict(obj, allow_text=False) or _find_verdict(obj, allow_text=True)


def validate_a2a_reply(reply) -> dict:
    """Validate an A2A JSON-RPC 2.0 reply envelope and return its result object."""
    if not isinstance(reply, dict):
        raise ValueError("invalid A2A reply")
    if reply.get("jsonrpc") != "2.0":
        raise ValueError("invalid A2A JSON-RPC version")
    if type(reply.get("id")) is not int or reply.get("id") != 1:
        raise ValueError("mismatched A2A JSON-RPC id")
    if "error" in reply:
        err = reply["error"] if isinstance(reply["error"], dict) else {}
        raise ValueError(f"A2A error {err.get('code')}: {err.get('message')}")
    result = reply.get("result")
    if not isinstance(result, dict):
        raise ValueError("A2A reply missing result object")
    if "task" in result:
        task = result["task"]
        if not isinstance(task, dict):
            raise ValueError("A2A task must be a JSON object")
        status = task.get("status")
        if not isinstance(status, dict) or status.get("state") != "completed":
            raise ValueError("A2A task is not completed")
    elif "status" in result or "artifacts" in result:
        status = result.get("status")
        if not isinstance(status, dict) or status.get("state") != "completed":
            raise ValueError("A2A task is not completed")
    return result


def a2a_endpoint(target: str, *, allow_localhost_http: bool = False) -> str:
    if target.startswith("a2a:"):
        endpoint = target[4:]
        validate_url(endpoint, allow_localhost_http=allow_localhost_http)
        return endpoint
    _, ips = validate_url(target, allow_localhost_http=allow_localhost_http)
    initial_origin = _origin(target)
    opener = _build_opener(
        allow_localhost_http=allow_localhost_http,
        pinned_ips={initial_origin: ips},
        allow_redirects=True,
        initial_origin=initial_origin,
    )
    with opener.open(urllib.request.Request(target, method="GET"), timeout=60) as r:
        card_url = r.geturl()
        card = _strict_json_loads(_read_bounded_response(r))
    if not isinstance(card, dict):
        raise ValueError("agent card must be a JSON object")
    rpc_url = None
    for i in card.get("supportedInterfaces", []):
        if isinstance(i, dict) and i.get("protocolBinding") == "JSONRPC" and isinstance(i.get("url"), str):
            rpc_url = i["url"]
            break
    if rpc_url is None and isinstance(card.get("url"), str):
        rpc_url = card["url"]
    if not rpc_url:
        raise ValueError("agent card has no JSON-RPC endpoint")
    validate_url(rpc_url, allow_localhost_http=allow_localhost_http)
    if _origin(rpc_url) != _origin(target) or _origin(rpc_url) != _origin(card_url):
        raise ValueError("agent card RPC URL origin does not match agent card origin")
    return rpc_url


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("target", help="A2A agent card URL, a2a:<endpoint>, or an HTTPS endpoint")
    ap.add_argument("--check", default="")
    ap.add_argument("--allow-http-localhost", action="store_true",
                    help="Allow plain http:// only for explicit localhost/127.0.0.1/::1 verifiers")
    ap.add_argument("files", nargs="+")
    a = ap.parse_args(argv)
    allow_localhost_http = a.allow_http_localhost or os.environ.get("OR_VERIFIER_ALLOW_LOCALHOST_HTTP") == "1"
    files = {}
    for f in a.files:
        try:
            files[f] = read_regular_text(f, MAX)
        except FileNotFoundError:
            print(f"verifier: missing file {f}")
            return 1
        except (OSError, ValueError):
            print(f"verifier: refusing unreadable, oversized, or non-regular file {f}")
            return 1
    payload = {"check": a.check, "files": files}
    use_a2a = a.target.startswith("a2a:") or a.target.rstrip("/").endswith((".well-known/agent-card.json",
                                                                            ".well-known/agent.json"))
    try:
        if use_a2a:
            msg = {"role": "ROLE_USER", "messageId": str(uuid.uuid4()), "parts": [
                {"text": "Verify this output against the check. Reply with JSON {\"pass\": bool, \"evidence\": str}."},
                {"data": payload}]}
            endpoint = a2a_endpoint(a.target, allow_localhost_http=allow_localhost_http)
            reply = post(
                endpoint,
                {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": msg}},
                {"A2A-Version": "1.0"},
                allow_localhost_http=allow_localhost_http,
            )
            result = validate_a2a_reply(reply)
            v = verdict_in(result)
        else:
            v = verdict_in(post(a.target, payload, allow_localhost_http=allow_localhost_http))
    except Exception as e:
        print(f"verifier: no verdict ({type(e).__name__})")
        return 2
    if not v:
        print("verifier: no clear verdict in the reply")
        return 2
    print(f"verifier ({'A2A' if use_a2a else 'HTTP'}): {'pass' if v['pass'] else 'fail'}: {v.get('evidence', '')}")
    return 0 if v["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
