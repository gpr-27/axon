"""Page files: hashed names the browser may keep, gzip, and the panels and screens of the new frame are in the bundle."""
import gzip
import re

from axon.features import dashboard_web as web


def test_page_names_files_by_content_and_serves_them_compressed():
    names = re.findall(r'/static/(app\.[0-9a-f]{12}\.(?:js|css)|appearance\.[0-9a-f]{12}\.js)"', web.index_html())
    assert len(names) == 3
    for name in names:
        body, _, headers = web.static_response(name, "gzip, br")
        plain = web.static_response(re.sub(r"\.[0-9a-f]{12}", "", name), "")
        assert headers["Content-Encoding"] == "gzip" and "immutable" in headers["Cache-Control"]
        assert gzip.decompress(body) == plain[0] and "Content-Encoding" not in plain[2] and "Cache-Control" not in plain[2]


def test_an_old_name_is_not_cached_and_an_unknown_one_is_not_served():
    assert "Cache-Control" not in web.static_response("app.000000000000.js", "")[2]
    assert web.static_response("other.000000000000.js", "") is None and web.static_response("nothing.js", "") is None


def test_the_bundle_has_the_panels_and_the_devices_screen():
    js = web.asset("app.js")[0]
    for needle in ("WB_DEF.agents", "WB_DEF.context", "async function devicesTab", "function axChatMenu"):
        assert needle in js
