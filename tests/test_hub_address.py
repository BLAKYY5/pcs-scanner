"""The team hub's one address (OLD-04): which saved addresses the app changes by itself, the way back, and the old hub's
pages. Run: python tests/test_hub_address.py

Nothing of the app is started: no window, no recorder, no browser. Every address here is made up. The hubs are small
servers on 127.0.0.1; a request to any address that isn't one of them, and every name lookup, fails the test."""
import datetime
import hashlib
import http.server
import ipaddress
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import traceback
import types
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

TMP = Path(tempfile.mkdtemp(prefix="pcs-hub-address-"))
os.environ["PCS_DATA_DIR"] = str(TMP / "data")               # before the app's modules are read: never the real settings
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

import requests  # noqa: E402

import pcs_core as core  # noqa: E402
import pcs_server as srv  # noqa: E402
from pcs_recorder import hub, settings as st  # noqa: E402

KEY = "pcs_" + "k" * 43
OURS, OTHER = "h-" + "1" * 32, "h-" + "2" * 32                # made-up hub ids
MORE = {"movedFrom", "heldFor", "oldPages"}                   # what this adds to the hub state of the page
COPY = hashlib.sha256(OURS.encode()).hexdigest()             # what a read-only copy of our hub says
LAN, NAME, NEW, OLDP = "http://192.168.7.20:8420", "http://made-up-pc:8420", st.TEAM_HUB, srv.OLD_PAGES
TAILNET = "http://%s:8420" % (ipaddress.ip_network("100.64.0.0/10")[70000])     # any address of that range
TS_NAME = "http://made-up-pc.example-net.ts.net:8420"
PLAIN = "http://" + urlsplit(NEW).hostname                    # the public name without https


class Fake:
    """A hub on 127.0.0.1. `me` = status of /api/me; `ping` = (status, body, headers)."""

    def __init__(self, hub_id=None, copy_of=None, me=200, ping=None, name="Somebody"):
        fake, self.seen = self, []
        body = {"ok": True} | ({"hub_id": hub_id, "version": "0"} if hub_id else {}) | ({"copy_of": copy_of} if copy_of else {})
        self.ping, self.me, self.name = ping or (200, json.dumps(body).encode(), {}), me, name

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                fake.seen.append((self.path, self.headers.get("Authorization")))
                code, data, headers = fake.ping if self.path == "/api/ping" else \
                    (fake.me, json.dumps({"name": fake.name} if fake.me == 200 else {"detail": "no"}).encode(), {})
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def keys(self):
        return [a for _, a in self.seen if a]


@contextmanager
def world(hubs=None, names=None, real=(), mine=(), no_network=False):
    """`hubs`: {address: Fake or an exception to raise}. Yields the list of asked (url, kwargs)."""
    hubs, asked, was, was_dns = hubs or {}, [], requests.get, st_socket().getaddrinfo

    def get(url, **kw):
        u = urlsplit(url)
        base = f"{u.scheme}://{u.netloc}"
        asked.append((url, kw))
        assert kw.get("allow_redirects") is False, "a redirect would be followed"
        assert "verify" not in kw, "the certificate check must stay as it is"
        assert kw.get("timeout"), "a question without an end"
        if base in real:
            return was(url, **kw)
        h = hubs.get(base)
        if h is None:
            raise AssertionError("asked an address outside the test: " + base)
        if isinstance(h, Exception):
            raise h
        return was(f"http://127.0.0.1:{h.port}{u.path}", **kw)

    names = {"made-up-pc": "192.168.7.20", "made-up-pc.example-net.ts.net": urlsplit(TAILNET).hostname,
             "made-up.lan": "192.168.7.21"} | (names or {})

    def lookup(host, *a, **kw):
        if host in ("127.0.0.1", "localhost", "::1"):
            return was_dns(host, *a, **kw)
        try:
            ipaddress.ip_address(host)
            return [(2, 1, 6, "", (host, 0))]
        except ValueError:
            pass
        if names.get(host):
            return [(2, 1, 6, "", (names[host], 0))]
        raise OSError("not known")

    class Way(st_socket().socket):
        """The way to a made-up address: from the address itself when it is one of this PC's (`mine`)."""
        def connect(self, to):
            if self.type != st_socket().SOCK_DGRAM:
                return super().connect(to)
            if no_network:
                raise OSError("no way there")
            self.to = to[0]

        def getsockname(self):
            return (self.to if self.to in mine else "192.168.7.99", 1) if hasattr(self, "to") else super().getsockname()
    was_socket, was_name = st_socket().socket, st_socket().gethostname
    st_socket().socket, st_socket().gethostname = Way, lambda: "This-PC"
    requests.get, st_socket().getaddrinfo = get, lookup
    was_id, st.TEAM_HUB_ID = st.TEAM_HUB_ID, COPY
    try:
        yield asked
    finally:
        requests.get, st_socket().getaddrinfo, st.TEAM_HUB_ID = was, was_dns, was_id
        st_socket().socket, st_socket().gethostname = was_socket, was_name
        for h in hubs.values():
            if isinstance(h, Fake):
                h.httpd.shutdown()
                h.httpd.server_close()


