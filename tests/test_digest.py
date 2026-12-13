from bridge.digest import DigestAuth, parse_challenge, pick_digest, request_uri


def test_rfc2617_example_vector():
    # The worked example from RFC 2617 section 3.5.
    auth = DigestAuth(
        username="Mufasa", password="Circle Of Life", realm="testrealm@host.com",
        nonce="dcd98b7102dd2f0e8b11d0f600bfb0c093", opaque="5ccc069c403ebaf9f0171e9517f40e41", qop="auth",
    )
    header = auth.authorization("GET", "/dir/index.html", cnonce="0a4f113b", nc=1)
    assert 'response="6629fae49393a05397450978507c4ef1"' in header
    assert "nc=00000001" in header and 'cnonce="0a4f113b"' in header and "qop=auth" in header


def test_parse_challenge_axis_style():
    p = parse_challenge('Digest realm="AXIS_ACCC8EC43707", nonce="5X26hdDPBQA=f1d9", algorithm=MD5, stale=true, qop="auth"')
    assert p["realm"] == "AXIS_ACCC8EC43707" and p["algorithm"] == "MD5" and p["qop"] == "auth"


def test_pick_digest_among_multiple_challenges():
    assert pick_digest(['Basic realm="x"', 'Digest realm="y", nonce="n"']).startswith("Digest")
    assert pick_digest(['Basic realm="x"']) is None


def test_nonce_count_increments():
    auth = DigestAuth.from_challenge("root", "pw", 'Digest realm="r", nonce="n", qop="auth"')
    assert "nc=00000001" in auth.authorization("GET", "/a")
    assert "nc=00000002" in auth.authorization("GET", "/a")


def test_request_uri_keeps_query():
    assert request_uri("https://192.0.2.10/axis-cgi/audio/receive.cgi?audiocodec=g711") == "/axis-cgi/audio/receive.cgi?audiocodec=g711"
