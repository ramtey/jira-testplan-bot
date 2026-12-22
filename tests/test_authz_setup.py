"""n38 setup slice: ``testplan authz-check --preflight``, ``--dry-run`` before
object ids exist, ``--sample-report``, and ``testplan authz-setup`` (Keychain
token store, object ids, protected identities).

No test touches the network or the real Keychain: ``security``, ``pbpaste`` and
``pbcopy`` are fake runners, and every file lives in tmp_path.
"""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import time

import pytest
import yaml
from typer.testing import CliRunner

from src.app import authz_check as ac
from src.app import authz_setup as setup
from src.cli.main import app

HOST = "integ-app.example.com"
ISSUER = "https://id-integ.example.com/oauth2/abc"
ISSUER_TWO = "https://two-integ.example.com"


def jwt(**claims) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    claims.setdefault("iss", ISSUER)
    claims.setdefault("exp", int(time.time()) + 3600)
    return f"{b64({'alg': 'RS256'})}.{b64(claims)}.c2lnbmF0dXJl"


TOKEN_A = jwt(sub="sec-pair-a", email="sec.pair.a@corp.test")
TOKEN_B = jwt(sub="sec-pair-b", email="sec.pair.b@corp.test")
TOKEN_A_TWO = jwt(iss=ISSUER_TWO, sub="sec-pair-a", email="sec.pair.a@corp.test")
PROTECTED = [{"alias": "shared-agent", "fields": [], "identities": ["qa.shared@corp.test"]}]

TARGETS_TEXT = f"""\
# local targets (test copy)
allowed_hosts: [{HOST}]
products:
  one:
    display: One
    token_issuers: ["{ISSUER}"]
  two:
    display: Two
    token_issuers: ["{ISSUER_TWO}"]
    keychain: {{a: "tpb-authz:account-a:two", b: "tpb-authz:account-b:two"}}
routes:
  # two routes read the same object of product one
  - {{id: one-read, product: one, title: Read, method: GET,
     url: "https://{HOST}/v1/things/{{b_object_id}}",
     b_object_id: REPLACE-B-thing-id}}   # keep this comment
  - {{id: one-pdf, product: one, title: PDF, method: GET,
     url: "https://{HOST}/v1/things/{{b_object_id}}/pdf",
     b_object_id: REPLACE-B-thing-id}}
  - id: two-read
    product: two
    title: Two read
    url: "https://{HOST}/v2/items/{{b_object_id}}"
    b_object_id: REPLACE-B-item-id    # block style
    object_id_pattern: "[0-9]+"
"""


class FakeMac:
    """The login Keychain and clipboard, as a fake subprocess runner."""

    def __init__(self, items=None, clipboard=""):
        self.items = dict(items or {})
        self.clipboard = clipboard
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), kw.get("input")))
        if cmd[0] == "pbpaste":
            return subprocess.CompletedProcess(cmd, 0, self.clipboard, "")
        if cmd[0] == "pbcopy":
            self.clipboard = kw.get("input") or ""
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert cmd[0] == "security"
        if cmd[1] == "find-generic-password":
            svc = cmd[cmd.index("-s") + 1]
            if svc not in self.items:
                return subprocess.CompletedProcess(cmd, 44, "", "not found")
            return subprocess.CompletedProcess(cmd, 0, (self.items[svc] + "\n") if "-w" in cmd else "attrs\n", "")
        if cmd[1] == "-i":
            words = (kw.get("input") or "").split()
            assert words[0] == "add-generic-password" and "-U" in words
            self.items[words[words.index("-s") + 1]] = words[words.index("-w") + 1]
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(cmd)

    def argv_text(self) -> str:
        return " ".join(" ".join(c) for c, _ in self.calls)


_REAL_RUN = subprocess.run


@pytest.fixture(autouse=True)
def no_real_keychain_or_clipboard(monkeypatch):
    """Any real `security`, `pbpaste` or `pbcopy` call fails the test: these
    tests must never touch the login Keychain or the clipboard."""
    def guard(cmd, *a, **kw):
        if cmd and str(cmd[0]) in ("security", "pbpaste", "pbcopy"):
            raise AssertionError(f"real {cmd[0]} call in a test")
        return _REAL_RUN(cmd, *a, **kw)
    monkeypatch.setattr(subprocess, "run", guard)