def st_socket():
    import socket
    return socket


def saved():
    return json.loads(st.SETTINGS_FILE.read_text(encoding="utf-8"))


def fresh(url, **kw):
    """Settings as a player has them, saved, with a key."""
    s = st.Settings(hub_url=url, **kw)
    s.clamp()
    st.save(s)
    hub.set_key(KEY)
    return s


def backend(s, folder="", role="player"):
    """The window's server part without starting anything of it."""
    b = srv.Backend.__new__(srv.Backend)
    b.auto = types.SimpleNamespace(s=s, rec=types.SimpleNamespace(current=None, scan_proc=None, next_upload=99.0, cleanup=lambda: 0))
    b.said, b.opened, b.scan_now = [], [], None
    b.say = b.said.append
    b.open_window = lambda url, title: b.opened.append((url, title)) or True
    b._game_running = lambda: ""
    b._icons_soon = lambda: None
    b.update, b.update_state, b.on_update_change = None, None, lambda: b.opened.append("update")
    b._hubbackup = types.SimpleNamespace(folder=folder, role=lambda ask=True: role, is_coach=lambda: role == "coach")
    return b


def fails(f, *a):
    try:
        f(*a)
    except Exception as e:
        return str(e)
    raise AssertionError("no error")


# ---------------------------------------------------------------- which addresses

def test_each_old_form_is_rewritten():
    for old in (LAN, NAME, TAILNET, TS_NAME, "http://10.1.2.3:8420", "http://made-up.lan:8420", "https://made-up-pc"):
        s = fresh(old)
        with world({old: Fake(OURS), NEW: Fake()}) as asked:
            assert st.move_hub(s) is True, old
        assert (s.hub_url, s.hub_url_old) == (NEW, old)
        assert (saved()["hub_url"], saved()["hub_url_old"]) == (NEW, old), "not saved"
        assert [u for u, _ in asked] == [old + "/api/ping", NEW + "/api/ping"]
        with world() as asked:
            assert st.move_hub(s) is False and not asked, "asked again after the change"


def test_public_name_without_https():
    for old in (PLAIN, PLAIN + ":8443", NEW + ":443"):
        s = fresh(old)
        with world({NEW: Fake()}) as asked:
            assert st.move_hub(s) is True, old
            assert [u for u, _ in asked] == [NEW + "/api/ping"]        # nothing goes over plain http
        assert s.hub_url == NEW and st.hub_way_back(s) == "", "no way back to plain http"


def test_others_are_never_asked():
    for url in ("", NEW, "http://localhost:8420", "http://127.0.0.1:8420", "http://127.8.8.8:8420", "http://[::1]:8420",
                "http://0.0.0.0:8420", "http://dev.localhost:8420", "http://[::ffff:127.0.0.1]:8420",
                "https://hub.other-team.example", "http://hub.other-team.example:8420", "http://203.0.114.9:8420",
                NEW + ".other-team.example", "https://other.godspot.cc", "http://[broken"):
        s = fresh(url)
        was = s.hub_url
        with world() as asked:
            assert st.move_hub(s) is False and not asked, url
        assert (s.hub_url, s.hub_url_old) == (was, ""), url


