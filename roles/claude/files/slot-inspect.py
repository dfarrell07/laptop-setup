#!/usr/bin/env python3
"""slot-inspect: read one public page and print the shape of its login forms, so ~/.config/slot-watch/NAME.json can be
written without guessing field names. No login, no credential, no cookies kept; read-only (one GET).

  slot-inspect https://example.org/login

Prints, per form: method, action, and each input as `name type` (hidden fields by name only, never their value: they
often hold session tokens), then links whose text looks like a schedule or booking page. Exit 0 ok, 1 fetch error,
2 usage. Plain http is for the test suite only (SLOT_WATCH_TEST=1 and SLOT_WATCH_ALLOW_HTTP).
"""
import html.parser
import http.client
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 30
MAX_BYTES = 2_000_000
MAX_ITEMS = 50
LINK_WORDS = re.compile(r"schedul|book|reserv|swim|lane|pool|calendar|sign.?in|log.?in|member", re.I)


def no_query(url):
    """A query string or fragment may carry a session or CSRF token: print the path only."""
    return url.split("?", 1)[0].split("#", 1)[0]


def clean(text, cap=100):
    return "".join(c if c.isprintable() else "?" for c in " ".join(text.split()))[:cap]


class Shape(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
        self.links = []
        self._href = None
        self._text = []
        self._open = False

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "form":
            self.forms.append({"method": clean((a.get("method") or "get").upper(), 10), "action": no_query(a.get("action", "")), "inputs": []})
            self._open = True
        elif tag in ("input", "select", "textarea", "button") and self._open:
            kind = (a.get("type") or "text") if tag == "input" else tag
            if a.get("name"):
                self.forms[-1]["inputs"].append((clean(a["name"]), clean(kind.lower(), 20)))
        elif tag == "a" and a.get("href"):
            self._href, self._text = no_query(a["href"]), []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "form":
            self._open = False
        if tag == "a" and self._href is not None:
            text = clean("".join(self._text))
            if LINK_WORDS.search(text) or LINK_WORDS.search(self._href):
                self.links.append((text, clean(self._href, 200)))
            self._href = None


class _NoHttpDowngrade(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https" and not allow_http():
            raise urllib.error.URLError("redirected away from https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def allow_http():
    return os.environ.get("SLOT_WATCH_TEST") == "1" and bool(os.environ.get("SLOT_WATCH_ALLOW_HTTP"))


def main(argv):
    if len(argv) != 2 or argv[1].startswith("-"):
        print("usage: slot-inspect URL", file=sys.stderr)
        return 2
    url = argv[1]
    try:
        scheme = urllib.parse.urlsplit(url).scheme
    except ValueError:
        print("slot-inspect: not a valid URL", file=sys.stderr)
        return 2
    if scheme != "https" and not allow_http():
        print("slot-inspect: the URL must be https", file=sys.stderr)
        return 2
    opener = urllib.request.build_opener(_NoHttpDowngrade())
    try:
        with opener.open(urllib.request.Request(url), timeout=TIMEOUT) as r:
            raw = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        print(f"slot-inspect: request failed: HTTP {e.code}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as e:
        print(f"slot-inspect: request failed: {type(e).__name__}", file=sys.stderr)
        return 1
    if len(raw) > MAX_BYTES:
        print("slot-inspect: page too large", file=sys.stderr)
        return 1
    shape = Shape()
    shape.feed(raw.decode("utf-8", "replace"))
    for n, form in enumerate(shape.forms[:MAX_ITEMS], 1):
        print(f"form {n}: {form['method']} {clean(form['action'], 200) or '(this page)'}")
        for name, kind in form["inputs"][:MAX_ITEMS]:
            print(f"  {name} {kind}")
    for text, href in shape.links[:MAX_ITEMS]:
        print(f"link: {text or '(no text)'} -> {href}")
    if not shape.forms:
        print("no form on this page (a script-rendered login needs a browser look)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