@pytest.fixture
def files(tmp_path):
    t = tmp_path / "targets.yaml"
    t.write_text(TARGETS_TEXT)
    os.chmod(t, 0o600)
    p = tmp_path / "protected.json"
    p.write_text(json.dumps({"_comment": "keep me", "accounts": [
        {"alias": "shared-agent", "fields": [], "identities": ["qa.shared@corp.test"]},
        {"alias": "shared-broker", "fields": ["licenseNumber"]}]}, indent=2))
    return t, p


def _fill_objects(t):
    setup.set_object_id(t, "one-read", "obj-1")
    setup.set_object_id(t, "one-pdf", "obj-1")
    setup.set_object_id(t, "two-read", "42")


ALL_TOKENS = {"tpb-authz:account-a": TOKEN_A, "tpb-authz:account-b": TOKEN_B,
              "tpb-authz:account-a:two": TOKEN_A_TWO,
              "tpb-authz:account-b:two": jwt(iss=ISSUER_TWO, sub="sec-pair-b", email="sec.pair.b@corp.test")}


# --- preflight ---------------------------------------------------------------------------


def test_preflight_lists_every_gap_with_its_fix(files):
    t, p = files
    mac = FakeMac()
    items = setup.preflight(t, str(p), run=mac, load_protected=lambda _: json.loads(p.read_text())["accounts"])
    gaps = [i for i in items if i.status == "gap"]
    fixes = [i.fix for i in gaps]
    warns = [i for i in items if i.status == "warn"]
    # objects grouped by product + placeholder: one id, one command
    assert "testplan authz-setup object one-read,one-pdf <id>" in fixes
    assert "testplan authz-setup object two-read <id>" in fixes
    # every Keychain item, by name, with the right --product flag
    assert "testplan authz-setup token --account a --from-clipboard" in fixes
    assert "testplan authz-setup token --account b --product two --from-clipboard" in fixes
    # a protected account with no identities warns (--go refuses), not a gap
    assert [w.fix for w in warns] == ["testplan authz-setup identity shared-broker <login email>"]
    assert "--go refuses until listed" in warns[0].what
    assert len(gaps) == 2 + 4
    assert any("go token: none until" in i.what for i in items)
    # Keychain read by name only: never -w, never a write
    assert all("-w" not in c and c[1] == "find-generic-password" for c, _ in mac.calls)
    assert "\n".join(setup.render(items)).endswith("6 gap(s); nothing can run until 0")


def test_preflight_ready_prints_todays_go_token(files):
    t, p = files
    _fill_objects(t)
    setup.add_identity(p, "shared-broker", "qa.broker@corp.test")
    from src.app import account_guard
    items = setup.preflight(t, str(p), run=FakeMac(ALL_TOKENS), load_protected=account_guard.load_accounts)
    assert [i for i in items if i.status == "gap"] == []
    plan = ac.build_plan(ac.load_targets(t))
    assert any(plan.go_token(ac.pt_today()) in i.what for i in items)
    assert setup.render(items)[-1].startswith("0 gap(s); ready")


def test_preflight_check_tokens_decodes_locally_and_never_prints(files):
    t, p = files
    _fill_objects(t)
    prot = lambda _: PROTECTED  # noqa: E731
    items = setup.preflight(t, str(p), run=FakeMac(ALL_TOKENS), check_tokens=True, load_protected=prot)
    text = "\n".join(setup.render(items))
    assert "one tokens A #" in text and "two tokens A #" in text and "min left" in text
    assert all(tok not in text for tok in ALL_TOKENS.values())
    # same account under A and B
    same = dict(ALL_TOKENS, **{"tpb-authz:account-b": TOKEN_A})
    items = setup.preflight(t, str(p), run=FakeMac(same), check_tokens=True, load_protected=prot)
    assert any(i.status == "warn" and "one: tokens A and B are the same account" in i.what for i in items)
    assert not [i for i in items if i.status == "gap"]
    assert "1 identity warning(s): --dry-run works, but --go refuses" in setup.render(items)[-1]
    # an unknown identity (a protected account lists none) warns per slot
    loose = lambda _: PROTECTED + [{"alias": "ALPHA", "fields": []}]  # noqa: E731
    items = setup.preflight(t, str(p), run=FakeMac(ALL_TOKENS), check_tokens=True, load_protected=loose)
    slot_warns = [i.what for i in items if i.status == "warn" and i.what.startswith("slot ")]
    assert any(w.startswith("slot tpb-authz:account-a (one account A): identity unconfirmed") for w in slot_warns)
    assert not [i for i in items if i.status == "gap"] and "one tokens A #" not in "\n".join(setup.render(items))
    # expired, and a protected shared login
    bad = dict(ALL_TOKENS, **{"tpb-authz:account-a": jwt(sub="x", exp=int(time.time()) - 10),
                             "tpb-authz:account-b": jwt(sub="y", email="qa.shared@corp.test")})
    items = setup.preflight(t, str(p), run=FakeMac(bad), check_tokens=True, load_protected=prot)
    whats = " | ".join(i.what for i in items if i.status == "gap")
    assert "expires in 0 min" in whats and "protected shared account shared-agent" in whats