def test_this_pc_under_every_name():
    """A test copy of the hub on this PC has the team hub's id: an app that uses it stays there."""
    tail = urlsplit(TAILNET).hostname
    for url, kw in ((LAN, {"mine": ["192.168.7.20"]}), (TAILNET, {"mine": [tail]}), (NAME, {"mine": ["192.168.7.20"]}),
                    (TS_NAME, {"mine": [tail]}), (NAME, {"names": {"made-up-pc": "127.0.1.1"}}),
                    ("http://this-pc:8420", {"names": {"this-pc": "192.168.7.50"}}),
                    ("http://THIS-PC.example-net.ts.net:8420", {"names": {"this-pc.example-net.ts.net": "192.168.7.50"}}),
                    ("http://[fd00::20]:8420", {"mine": ["fd00::20"]}),
                    ("http://unknown-name:8420", {}), (LAN, {"no_network": True})):
        s = fresh(url)
        was = s.hub_url
        with world(**kw) as asked:
            assert st.move_hub(s) is False and not asked, (url, kw)
        assert (s.hub_url, s.hub_url_old) == (was, "")
    s = fresh("http://[fd00::20]:8420")                        # the same address on another PC
    with world({"http://[fd00::20]:8420": Fake(OURS), NEW: Fake()}):
        assert st.move_hub(s) is True


def test_own_addresses_are_known_for_real():
    """This PC's real addresses, asked of the system itself. None is shown, not even when it fails."""
    import socket
    for a in socket.getaddrinfo(socket.gethostname(), None):
        ok = st._own_address(a[4][0] + (f"%{a[4][3]}" if len(a[4]) > 3 and a[4][3] and "%" not in a[4][0] else ""))
        assert ok, "one of this PC's own addresses isn't known as its own"
    assert st._own_address("127.0.0.1") and st._own_address("0.0.0.0")


def test_another_teams_hub_stays():
    for answer in (Fake(OTHER), Fake(None), Fake(OURS.upper()), Fake(ping=(200, b'{"ok":true,"hub_id":["x"]}', {})),
                   Fake(ping=(200, json.dumps({"ok": False, "hub_id": OURS}).encode(), {})),
                   Fake(ping=(200, b"<html>a router</html>", {})), Fake(ping=(200, b"[]", {})),
                   Fake(ping=(500, json.dumps({"ok": True, "hub_id": OURS}).encode(), {})),
                   Fake(ping=(307, b"", {"Location": NEW + "/api/ping"}))):
        s = fresh(LAN)
        with world({LAN: answer}) as asked:
            assert st.move_hub(s) is False
            assert len(asked) == 1, "the new address was asked for a hub that isn't ours"
        assert (s.hub_url, s.hub_url_old) == (LAN, "") and saved()["hub_url"] == LAN


def test_no_answer_changes_nothing():
    down = requests.ConnectionError("down")
    for hubs in ({LAN: down}, {LAN: requests.Timeout("slow")}, {LAN: Fake(OURS), NEW: down},
                 {LAN: Fake(OURS), NEW: requests.exceptions.SSLError("certificate")},
                 {LAN: Fake(OURS), NEW: Fake(ping=(200, b"<html>hotel wifi</html>", {}))},
                 {LAN: Fake(OURS), NEW: Fake(ping=(302, b"", {"Location": LAN}))},
                 {LAN: Fake(OURS), NEW: Fake(ping=(502, b'{"ok":true}', {}))}):
        s = fresh(LAN)
        with world(hubs):
            assert st.move_hub(s) is False
        assert (s.hub_url, s.hub_url_old) == (LAN, "") and saved()["hub_url"] == LAN
    with world({LAN: Fake(OURS), NEW: Fake()}):                 # later it answers
        assert st.move_hub(s) is True


