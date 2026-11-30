"""navpolicy.py — which navigations leave the Console window for the browser.

The desktop shell (desktop.py) asks this before WebKit loads a page. The
Console window shows only the Console. A link to another site opens in the
default browser, whichever frame it came from: the transcript, a PDF embed, an
HTML preview. The page's own click handler (app.js openExternal) covers links
in the transcript. It cannot see a click inside a PDF frame, because the PDF
viewer handles that click natively, so the rule lives here in the shell.

Pure functions, no AppKit: tests/test_navpolicy.py runs them without a window.
"""

from urllib.parse import urlsplit

LINK_ACTIVATED = 0          # WKNavigationTypeLinkActivated
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _parts(url):
    try:
        p = urlsplit(url or "")
        return p.scheme.lower(), (p.hostname or "").lower(), p.port, p.path
    except ValueError:
        return "", "", None, ""


def is_console_url(url, port):
    """True for a page that the Console's own server sends."""
    scheme, host, uport, _path = _parts(url)
    return scheme in ("http", "https") and host in LOCAL_HOSTS and uport == port


def is_web_url(url):
    return _parts(url)[0] in ("http", "https")


def opens_externally(url, port, nav_type, target_is_main, source_is_main, source_url):
    """True when the shell must cancel this navigation and give `url` to the
    browser. `target_is_main` is None for a new-window request (target=_blank,
    window.open); the new-window delegate handles those.

    Three cases send a foreign web URL to the browser:
    1. The user clicked a link (any frame).
    2. The main frame is the target. The main frame holds the Console and
       nothing else, so a load that replaces it is always wrong.
    3. A local file frame (a PDF from /file) is the source. A PDF has no
       script and no subframes, so a navigation from it is a link click, even
       when WebKit does not report the click type.

    A frame that the Console page or an HTML preview points at another site
    (a video embed, a map) is none of these, and it loads in place."""
    if not is_web_url(url) or is_console_url(url, port):
        return False
    if nav_type == LINK_ACTIVATED:
        return True
    if target_is_main:
        return True
    if source_is_main is False and is_console_url(source_url, port):
        return _parts(source_url)[3].startswith("/file")
    return False