def test_preflight_without_targets_file(tmp_path):
    items = setup.preflight(tmp_path / "nope.yaml", None, run=FakeMac(), load_protected=lambda _: PROTECTED)
    assert len(items) == 1 and items[0].status == "gap" and items[0].fix.startswith("cp securitytests/")


def test_preflight_flags_loose_file_mode_and_kill_switch(files, tmp_path, monkeypatch):
    t, p = files
    os.chmod(t, 0o644)
    monkeypatch.setenv("AUTHZ_STOP_FILE", str(tmp_path / "STOP"))
    (tmp_path / "STOP").touch()
    items = setup.preflight(t, str(p), run=FakeMac(), load_protected=lambda _: PROTECTED)
    fixes = [i.fix for i in items if i.status == "gap"]
    assert f"chmod 600 {t}" in fixes and f"rm {tmp_path / 'STOP'}" in fixes


def test_preflight_cli_exit_codes(files, monkeypatch):
    t, p = files
    monkeypatch.setattr(setup, "keychain_has", lambda svc, run=None: svc in ALL_TOKENS)
    monkeypatch.setattr(ac, "make_client", lambda: (_ for _ in ()).throw(AssertionError("no network")))
    base = ["authz-check", "--preflight", "--targets-file", str(t), "--protected-accounts-file", str(p)]
    r = CliRunner().invoke(app, base)
    assert r.exit_code == 2 and "fix: testplan authz-setup object one-read,one-pdf <id>" in r.output
    _fill_objects(t)
    setup.add_identity(p, "shared-broker", "qa.broker@corp.test")
    r = CliRunner().invoke(app, base)
    assert r.exit_code == 0, r.output
    assert "go token for today" in r.output


# --- dry run before setup, and the sample report -----------------------------------------------