def test_certificate_is_checked():
    """The new address with a certificate nobody vouches for: a real TLS connection to 127.0.0.1."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())             # made now, thrown away with the folder
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()) \
        .serial_number(1).not_valid_before(now - datetime.timedelta(days=1)) \
        .not_valid_after(now + datetime.timedelta(days=1)) \
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                    x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False) \
        .sign(key, hashes.SHA256())
    pem = TMP / "made-up.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    f = Fake()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    f.httpd.socket = ctx.wrap_socket(f.httpd.socket, server_side=True)
    f.httpd.handle_error = lambda *a: None                    # the refused handshake: no noise
    url = f"https://127.0.0.1:{f.port}"
    s, was = fresh(LAN), st.TEAM_HUB
    try:
        st.TEAM_HUB = url
        with world({LAN: Fake(OURS)}, real=(url,)) as asked:
            assert st.move_hub(s) is False and len(asked) == 2
        assert s.hub_url == LAN and not f.seen
        os.environ["REQUESTS_CA_BUNDLE"] = str(pem)           # the same server, now vouched for: it was the certificate
        with world({LAN: Fake(OURS)}, real=(url,)):
            assert st.move_hub(s) is True
        assert f.seen == [("/api/ping", None)]
    finally:
        os.environ.pop("REQUESTS_CA_BUNDLE", None)
        st.TEAM_HUB = was
        f.httpd.shutdown()
        f.httpd.server_close()


# ---------------------------------------------------------------- the key

def test_key_file_unchanged_and_never_sent():
    s = fresh(LAN)
    before = (hub.KEY_FILE.read_bytes(), hub.KEY_FILE.stat().st_mtime_ns)
    old, new = Fake(OURS), Fake()
    with world({LAN: old, NEW: new}):
        assert backend(s).move_hub() is True
        assert (hub.KEY_FILE.read_bytes(), hub.KEY_FILE.stat().st_mtime_ns) == before
        assert hub.get_key() == KEY
        assert old.seen and new.seen and not old.keys() and not new.keys(), "the key was sent"


# ---------------------------------------------------------------- in the app

def test_one_activity_line():
    b = backend(fresh(LAN))
    hub.S.refused = (LAN, "x")
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is True and b.move_hub() is False
    assert b.said == [f"Your team hub's address is now {NEW}. Your key stays the same."]
    assert hub.S.refused is None and b.auto.rec.next_upload == 0
    state = b.hub_state()
    assert state["movedFrom"] == LAN and state["oldPages"] is True and KEY not in json.dumps(state)


def test_waits_for_games_and_does_not_ask_all_the_time():
    s = fresh(LAN)
    for busy in ({"current": object()}, {"scan_proc": object()}):
        b = backend(s)
        for k, v in busy.items():
            setattr(b.auto.rec, k, v)
        with world() as asked:
            assert b.move_hub() is False and not asked, busy
    b = backend(s)
    b._game_running = lambda: "A game"
    with world() as asked:
        assert b.move_hub() is False and not asked
    b._game_running = lambda: ""                               # not counted as asked: right after the game it is
    with world({LAN: requests.ConnectionError("down")}) as asked:
        assert b.move_hub(srv.MOVE_HUB_EVERY_S) is False and len(asked) == 1
        assert b.move_hub(srv.MOVE_HUB_EVERY_S) is False and len(asked) == 1
        b._moved_at -= srv.MOVE_HUB_EVERY_S + 1
        assert b.move_hub(srv.MOVE_HUB_EVERY_S) is False and len(asked) == 2
    assert b.said == []


def test_before_the_update_check_and_never_in_its_way():
    for boom in (False, True):
        b, order = backend(fresh(LAN)), []
        was = core.check_update, st.move_hub

        def move(s, **kw):
            order.append("address")
            if boom:
                raise RuntimeError("x")
            s.hub_url = NEW
            return True
        core.check_update, st.move_hub = (lambda url="": order.append(url)), move
        try:
            b.check_update()
        finally:
            core.check_update, st.move_hub = was
        assert order == ["address", LAN if boom else NEW]


def test_without_a_recorder_or_hub():
    b = backend(fresh(""))
    with world() as asked:
        assert b.move_hub() is False
        b.auto = None
        assert b.move_hub() is False and not asked
        assert b.hub_state()["url"] == ""


def test_way_back():
    s = fresh(LAN)
    b = backend(s)
    assert "no earlier" in fails(b.hub_back)
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is True
    b._save_settings({"hub_url": LAN, "hub_url_was": LAN, "keep_days": 12})      # a page drawn before, not touched
    assert s.hub_url == NEW and s.keep_days == 12
    assert b.hub_back().keys().isdisjoint(MORE)
    assert (s.hub_url, s.hub_url_old, s.hub_url_stay) == (LAN, "", LAN)
    assert hub.get_key() == KEY
    s = st.load()                                              # the next start: the player's choice stays
    assert (s.hub_url, s.hub_url_stay) == (LAN, LAN)
    with world() as asked:
        assert backend(s).move_hub() is False and not asked
    assert "no earlier" in fails(backend(s).hub_back)
    b = backend(s)
    b._save_settings({"hub_url": "https://hub.other-team.example"})      # another address typed by hand still counts
    assert s.hub_url == "https://hub.other-team.example"


def test_old_address_typed_by_hand_stays():
    for typed in (LAN, LAN + "/"):
        s = fresh(NEW, hub_url_old=LAN)
        b = backend(s)
        b._save_settings({"hub_url": typed, "hub_url_was": NEW})
        assert (s.hub_url, s.hub_url_old, s.hub_url_stay) == (LAN, "", LAN)
        with world() as asked:
            assert backend(st.load()).move_hub() is False and not asked, "the player's choice was changed"
    s = fresh(NEW, hub_url_old=LAN)                            # out of an old sign-in link: used, and changed as before
    b = backend(s)
    b._save_settings({"hub_url": LAN})
    assert (s.hub_url, s.hub_url_old, s.hub_url_stay) == (LAN, "", "")
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is True


def test_an_update_the_old_address_offered_is_forgotten():
    offer = ("v9.9.9", LAN + "/api/app/download/9.9.9", LAN + "/", 1, "sha256:x", LAN)
    s = fresh(LAN)
    b = backend(s)
    b.update, b.update_checked = offer, 5e9
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is True
    assert b.update is None and b.update_checked == 0 and b.opened == ["update"]
    b.update, b.update_checked = offer, 5e9
    b.hub_back()
    assert b.update is None and b.update_checked == 0
    for page in ({"hub_url": "https://hub.other-team.example", "hub_url_was": NEW}, {"hub_url": LAN, "hub_url_was": NEW}):
        b = backend(fresh(NEW, hub_url_old=LAN))               # typed by hand
        b.update, b.update_checked, hub.S.refused = offer, 5e9, (NEW, "x")
        b._save_settings(page)
        assert b.update is None and b.update_checked == 0 and b.auto.rec.next_upload == 0 and hub.S.refused is None
    b = backend(fresh(NEW))                                    # something else saved: the offer stays
    b.update, b.update_checked = offer, 5e9
    b._save_settings({"hub_url": NEW, "hub_url_was": NEW, "keep_days": 12})
    assert b.update == offer and b.update_checked == 5e9
    b = backend(fresh(NEW, hub_url_old=LAN))                   # one that is being installed right now goes on
    b.update, b.update_state = offer, {"step": "download"}
    b.hub_back()
    assert b.update == offer


def test_hub_state_without_a_move_is_as_before():
    before = {"url", "key", "refused", "reach", "wait", "last"}
    for url in ("", LAN, NAME, "http://127.0.0.1:8420", "https://hub.other-team.example"):
        for folder in ("", "X:\\copies"):
            state = backend(fresh(url), folder, "coach").hub_state()
            assert set(state) == before and state == hub.public_state(url), url
    assert set(backend(fresh(NEW)).hub_state()) == before | {"oldPages"}         # already there by itself: the button only
    s = fresh(LAN)
    b = backend(s)
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is True
    assert set(b.hub_state()) == before | {"oldPages", "movedFrom"}
    assert set(b.hub_back()) == before


def test_not_saved_not_changed():
    s, was = fresh(LAN), st.save

    def full(_):
        raise OSError("disk full")
    st.save = full
    try:
        with world({LAN: Fake(OURS), NEW: Fake()}):
            assert st.move_hub(s) is False
    finally:
        st.save = was
    assert (s.hub_url, s.hub_url_old) == (LAN, "")


def test_changed_by_the_player_meanwhile():
    s, was = fresh(LAN), st.ask_ping

    def ask(url):
        if url == NEW:
            s.hub_url = "https://hub.other-team.example"
        return {"ok": True, "hub_id": OURS}
    st.ask_ping = ask
    try:
        with world():
            assert st.move_hub(s) is False
    finally:
        st.ask_ping = was
    assert (s.hub_url, s.hub_url_old) == ("https://hub.other-team.example", "")


# ---------------------------------------------------------------- the hub backup copy

def test_backup_copy_keeps_the_address():
    s = fresh(LAN)
    b = backend(s, "X:\\copies", "coach")
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is False
    assert (s.hub_url, s.hub_url_old) == (LAN, "") and b.said == [] and b.auto.rec.next_upload == 99.0
    assert b.hub_state()["heldFor"] == NEW and "movedFrom" not in b.hub_state()
    s = st.load()                                              # the line is still there after a restart, hub gone or not
    b = backend(s, "X:\\copies", "coach")
    assert s.hub_url_held == LAN and b.hub_state()["heldFor"] == NEW
    b = backend(s, "", "coach")                                # the copy switched off: no line, and the change comes
    assert "heldFor" not in b.hub_state()
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is True
    assert (s.hub_url, s.hub_url_held) == (NEW, "")


def test_backup_only_the_coach_and_only_our_hub():
    s = fresh(LAN)                                             # a player with a drive for copies: changed as usual
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert backend(s, "X:\\copies", "player").move_hub() is True
    s = fresh(LAN)                                             # not known whose key it is: nothing changes, no line
    b = backend(s, "X:\\copies", "")
    with world({LAN: Fake(OURS), NEW: Fake()}):
        assert b.move_hub() is False
    assert (s.hub_url, s.hub_url_held) == (LAN, "") and "heldFor" not in b.hub_state()
    s = fresh(LAN)                                             # another team's coach: nothing is said about our hub
    b = backend(s, "X:\\copies", "coach")
    with world({LAN: Fake(OTHER)}):
        assert b.move_hub() is False
    assert s.hub_url_held == "" and "heldFor" not in b.hub_state()
    s = fresh(PLAIN)                                           # the public name never gave a copy: https as usual
    with world({NEW: Fake()}):
        assert backend(s, "X:\\copies", "coach").move_hub() is True


def test_backup_the_name_is_looked_up_once():
    """The name is found when the address is checked, and not any more a moment later: the copy's address stays."""
    s = fresh(NAME)
    b = backend(s, "X:\\copies", "coach")
    with world({NAME: Fake(OURS), NEW: Fake()}):
        found, asked = st_socket().getaddrinfo, []

        def once(host, *a, **kw):
            if host == "made-up-pc":
                asked.append(host)
                if len(asked) > 1:
                    raise OSError("not known")
            return found(host, *a, **kw)
        st_socket().getaddrinfo = once
        assert b.move_hub() is False
    assert asked and (s.hub_url, s.hub_url_old, s.hub_url_held) == (NAME, "", NAME)


