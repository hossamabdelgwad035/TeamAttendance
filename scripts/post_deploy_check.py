"""Credential-free deployment smoke checks; standard library and injectable fetcher."""
import argparse
from dataclasses import dataclass
from http.cookies import SimpleCookie, CookieError
from html.parser import HTMLParser
import json
import ssl
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit, urljoin
from urllib.request import build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request

MAX_RESPONSE_SECONDS = 5
SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "permissions-policy": "geolocation=(self), camera=(), microphone=()",
    "strict-transport-security": "max-age=15552000",
}


@dataclass
class Response:
    status: int
    headers: list
    body: bytes
    elapsed: float
    tls_verified: bool = False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url):
    # No cookie jar, authentication handlers, ambient proxy credentials or redirects.
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context()), NoRedirect())
    started = time.perf_counter()
    try:
        response = opener.open(Request(url, headers={"User-Agent": "TeamAttendance-smoke-check"}),
                               timeout=MAX_RESPONSE_SECONDS)
    except HTTPError as error:
        response = error
    with response:
        body = response.read(1_000_000)
        return Response(response.code, list(response.headers.items()), body,
                        time.perf_counter() - started, urlsplit(url).scheme == "https")


class CSRFField(HTMLParser):
    found = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("name") == "csrf_token" and attrs.get("value"):
            self.found = True


def header_values(response, name):
    return [value for key, value in response.headers if key.lower() == name.lower()]


def secure_cookie(response):
    for raw in header_values(response, "Set-Cookie"):
        try:
            cookies = SimpleCookie()
            cookies.load(raw)
            cookie = cookies.get("session")
            if cookie and cookie["secure"] and cookie["httponly"] and cookie["samesite"].lower() == "lax":
                return True
        except CookieError:
            pass
    return False


def check(base, check_http_redirect=False, fetcher=fetch):
    target = urlsplit(base)
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.password is not None or target.query or target.fragment):
        raise ValueError("An HTTPS base URL without credentials, query or fragment is required")
    # Validate the port without displaying any invalid input.
    target.port
    base = base.rstrip("/")
    results = []
    responses = {}
    for name, path in (("health", "/health"), ("login", "/auth/login")):
        try:
            response = fetcher(base + path)
            responses[name] = response
            results.append((name + " HTTP 200", response.status == 200, ""))
            results.append((name + " response under 5 seconds", response.elapsed < MAX_RESPONSE_SECONDS, ""))
            for header, expected in SECURITY_HEADERS.items():
                values = header_values(response, header)
                matches = bool(values) and values[-1].replace(" ", "").lower() == expected.replace(" ", "").lower()
                results.append((name + " " + header, matches, ""))
        except Exception as error:
            results.append((name + " request", False, type(error).__name__))
    results.append(("TLS certificate verification", len(responses) == 2 and
                    all(r.tls_verified for r in responses.values()), ""))
    health = responses.get("health")
    try:
        health_ok = bool(health and json.loads(health.body).get("status") == "ok")
    except (ValueError, AttributeError, UnicodeError):
        health_ok = False
    results.append(("health status ok", health_ok, ""))
    login = responses.get("login")
    parser = CSRFField()
    if login:
        try:
            parser.feed(login.body.decode("utf-8"))
        except (ValueError, UnicodeError):
            pass
    results.append(("login CSRF field", parser.found, ""))
    results.append(("session cookie Secure / HttpOnly / SameSite=Lax", bool(login and secure_cookie(login)), ""))
    if check_http_redirect:
        host = "[" + target.hostname + "]" if ":" in target.hostname else target.hostname
        http_url = urlunsplit(("http", host, target.path or "/", "", ""))
        try:
            response = fetcher(http_url)
            locations = header_values(response, "Location")
            destination = urlsplit(urljoin(http_url, locations[-1])) if locations else None
            valid = bool(destination and destination.scheme == "https" and destination.hostname == target.hostname
                         and destination.username is None and destination.password is None
                         and (destination.port or 443) == (target.port or 443))
            results.append(("HTTP redirects to target HTTPS host", response.status in {301,302,307,308} and valid, ""))
            results.append(("HTTP redirect response under 5 seconds", response.elapsed < MAX_RESPONSE_SECONDS, ""))
        except Exception as error:
            results.append(("HTTP redirect request", False, type(error).__name__))
    return results


def main(argv=None, fetcher=fetch):
    parser = argparse.ArgumentParser(description="Public HTTPS checks only; no credentials are sent.")
    parser.add_argument("base_url")
    parser.add_argument("--check-http-redirect", action="store_true")
    args = parser.parse_args(argv)
    try:
        results = check(args.base_url, args.check_http_redirect, fetcher)
    except (ValueError, TypeError):
        print("FAIL | Target must be an HTTPS base URL without credentials, query or fragment.")
        return 2
    print("RESULT | CHECK | DIAGNOSTIC")
    for name, passed, detail in results:
        print(f"{'PASS' if passed else 'FAIL'} | {name} | {detail}")
    print("Manual checks required: notifications WebSocket and phone GPS on iPhone and Android.")
    return 0 if all(passed for _, passed, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