def test_dry_run_works_before_object_ids_and_has_no_go_token(files, monkeypatch):
    t, _ = files
    monkeypatch.setattr(ac, "make_client", lambda: (_ for _ in ()).throw(AssertionError("no network")))
    monkeypatch.setattr(ac, "read_keychain", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no keychain")))
    r = CliRunner().invoke(app, ["authz-check", "--targets-file", str(t), "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "one-read [One] Read (object id NOT SET)" in r.output
    assert f" 1. GET https://{HOST}/v1/things/{{b_object_id}}  as account B; expect 2xx (control)" in r.output
    assert " 9. GET" in r.output and "10. GET" not in r.output
    assert "approval: none yet; 3 route(s) need an object id" in r.output and "--go go-authz" not in r.output


def test_preview_plan_cannot_be_approved_or_run(files):
    t, _ = files
    config = ac.load_targets(t)
    plan = ac.build_plan(config, preview=True)
    assert plan.missing_objects == ["one-read", "one-pdf", "two-read"]
    assert ac.UNSET_OBJECT in plan.routes[0].url
    with pytest.raises(ac.Refused, match="no go token"):
        plan.go_token("20261218")
    with pytest.raises(ac.Refused, match="authz-setup object one-read"):
        ac.build_plan(config)
    r = CliRunner().invoke(app, ["authz-check", "--targets-file", str(t), "--go", "x", "--heads-up-sent"])
    assert r.exit_code == 2 and "b_object_id is unset" in r.output


def test_sample_report_renders_both_formats_without_sending(files, monkeypatch):
    t, _ = files
    _fill_objects(t)
    monkeypatch.setattr(ac, "make_client", lambda: (_ for _ in ()).throw(AssertionError("no network")))
    r = CliRunner().invoke(app, ["authz-check", "--targets-file", str(t), "--dry-run", "--sample-report"])
    assert r.exit_code == 0, r.output
    assert "--go go-authz-" in r.output
    assert "# Authz pair check (integ)" in r.output and "| one-read (GET " in r.output
    assert '"check": "authz-pair"' in r.output and '"route": "two-read"' in r.output
    assert "made-up observations" in r.output


# --- token store ---------------------------------------------------------------------------------


def test_store_token_goes_over_stdin_never_argv(files):
    t, _ = files
    mac = FakeMac({"tpb-authz:account-b": TOKEN_B})
    facts = setup.store_token(ac.load_targets(t), which="a", product=None, token=f"Bearer {TOKEN_A}\n",
                              protected=PROTECTED, run=mac)
    assert mac.items["tpb-authz:account-a"] == TOKEN_A
    assert facts["service"] == "tpb-authz:account-a" and facts["products"] == ["one"]
    assert TOKEN_A not in mac.argv_text()
    assert any(c == ["security", "-i"] and TOKEN_A in (inp or "") for c, inp in mac.calls)
    assert TOKEN_A not in json.dumps(facts)


def test_store_token_per_product_service(files):
    t, _ = files
    mac = FakeMac()
    facts = setup.store_token(ac.load_targets(t), which="a", product="two", token=TOKEN_A_TWO,
                              protected=PROTECTED, run=mac)
    assert facts["service"] == "tpb-authz:account-a:two" and set(mac.items) == {"tpb-authz:account-a:two"}
    # product two's issuer is not product one's
    with pytest.raises(ac.Refused, match="not a listed non-prod issuer"):
        setup.store_token(ac.load_targets(t), which="a", product=None, token=TOKEN_A_TWO, protected=PROTECTED,
                          run=FakeMac())


@pytest.mark.parametrize("token,why", [
    ("", "no token"),
    ("not-a-jwt", "not a JWT"),
    ("a.b.c d", "not a JWT"),
    (jwt(sub="x") + "x" * setup.MAX_TOKEN_CHARS, "at most"),
    (jwt(iss="https://id-prod.example.com", sub="x"), "production"),
    (jwt(sub="x", exp=int(time.time()) + 60), "refresh it"),
    (jwt(sub="x", email="qa.shared@corp.test"), "protected shared account"),
])
def test_store_token_refuses(files, token, why):
    t, _ = files
    mac = FakeMac()
    with pytest.raises(ac.Refused, match=why) as e:
        setup.store_token(ac.load_targets(t), which="a", product=None, token=token, protected=PROTECTED, run=mac)
    assert not mac.items
    if len(token) > 8:
        assert token not in str(e.value)


def test_store_token_warns_on_the_other_accounts_identity(files):
    """Mismatch (same account as the other letter): stored with a warning;
    authz-check --go refuses the pair (test_authz_check)."""
    t, _ = files
    mac = FakeMac({"tpb-authz:account-b": TOKEN_A})
    facts = setup.store_token(ac.load_targets(t), which="a", product=None, token=TOKEN_A, protected=PROTECTED,
                              run=mac)
    assert mac.items["tpb-authz:account-a"] == TOKEN_A
    assert len(facts["warnings"]) == 1 and "same account as the one stored for B" in facts["warnings"][0]


def test_store_token_unknown_identity_is_stored_with_a_warning(files):
    """A protected account with no identities (ALPHA on 2026-12-21) used to
    block every token; now the token is stored and the gap is a warning."""
    t, _ = files
    loose = PROTECTED + [{"alias": "ALPHA", "fields": []}]
    mac = FakeMac()
    facts = setup.store_token(ac.load_targets(t), which="a", product=None, token=TOKEN_A, protected=loose, run=mac)
    assert mac.items["tpb-authz:account-a"] == TOKEN_A
    assert any("ALPHA list no identities" in w for w in facts["warnings"])
    assert TOKEN_A not in json.dumps(facts)
    # no identity claim at all: stored, warned
    anon = jwt(name="display only")
    facts = setup.store_token(ac.load_targets(t), which="b", product=None, token=anon, protected=PROTECTED,
                              run=mac)
    assert mac.items["tpb-authz:account-b"] == anon and "no identity claim" in facts["warnings"][0]
    # a protected login is still refused, even with an unknown account listed
    with pytest.raises(ac.Refused, match="protected shared account shared-agent"):
        setup.store_token(ac.load_targets(t), which="a", product=None, token=jwt(email="qa.shared@corp.test"),
                          protected=loose, run=FakeMac())
    with pytest.raises(ac.Refused, match="no protected accounts"):
        setup.store_token(ac.load_targets(t), which="a", product=None, token=TOKEN_A, protected=[], run=FakeMac())


def test_store_token_refuses_bad_account_unknown_product_and_unread_service(files):
    t, _ = files
    config = ac.load_targets(t)
    with pytest.raises(ac.Refused, match="a or b"):
        setup.store_token(config, which="c", product=None, token=TOKEN_A, protected=PROTECTED, run=FakeMac())
    with pytest.raises(ac.Refused, match="unknown product"):
        setup.store_token(config, which="a", product="nope", token=TOKEN_A, protected=PROTECTED, run=FakeMac())
    config["products"]["one"]["keychain"] = {"a": "tpb-authz:account-a:one", "b": "tpb-authz:account-b:one"}
    with pytest.raises(ac.Refused, match="no product reads tpb-authz:account-a; pass --product"):
        setup.store_token(config, which="a", product=None, token=TOKEN_A, protected=PROTECTED, run=FakeMac())


def test_store_token_checks_the_read_back(files):
    t, _ = files

    class Lossy(FakeMac):
        def __call__(self, cmd, **kw):
            res = super().__call__(cmd, **kw)
            if cmd[:2] == ["security", "-i"]:
                self.items["tpb-authz:account-a"] = self.items["tpb-authz:account-a"][:100]
            return res
    with pytest.raises(ac.Refused, match="reads back different"):
        setup.store_token(ac.load_targets(t), which="a", product=None, token=TOKEN_A, protected=PROTECTED,
                          run=Lossy())


def test_token_cli_from_stdin_and_clipboard_never_prints(files, monkeypatch):
    t, p = files
    mac = FakeMac(clipboard=TOKEN_B + "\n")
    monkeypatch.setattr(subprocess, "run", mac)
    monkeypatch.setattr(setup, "_load_protected", lambda path: PROTECTED)
    base = ["authz-setup", "token", "--targets-file", str(t)]
    r = CliRunner().invoke(app, base + ["--account", "a"], input=TOKEN_A + "\n")
    assert r.exit_code == 0, r.output
    assert "Stored account A under tpb-authz:account-a (used by one)" in r.output and TOKEN_A not in r.output
    r = CliRunner().invoke(app, base + ["--account", "b", "--from-clipboard"])
    assert r.exit_code == 0, r.output
    assert mac.items["tpb-authz:account-b"] == TOKEN_B and mac.clipboard == "" and "Clipboard emptied" in r.output
    assert TOKEN_B not in r.output
    r = CliRunner().invoke(app, base + ["--account", "a"], input="garbage\n")
    assert r.exit_code == 2 and "REFUSED: that is not a JWT" in r.output


def test_token_cli_unknown_identity_stores_with_warning(files, monkeypatch, capsys):
    t, _ = files
    mac = FakeMac()
    monkeypatch.setattr(subprocess, "run", mac)
    monkeypatch.setattr(setup, "_load_protected", lambda path: PROTECTED + [{"alias": "ALPHA", "fields": []}])
    r = CliRunner().invoke(app, ["authz-setup", "token", "--targets-file", str(t), "--account", "a"],
                           input=TOKEN_A + "\n")
    assert r.exit_code == 0, r.output
    assert mac.items["tpb-authz:account-a"] == TOKEN_A
    assert "Stored account A under tpb-authz:account-a" in r.output
    assert "WARNING: protected account(s) ALPHA list no identities" in r.output
    assert "WARNING: authz-check --go will refuse slot tpb-authz:account-a until this is fixed." in r.output
    assert TOKEN_A not in r.output + "".join(capsys.readouterr())


def _token_file(tmp_path, text, mode=0o600, name="tok.txt"):
    f = tmp_path / name
    f.write_text(text)
    os.chmod(f, mode)
    return f


def test_read_token_file(tmp_path):
    good = _token_file(tmp_path, f"  {TOKEN_A}\r\n\n")
    assert setup.read_token_file(good) == TOKEN_A
    assert setup.read_token_file(_token_file(tmp_path, TOKEN_A, 0o400, "ro.txt")) == TOKEN_A
    cases = [(_token_file(tmp_path, TOKEN_A, 0o644, "loose.txt"), "mode 644"),
             (_token_file(tmp_path, TOKEN_A, 0o640, "group.txt"), "mode 640"),
             (tmp_path / "missing.txt", "no token file"),
             (_token_file(tmp_path, "x" * (setup.MAX_TOKEN_FILE_BYTES + 1), 0o600, "big.txt"), "one token")]
    link = tmp_path / "link.txt"
    link.symlink_to(good)
    cases.append((link, "not a regular file"))
    for path, why in cases:
        with pytest.raises(ac.Refused, match=why) as e:
            setup.read_token_file(path)
        assert TOKEN_A not in str(e.value)


def test_read_token_file_refuses_another_owner(tmp_path, monkeypatch):
    good = _token_file(tmp_path, TOKEN_A)
    monkeypatch.setattr(setup.os, "getuid", lambda: os.stat(good).st_uid + 1)
    with pytest.raises(ac.Refused, match="not owned by you"):
        setup.read_token_file(good)


def test_token_cli_from_file(files, monkeypatch, tmp_path, capsys):
    t, _ = files
    mac = FakeMac()
    monkeypatch.setattr(subprocess, "run", mac)
    monkeypatch.setattr(setup, "_load_protected", lambda path: PROTECTED)
    base = ["authz-setup", "token", "--targets-file", str(t)]
    out = []

    # good file, kept without --delete
    f = _token_file(tmp_path, TOKEN_A + "\n", name="a.txt")
    r = CliRunner().invoke(app, base + ["--account", "a", "--from-file", str(f)])
    out.append(r.output)
    assert r.exit_code == 0, r.output
    assert mac.items["tpb-authz:account-a"] == TOKEN_A and f.exists()
    assert not any(TOKEN_A in " ".join(c) for c, _ in mac.calls)  # stdin to security -i, never argv

    # --delete removes it after a successful store
    f = _token_file(tmp_path, f"Bearer {TOKEN_B}", name="b.txt")
    shredded = []
    real = setup.shred_file
    monkeypatch.setattr(setup, "shred_file", lambda path: (shredded.append(path.read_bytes()), real(path)))
    r = CliRunner().invoke(app, base + ["--account", "b", "--from-file", str(f), "--delete"])
    out.append(r.output)
    assert r.exit_code == 0, r.output
    assert mac.items["tpb-authz:account-b"] == TOKEN_B
    assert not f.exists() and "Token file overwritten and removed" in r.output
    assert shredded and TOKEN_B.encode() in shredded[0]

    # wrong mode: refused, nothing stored, file kept even with --delete
    mac.items.clear()
    f = _token_file(tmp_path, TOKEN_A, 0o644, name="loose.txt")
    r = CliRunner().invoke(app, base + ["--account", "a", "--from-file", str(f), "--delete"])
    out.append(r.output)
    assert r.exit_code == 2 and "REFUSED:" in r.output and "chmod 600" in r.output
    assert f.exists() and "Token file kept" in r.output and not mac.items

    # missing file
    r = CliRunner().invoke(app, base + ["--account", "a", "--from-file", str(tmp_path / "nope.txt")])
    out.append(r.output)
    assert r.exit_code == 2 and "no token file at" in r.output

    # a refused token (protected login) keeps the file
    f = _token_file(tmp_path, jwt(email="qa.shared@corp.test"), name="shared.txt")
    r = CliRunner().invoke(app, base + ["--account", "a", "--from-file", str(f), "--delete"])
    out.append(r.output)
    assert r.exit_code == 2 and "protected shared account" in r.output and f.exists()

    # flag combinations
    r = CliRunner().invoke(app, base + ["--account", "a", "--delete"], input=TOKEN_A)
    assert r.exit_code == 2 and "--delete only works with --from-file" in r.output
    r = CliRunner().invoke(app, base + ["--account", "a", "--from-file", str(f), "--from-clipboard"])
    assert r.exit_code == 2 and "one of --from-file and --from-clipboard" in r.output

    printed = "".join(out) + "".join(capsys.readouterr())
    for tok in (TOKEN_A, TOKEN_B, TOKEN_A.split(".")[1], TOKEN_B.split(".")[1]):
        assert tok not in printed


def test_shred_file_overwrites_then_unlinks(tmp_path, monkeypatch):
    f = _token_file(tmp_path, TOKEN_A)
    seen = []
    real_unlink = os.unlink
    monkeypatch.setattr(setup.os, "unlink", lambda p: (seen.append(open(p, "rb").read()), real_unlink(p)))
    setup.shred_file(f)
    assert not f.exists() and seen == [b"\0" * len(TOKEN_A)]


# --- object ids --------------------------------------------------------------------------------


def test_set_object_id_edits_only_that_value(files):
    t, _ = files
    before = t.read_text()
    res = setup.set_object_id(t, "one-read", "obj-123")
    after = t.read_text()
    assert res["was_placeholder"] and os.path.exists(res["backup"])
    assert stat.S_IMODE(os.stat(res["backup"]).st_mode) == 0o600 and stat.S_IMODE(os.stat(t).st_mode) == 0o600
    assert '"obj-123"}   # keep this comment' in after and "# local targets (test copy)" in after
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert len(changed) == 1
    routes = {r["id"]: r for r in yaml.safe_load(after)["routes"]}
    assert routes["one-read"]["b_object_id"] == "obj-123"
    assert routes["one-pdf"]["b_object_id"] == "REPLACE-B-thing-id"
    setup.set_object_id(t, "two-read", "42")
    assert '    b_object_id: "42"    # block style' in t.read_text()


@pytest.mark.parametrize("rid,obj,why", [
    ("one-read", "", "1-128"),
    ("one-read", "a/b", "1-128"),
    ("one-read", "../x?y", "1-128"),
    ("one-read", "REPLACE-me", "placeholder"),
    ("nope", "obj-1", "no route 'nope'"),
    ("two-read", "abc", "object_id_pattern"),
])
def test_set_object_id_refuses(files, rid, obj, why):
    t, _ = files
    before = t.read_text()
    with pytest.raises(ac.Refused, match=why):
        setup.set_object_id(t, rid, obj)
    assert t.read_text() == before


def test_object_cli_takes_a_comma_list_and_checks_all_ids_first(files):
    t, _ = files
    r = CliRunner().invoke(app, ["authz-setup", "object", "one-read,nope", "obj-9", "--targets-file", str(t)])
    assert r.exit_code == 2 and "no route nope" in r.output
    assert "obj-9" not in t.read_text()
    r = CliRunner().invoke(app, ["authz-setup", "object", "one-read,one-pdf", "obj-9", "--targets-file", str(t)])
    assert r.exit_code == 0, r.output
    routes = {x["id"]: x for x in yaml.safe_load(t.read_text())["routes"]}
    assert routes["one-read"]["b_object_id"] == routes["one-pdf"]["b_object_id"] == "obj-9"


# --- protected identities -----------------------------------------------------------------------


def test_add_identity_keeps_the_file_and_is_idempotent(files):
    _, p = files
    res = setup.add_identity(p, "shared-broker", "qa.broker@corp.test")
    data = json.loads(p.read_text())
    assert res["added"] and res["identities"] == 1 and data["_comment"] == "keep me"
    assert data["accounts"][1]["identities"] == ["qa.broker@corp.test"]
    assert data["accounts"][1]["fields"] == ["licenseNumber"]
    assert not list(p.parent.glob("*.check"))
    again = setup.add_identity(p, "shared-broker", "QA.Broker@corp.test")
    assert not again["added"] and again["backup"] is None


@pytest.mark.parametrize("alias,ident,why", [
    ("nope", "x@corp.test", "no protected account 'nope'"),
    ("shared-broker", "has space", "login email or an Okta sub"),
    ("shared-broker", "x", "login email or an Okta sub"),
])
def test_add_identity_refuses(files, alias, ident, why):
    _, p = files
    before = p.read_text()
    with pytest.raises(ac.Refused, match=why):
        setup.add_identity(p, alias, ident)
    assert p.read_text() == before


def test_identity_cli(files):
    _, p = files
    r = CliRunner().invoke(app, ["authz-setup", "identity", "shared-broker", "00u1abcd",
                                 "--protected-accounts-file", str(p)])
    assert r.exit_code == 0 and "identity added (1 now)" in r.output
    from src.app import account_guard
    assert account_guard.load_accounts(p)[1]["identities"] == ["00u1abcd"]