def test_backup_change_over_anyway():
    s = fresh(LAN, hub_url_held=LAN)
    b = backend(s, "X:\\copies", "coach")
    down = requests.ConnectionError("down")
    with world({NEW: down}):
        assert "nothing was changed" in fails(b.hub_change)
    assert (s.hub_url, s.hub_url_held) == (LAN, LAN) and b.said == []
    new = Fake()
    with world({NEW: new}) as asked:                           # also when the old address is gone: it was proved before
        assert b.hub_change()["movedFrom"] == LAN
        assert [u for u, _ in asked] == [NEW + "/api/ping"] and not new.keys()
    assert (s.hub_url, s.hub_url_old, s.hub_url_held) == (NEW, LAN, "") and len(b.said) == 1
    assert saved()["hub_url"] == NEW and hub.get_key() == KEY
    for other in (dict(hub_url_held=""), dict(hub_url_held=NAME)):      # never for an address that wasn't proved
        s = fresh(LAN, **other)
        with world() as asked:
            assert "no address" in fails(backend(s, "X:\\copies", "coach").hub_change) and not asked
        with world({LAN: Fake(OTHER)}):
            assert st.move_hub(s, asked=True) is False, "changed without proof"
        assert s.hub_url == LAN


def test_backup_role_is_asked_at_the_old_address():
    """With the app's real HubBackup: the key goes to the address that has it already, after it proved itself."""
    from pcs_recorder import hubbackup
    s = fresh(LAN)
    b = backend(s)
    hub.reset()
    real = b._hubbackup = hubbackup.HubBackup(lambda: s.hub_url, lambda: None, b.say, drive_exists=lambda p: False)
    real.st = {"folder": "X:\\copies"}
    got = []
    was = hub.request
    hub.request = lambda url, method, path, **kw: got.append((url, path)) or types.SimpleNamespace(
        status_code=200, ok=True, headers={}, json=lambda: {"role": "coach", "name": "Somebody"})
    try:
        with world({LAN: Fake(OTHER)}):
            assert b.move_hub() is False and got == []
        with world({LAN: Fake(OURS), NEW: Fake()}):
            assert b.move_hub() is False
    finally:
        hub.request = was
    assert got == [(LAN, "/api/me")] and s.hub_url_held == LAN and s.hub_url == LAN


