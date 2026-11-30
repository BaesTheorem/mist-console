"""A link to another site opens in the browser, from any frame. Frames that a
page embeds on purpose load in place."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import navpolicy as np  # noqa: E402

PORT = 5014
HOME = f"http://127.0.0.1:{PORT}/"
PDF = f"http://127.0.0.1:{PORT}/file?path=%2Fx%2Fa.pdf"
PREVIEW = f"http://127.0.0.1:{PORT}/preview?path=%2Fx%2Fa.html"
OTHER = 3   # WKNavigationTypeOther... any value that is not a link click


def ext(url, nav=OTHER, target_main=False, source_main=False, source=HOME):
    return np.opens_externally(url, PORT, nav, target_main, source_main, source)


def test_pdf_link_click_goes_to_browser():
    assert ext("https://example.com/a", nav=np.LINK_ACTIVATED, source=PDF)


def test_pdf_navigation_without_click_type_goes_to_browser():
    assert ext("https://example.com/a", source=PDF)


def test_link_click_in_html_preview_goes_to_browser():
    assert ext("https://example.com/a", nav=np.LINK_ACTIVATED, source=PREVIEW)


def test_main_frame_never_leaves_console():
    assert ext("https://example.com/a", target_main=True, source_main=True)


def test_embedded_frames_load_in_place():
    assert not ext("https://www.youtube.com/embed/x", source_main=True)
    assert not ext("https://maps.example.com/tile", source=PREVIEW)


def test_console_pages_stay():
    assert not ext(HOME, nav=np.LINK_ACTIVATED, target_main=True, source_main=True)
    assert not ext(PDF, source_main=True)
    assert not ext(f"http://localhost:{PORT}/x", nav=np.LINK_ACTIVATED)


def test_other_local_port_is_foreign():
    assert ext("http://127.0.0.1:8080/", nav=np.LINK_ACTIVATED)


def test_non_web_schemes_are_left_alone():
    for u in ("about:blank", "blob:http://127.0.0.1:5014/x", "data:text/html,x", "mailto:a@b.c", ""):
        assert not ext(u, nav=np.LINK_ACTIVATED, target_main=True)
