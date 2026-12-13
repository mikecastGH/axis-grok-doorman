"""HTTP Digest authentication (RFC 2617 / 7616) for AXIS devices.

AXIS devices use Digest by default, and the audio endpoints are long-lived streaming requests, so we
implement the handshake ourselves: probe -> read the 401 challenge -> repeat with Authorization.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, Optional
from urllib.parse import urlsplit

import aiohttp

_PARAM_RE = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')


class DigestError(Exception):
    """The server's challenge could not be understood."""


def parse_challenge(header: str) -> Dict[str, str]:
    header = header.strip()
    if not header.lower().startswith("digest"):
        raise DigestError("not a Digest challenge: %r" % header[:40])
    out: Dict[str, str] = {}
    for m in _PARAM_RE.finditer(header[6:]):
        out[m.group(1).lower()] = m.group(2) if m.group(2) is not None else m.group(3)
    return out


def pick_digest(headers: Iterable[str]) -> Optional[str]:
    for h in headers:
        if h.strip().lower().startswith("digest"):
            return h
    return None


def _hash(algorithm: str, data: str) -> str:
    algo = algorithm.upper().replace("-SESS", "")
    if algo in ("SHA-256", "SHA256"):
        return hashlib.sha256(data.encode("utf-8")).hexdigest()
    return hashlib.md5(data.encode("utf-8")).hexdigest()  # noqa: S324 (RFC 2617 default)


@dataclass
class DigestAuth:
    username: str
    password: str
    realm: str = ""
    nonce: str = ""
    opaque: Optional[str] = None
    qop: Optional[str] = None
    algorithm: str = "MD5"
    nc: int = 0

    @classmethod
    def from_challenge(cls, username: str, password: str, header: str) -> "DigestAuth":
        p = parse_challenge(header)
        qop = None
        if "qop" in p:
            options = [o.strip() for o in p["qop"].split(",")]
            qop = "auth" if "auth" in options else options[0]
        return cls(
            username=username,
            password=password,
            realm=p.get("realm", ""),
            nonce=p.get("nonce", ""),
            opaque=p.get("opaque"),
            qop=qop,
            algorithm=p.get("algorithm", "MD5"),
        )

    def authorization(self, method: str, uri: str, cnonce: Optional[str] = None, nc: Optional[int] = None) -> str:
        if nc is None:
            self.nc += 1
            nc = self.nc
        nc_hex = "%08x" % nc
        cnonce = cnonce or os.urandom(8).hex()
        ha1 = _hash(self.algorithm, "%s:%s:%s" % (self.username, self.realm, self.password))
        if self.algorithm.upper().endswith("-SESS"):
            ha1 = _hash(self.algorithm, "%s:%s:%s" % (ha1, self.nonce, cnonce))
        ha2 = _hash(self.algorithm, "%s:%s" % (method.upper(), uri))
        if self.qop:
            response = _hash(self.algorithm, "%s:%s:%s:%s:%s:%s" % (ha1, self.nonce, nc_hex, cnonce, self.qop, ha2))
        else:
            response = _hash(self.algorithm, "%s:%s:%s" % (ha1, self.nonce, ha2))
        parts = [
            'username="%s"' % self.username,
            'realm="%s"' % self.realm,
            'nonce="%s"' % self.nonce,
            'uri="%s"' % uri,
            "algorithm=%s" % self.algorithm,
            'response="%s"' % response,
        ]
        if self.opaque:
            parts.append('opaque="%s"' % self.opaque)
        if self.qop:
            parts += ["qop=%s" % self.qop, "nc=%s" % nc_hex, 'cnonce="%s"' % cnonce]
        return "Digest " + ", ".join(parts)


def request_uri(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + ("?" + parts.query if parts.query else "")


def ssl_param(verify_tls: bool):
    """aiohttp's ssl= argument: None -> verify normally, False -> accept self-signed device certs."""
    return None if verify_tls else False


async def digest_request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    username: str,
    password: str,
    *,
    verify_tls: bool = False,
    headers: Optional[Dict[str, str]] = None,
    data=None,
    auth: Optional[DigestAuth] = None,
    timeout: Optional[aiohttp.ClientTimeout] = None,
):
    """Send a request, answering a Digest challenge if the device issues one.

    Returns (response, auth). The response is NOT released; the caller owns it (use "async with").
    """
    hdrs = dict(headers or {})
    kw = dict(ssl=ssl_param(verify_tls), timeout=timeout)
    if auth is not None:
        hdrs["Authorization"] = auth.authorization(method, request_uri(url))
        return await session.request(method, url, headers=hdrs, data=data, **kw), auth
    resp = await session.request(method, url, headers=hdrs, data=data if isinstance(data, (bytes, str)) else None, **kw)
    if resp.status != 401:
        return resp, None
    challenge = pick_digest(resp.headers.getall("WWW-Authenticate", []))
    resp.release()
    if challenge is None:
        raise DigestError("device returned 401 without a Digest challenge")
    auth = DigestAuth.from_challenge(username, password, challenge)
    hdrs["Authorization"] = auth.authorization(method, request_uri(url))
    return await session.request(method, url, headers=hdrs, data=data, **kw), auth