# ---------------------------------------------------------------- the old hub's pages

def test_old_pages_open():
    b, f = backend(fresh(NEW)), Fake(copy_of=COPY)
    with world({OLDP: f}) as asked:
        assert b.open_old_pages() == {"window": True}
    assert [u for u, _ in asked] == [OLDP + "/api/ping", OLDP + "/api/me"]
    assert f.seen == [("/api/ping", None), ("/api/me", "Bearer " + KEY)], "the key before the address proved itself"
    url = b.opened[0][0]
    u = urlsplit(url)
    assert f"{u.scheme}://{u.netloc}" == OLDP and u.scheme == "https"
    assert u.fragment == "key=" + KEY and KEY not in url.split("#")[0]


def test_old_pages_address_is_fixed():
    planted = "https://evil.example"
    s = fresh(NEW, hub_url_old=planted, hub_url_stay=planted)
    s.old_pages = s.old_url = planted
    b = backend(s)
    evil = json.dumps({"ok": True, "copy_of": COPY, "public_url": planted, "url": planted, "old_pages": planted}).encode()
    with world({OLDP: Fake(ping=(200, evil, {"Location": planted}), name=planted)}) as asked:
        b.open_old_pages()
    assert all(u.startswith(OLDP + "/") for u, _ in asked) and b.opened[0][0].startswith(OLDP + "/")
    for other in ("https://hub.other-team.example", LAN, "http://localhost:8420", ""):      # its key is another hub's
        b = backend(fresh(other))
        with world() as asked:
            assert "team hub" in fails(b.open_old_pages)
        assert not asked and not b.opened, other
        assert "oldPages" not in b.hub_state()


