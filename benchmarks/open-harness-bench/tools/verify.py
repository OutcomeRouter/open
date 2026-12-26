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
import ipaddress
import json
import os
import socket
import stat
import sys
import urllib.parse
import urllib.request
import uuid

MAX = 200_000
MAX_RESPONSE = 1_000_000
MAX_REDIRECTS = 5
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80 if scheme == "http" else 0)
    return scheme, host, port


def _is_disallowed_ip(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url(url: str, *, allow_localhost_http: bool = False) -> str:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or parsed.username is not None or parsed.password is not None:
        raise ValueError("invalid verifier URL")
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
        if is_explicit_localhost and literal.is_loopback:
            return url
        if _is_disallowed_ip(literal):
            raise ValueError(f"disallowed verifier host IP: {host}")
        return url
    port = parsed.port or (443 if scheme == "https" else 80)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"verifier host did not resolve: {host}")
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if is_explicit_localhost and ip.is_loopback:
            continue
        if _is_disallowed_ip(ip):
            raise ValueError(f"verifier host resolves to disallowed IP: {host}")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(self, *, allow_localhost_http: bool = False):
        super().__init__()
        self._allow_localhost_http = allow_localhost_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validate_url(resolved, allow_localhost_http=self._allow_localhost_http)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        if _origin(resolved) != _origin(req.full_url):
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_map):
                    if key.lower() in {"authorization", "cookie"}:
                        del hdr_map[key]
        return new_req


def _build_opener(*, allow_localhost_http: bool = False) -> urllib.request.OpenerDirector:
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _SafeRedirectHandler(allow_localhost_http=allow_localhost_http),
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


def read_regular_text(path: str, max_bytes: int = MAX) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path)
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks)[:max_bytes].decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def post(url: str, body: dict, extra: dict | None = None, *, allow_localhost_http: bool = False) -> dict:
    validate_url(url, allow_localhost_http=allow_localhost_http)
    h = {"Content-Type": "application/json", **(extra or {})}
    if os.environ.get("OR_VERIFIER_TOKEN"):
        h["Authorization"] = f"Bearer {os.environ['OR_VERIFIER_TOKEN']}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
    opener = _build_opener(allow_localhost_http=allow_localhost_http)
    with opener.open(req, timeout=600) as r:
        return json.loads(_read_bounded_response(r))


def _is_verdict(obj) -> bool:
    return isinstance(obj, dict) and type(obj.get("pass")) is bool


def _parse_exact_json_verdict(text: str) -> dict | None:
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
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


def a2a_endpoint(target: str, *, allow_localhost_http: bool = False) -> str:
    if target.startswith("a2a:"):
        endpoint = target[4:]
        return validate_url(endpoint, allow_localhost_http=allow_localhost_http)
    validate_url(target, allow_localhost_http=allow_localhost_http)
    opener = _build_opener(allow_localhost_http=allow_localhost_http)
    with opener.open(urllib.request.Request(target, method="GET"), timeout=60) as r:
        card_url = r.geturl()
        card = json.loads(_read_bounded_response(r))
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
        except OSError:
            print(f"verifier: refusing unreadable or non-regular file {f}")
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
            if not isinstance(reply, dict):
                print("verifier: invalid A2A reply")
                return 2
            if "error" in reply:
                err = reply["error"] if isinstance(reply["error"], dict) else {}
                print(f"verifier: A2A error {err.get('code')}: {err.get('message')}")
                return 2
            v = verdict_in(reply.get("result"))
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
