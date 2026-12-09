"""engram-agents/engram#5090: the `engram_add_observation` docstring and the
creation path must agree about a quote cited to a web URL.

The contract (Kepler's ruling on #5090, option a; code at engram_observation.py
`quote_verified = ev_url.startswith("file://")`):

  * A quote of 10+ stripped characters cited to an https URL is FILED, with
    quote_verified false and a quote_provenance_warning. No page is fetched.
  * A quote under 10 characters cited to an https URL is REFUSED and leaves no
    node: the whole-line exception cannot be checked for an unfetched source.
  * The tool's docstring states exactly that, and no longer claims an https
    quote "always refuses".

Each cell can fail on its own: C1 and C2 pin the code, C3 pins the docstring.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DIR = tempfile.mkdtemp(prefix="engram_test_https_quote_5090_")
atexit.register(lambda: shutil.rmtree(TEST_DIR, ignore_errors=True))

WEB_URL = "https://example.com/https-quote-5090"


def fresh_server():
    if os.path.exists(TEST_DIR):
        shutil.rmtree(TEST_DIR)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(TEST_DIR)
    server._ensure_data_dir()
    os.environ["ENGRAM_NO_EMBEDDINGS"] = "1"
    return server


def _add(server, quote):
    return json.loads(server.engram_add_observation(payload_json=json.dumps({
        "url": WEB_URL,
        "title": "Web source for the 5090 contract",
        "quoted_text": quote,
        "interpretation": "interp text",
        "claim": "claim text for the https quote contract",
        "quote_type": "attributed_analysis",
    })))


def _node_counts(server):
    conn = server.core._get_db()
    try:
        obs = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE type LIKE 'observation%'").fetchone()[0]
        ev = conn.execute(
            "SELECT COUNT(*) FROM nodes WHERE type = 'evidence'").fetchone()[0]
        return obs, ev
    finally:
        conn.close()


def test_C1_long_https_quote_is_filed_unverified_with_warning():
    server = fresh_server()
    r = _add(server, "A quote that was never fetched from the page.")
    assert r.get("status") == "created", r
    assert r["quote_verified"] is False, r
    assert "unverified" in r["quote_provenance_warning"], r
    assert _node_counts(server) == (1, 1)


def test_C4_http_url_is_treated_like_https():
    server = fresh_server()
    r = json.loads(server.engram_add_observation(payload_json=json.dumps({
        "url": "http://example.com/http-quote-5090",
        "title": "Plain http source for the 5090 contract",
        "quoted_text": "A quote that was never fetched from the page.",
        "interpretation": "interp text",
        "claim": "claim text for the http quote contract",
        "quote_type": "attributed_analysis",
    })))
    assert r.get("status") == "created", r
    assert r["quote_verified"] is False, r


def test_C2_short_https_quote_is_refused_and_leaves_no_node():
    server = fresh_server()
    r = _add(server, "abcde")
    assert "error" in r and r.get("status") != "created", r
    assert "Quote too short" in r["error"], r  # the floor, not some unrelated refusal
    assert _node_counts(server) == (0, 0)


def test_C3_docstring_states_the_outcomes_C1_and_C2_assert():
    server = fresh_server()
    doc = " ".join((server.engram_add_observation.__doc__ or "").split())
    # the overstated sentence is gone
    assert "always refuses" not in doc, doc
    # a rephrase must not bring it back: the only "always refus*" allowed is the
    # short-quote sentence asserted below
    assert doc.count("always refus") == 1, doc
    # the sibling wording (Borges, review of 8cf15c62): no sentence may say every OTHER path is checked
    assert "every other path" not in doc, doc
    # what C1 asserts: a web quote is filed unverified, with the warning
    assert "web URL" in doc and "quote_verified false" in doc, doc
    assert "quote_provenance_warning" in doc, doc
    # the route to a checked web quote, and which sources ARE checked
    assert "engram-snapshot" in doc and "file:// source" in doc, doc
    # what C2 asserts: a short web quote is refused
    assert "short web quote is always refused" in doc, doc