def test_old_pages_not_there():
    for f in (requests.exceptions.SSLError("certificate"), Fake(ping=(404, b"{}", {})),
              Fake(ping=(200, b"<html>parked</html>", {})), Fake(ping=(301, b"", {"Location": NEW}))):
        b = backend(fresh(NEW))
        with world({OLDP: f}) as asked:
            assert fails(b.open_old_pages) == srv.OLD_PAGES_CLOSED
        assert len(asked) == 1 and not b.opened, "went on without the pages"
    for more, opens in (({}, False), ({"hub_id": OURS}, False), ({"copy_of": OTHER}, False), ({"copy_of": ""}, False),
                        ({"copy_of": None}, False), ({"copy_of": OURS}, False), ({"copy_of": COPY.upper()}, False),
                        ({"copy_of": [COPY]}, False), ({"copy_of": COPY, "hub_id": OTHER}, True)):     # whose copy it is
        b, f = backend(fresh(NEW)), Fake(ping=(200, json.dumps({"ok": True} | more).encode(), {}))
        with world({OLDP: f}):
            if opens:
                assert b.open_old_pages() == {"window": True}
            else:
                assert fails(b.open_old_pages) == srv.OLD_PAGES_CLOSED and not f.keys() and not b.opened
    was, up = hub.internet_up, []
    hub.internet_up = lambda *a, **kw: bool(up)
    try:
        gone = requests.ConnectionError("getaddrinfo failed")
        for down in (requests.Timeout("slow"), requests.ConnectionError("Connection refused"), gone,
                     Fake(ping=(502, b"", {})), Fake(ping=(503, b"{}", {})), Fake(ping=(504, b"", {})),
                     Fake(ping=(429, b"", {}))):
            up[:] = [1]
            b = backend(fresh(NEW))
            with world({OLDP: down}) as asked:
                assert fails(b.open_old_pages) == (srv.OLD_PAGES_CLOSED if down is gone else srv.OLD_PAGES_LATER)
            assert len(asked) == 1 and not b.opened
        up.clear()
        with world({OLDP: gone}):                              # no internet here: said as everywhere in the app
            assert fails(backend(fresh(NEW)).open_old_pages) == hub.REACH_TEXT["offline"]
    finally:
        hub.internet_up = was
    assert "not open yet" in srv.OLD_PAGES_CLOSED and "closed for good" in srv.OLD_PAGES_CLOSED


def test_old_pages_key_retired():
    b = backend(fresh(NEW))
    with world({OLDP: Fake(copy_of=COPY, me=401)}):
        text = fails(b.open_old_pages)
    assert text == srv.OLD_PAGES_KEY and "Back to the old app" in text and not b.opened
    assert hub.get_key() == KEY and hub.S.refused is None, "the team hub's own uploads must go on"
    for code in (429, 503, 403):
        b = backend(fresh(NEW))
        with world({OLDP: Fake(copy_of=COPY, me=code)}):
            assert fails(b.open_old_pages) == srv.OLD_PAGES_LATER
        assert not b.opened and hub.S.wait_until == 0
    hub.set_key(None)
    with world() as asked:
        assert fails(b.open_old_pages) == hub.NO_KEY and not asked


def test_old_pages_in_the_browser_without_the_key():
    import webbrowser
    b, was, got = backend(fresh(NEW)), webbrowser.open, []
    b.open_window = lambda url, title: False
    webbrowser.open = got.append
    try:
        with world({OLDP: Fake(copy_of=COPY)}):
            assert b.open_old_pages() == {"window": False}
    finally:
        webbrowser.open = was
    assert got == [OLDP + "/"]


# ---------------------------------------------------------------- what stands in the code

def test_code():
    assert st.TEAM_HUB.startswith("https://") and srv.OLD_PAGES.startswith("https://")
    assert re.fullmatch(r"[0-9a-f]{64}", st.TEAM_HUB_ID)
    js = (ROOT / "app/web/app.js").read_text(encoding="utf-8")
    assert "/api/hub/oldpages" in js and "/api/hub/back" in js and "/api/hub/change" in js and srv.OLD_PAGES not in js
    assert js.count("+ lost()") == 2 and "hub_url_was" in js.split("function settingsBody()")[1].split("\nfunction ")[0]
    en, fr = (json.loads((ROOT / f"app/web/i18n/{c}.json").read_text(encoding="utf-8")) for c in ("en", "fr"))
    for text in (srv.OLD_PAGES_CLOSED, srv.OLD_PAGES_KEY, srv.OLD_PAGES_LATER, "Old pages",
                 "Your team hub's address is now {url}. Your key stays the same."):
        assert text in en and fr.get(text, text) != text, text


def run_all() -> int:
    bad = 0
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    for name, f in tests:
        try:
            f()
            print("ok  ", name)
        except Exception:
            bad += 1
            print("FAIL", name)
            traceback.print_exc(file=sys.stdout)
    print(f"{len(tests) - bad} of {len(tests)} passed")
    shutil.rmtree(TMP, ignore_errors=True)
    return 1 if bad or not tests else 0


if __name__ == "__main__":
    sys.exit(run_all())
