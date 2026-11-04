"""auth-recovery-codes card: one-time login codes for password accounts.

Pinned contract (server docstrings are the normative text):
- POST /api/auth/recovery-codes: admission = password session OR owner ui
  token (header present -> header leg ONLY, ADR 0014 Ф2); password
  re-auth REQUIRED on every leg, always exactly one scrypt verify per
  outcome (existence-neutral 403 burns the dummy verify); mints 10 codes
  'xxxx-xxxx-xxxx' over the 32-char look-alike-free alphabet; plaintext
  exists exactly ONCE — in this response; generation IS rotation (the
  previous active set is invalidated in the same transaction); limiter
  budget SHARED with POST /api/auth/password (10/60s per client +
  60/60s board-wide, Retry-After);
- POST /api/auth/login {username, recovery_code}: the recovery leg of
  the SAME endpoint/budget as the password leg; 401 neutral for unknown
  user / wrong code / used code / malformed code; timing equalized at
  exactly TEN verify slots per credential-bearing outcome; one-time
  consumption via a DB-level CAS; opens the same vesmaro_auth session;
- GET /api/auth/recovery-codes/status: {generated_at, remaining} ONLY —
  no read-back path for codes;
- hygiene: hash-only at rest (scrypt envelopes), no code/hash material
  in any log, audit row or any response after the one generation body.
"""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from server.security import RateLimiter, generate_recovery_codes, \
    normalize_recovery_code

PASSWORD = "parol-12345678"
MEMBER_PASSWORD = "parol-member-1"
# 32-char alphanumeric ([0-9a-z] minus the look-alikes 0/O/1/i/o,
# casefolded input) — 12 chars per code = 2^60.
ALPHABET = "23456789abcdefghjklmnpqrstuvwxyz"
CODE_RE = re.compile(r"^[2-9abcdefghjklmnpqrstuvwxyz]{4}"
                     r"-[2-9abcdefghjklmnpqrstuvwxyz]{4}"
                     r"-[2-9abcdefghjklmnpqrstuvwxyz]{4}$")
REFUSED_DETAIL = "recovery codes refused for this username"
CODE_401_DETAIL = "invalid username or recovery code"


# ------------------------------------------------------------------ helpers
@pytest.fixture(autouse=True)
def fresh_recovery_state(app_module, monkeypatch, client):
    """The fresh_password_state contour (tests/test_auth_password.py)
    plus the recovery_codes table and THIS card's surfaces: empty
    accounts/codes/log, isolated limiters and reissue table per test,
    the lazy recovery dummy reset so it re-mints under the low-cost
    scrypt profile, cookies wiped before AND after,
    VESMARO_ALLOW_REGISTRATION pinned OUT."""
    from server import security

    monkeypatch.delenv("VESMARO_ALLOW_REGISTRATION", raising=False)
    monkeypatch.setattr(
        app_module, "hash_password",
        lambda pw: security.hash_password(pw, n=2 ** 12, r=8, p=1))
    for name in ("_auth_login_ip_limiter", "_auth_login_global_limiter",
                 "_auth_register_ip_limiter",
                 "_auth_register_global_limiter",
                 "_auth_password_ip_limiter",
                 "_auth_password_global_limiter",
                 # The ui-token VERIFY limiter is session-scoped and is
                 # NOT reset by other auth files' fixtures: without the
                 # swap below this file's _ui_login calls would drain the
                 # shared 10/60s budget and 429 the NEXT test file's
                 # ui-token logins (found by the auth_password run order).
                 "_auth_verify_ip_limiter",
                 "_auth_verify_global_limiter"):
        monkeypatch.setattr(
            app_module, name,
            RateLimiter(limit=getattr(app_module, name).limit,
                        window=getattr(app_module, name).window))
    app_module._auth_reissue_last.clear()
    app_module._dummy_recovery_hash_value = ""

    def _wipe():
        with app_module.store._lock, app_module.store._conn() as db:
            db.execute("DELETE FROM recovery_codes")
            db.execute("DELETE FROM auth_sessions")
            db.execute("DELETE FROM accounts")
            db.execute("DELETE FROM server_log WHERE server='auth'")

    _wipe()
    client.cookies.clear()
    yield
    _wipe()
    client.cookies.clear()


def _register(client: TestClient, username: str = "owner",
              password: str = PASSWORD):
    return client.post("/api/auth/register",
                       json={"username": username, "password": password})


def _login(client: TestClient, username: str = "owner",
           password: str = PASSWORD):
    return client.post("/api/auth/login",
                       json={"username": username, "password": password})


def _login_by_code(client: TestClient, username: str, code: str):
    return client.post("/api/auth/login",
                       json={"username": username, "recovery_code": code})


def _generate(client: TestClient, **body):
    payload: dict = {"password": body.pop("password", PASSWORD)}
    payload |= body
    return client.post("/api/auth/recovery-codes", json=payload)


def _status(client: TestClient, username: str | None = None):
    params = {"username": username} if username is not None else None
    return client.get("/api/auth/recovery-codes/status", params=params)


def _ui_login(client: TestClient, app_module) -> object:
    """The owner ui-token login: sets the ``vesmaro_ui`` cookie."""
    effective = app_module.UI_WRITE_TOKEN or app_module.BOARD_WRITE_TOKEN
    return client.post("/api/auth/ui-token", json={"token": effective})


def _auth_log(app_module) -> list[dict]:
    with app_module.store._lock, app_module.store._conn() as db:
        rows = db.execute(
            "SELECT ts, server, action, detail FROM server_log "
            "WHERE server='auth' ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def _counting_verify(app_module, monkeypatch) -> list[int]:
    """Swap in a counting verify_password wrapper (the
    test_equalizer_one_verify_per_credential_outcome pattern) — a
    deterministic, wall-clock-free timing probe."""
    calls: list[int] = []
    real = app_module.verify_password

    def counting(password, encoded):
        calls.append(1)
        return real(password, encoded)

    monkeypatch.setattr(app_module, "verify_password", counting)
    return calls


# --------------------------------------------------- code primitives (unit)
class TestCodePrimitives:
    def test_generated_codes_match_display_format(self):
        codes = generate_recovery_codes(50)
        assert len(codes) == 50
        assert len(set(codes)) == 50, "CSPRNG must not collide in 50 draws"
        for code in codes:
            assert CODE_RE.match(code), code
            assert set(code.replace("-", "")) <= set(ALPHABET)

    def test_alphabet_excludes_look_alikes(self):
        assert not (set("0O1Iio") & set(ALPHABET))
        assert len(ALPHABET) == 32

    def test_normalize_accepts_paste_variants(self):
        canonical = "abcdefghjklm"[:12]
        assert normalize_recovery_code(canonical) == canonical
        assert normalize_recovery_code(canonical.upper()) == canonical
        assert normalize_recovery_code(
            f"{canonical[:4]}-{canonical[4:8]}-{canonical[8:]}") == canonical
        assert normalize_recovery_code(
            f" {canonical[:4]} {canonical[4:]} ") == canonical

    def test_normalize_rejects_wrong_shape(self):
        assert normalize_recovery_code("") is None
        assert normalize_recovery_code("short") is None
        assert normalize_recovery_code("a" * 13) is None
        # look-alikes (0/1/o/i) are NOT in the alphabet even after
        # casefolding — an O is not rescued into a 0.
        assert normalize_recovery_code("abcdefghjklo") is None
        assert normalize_recovery_code("abcdefghjkl0") is None
        assert normalize_recovery_code("abcdefghjkl1") is None


# ------------------------------------------------------------ generation
class TestGeneration:
    def test_generate_returns_ten_unique_display_codes(self, client):
        assert _register(client).status_code == 201
        r = _generate(client)
        assert r.status_code == 200, r.text
        codes = r.json()["codes"]
        assert len(codes) == 10
        assert len(set(codes)) == 10
        assert all(CODE_RE.match(c) for c in codes)
        assert set(r.json()) == {"codes", "generated_at"}
        assert r.json()["generated_at"]

    def test_password_reauth_required(self, client, app_module):
        assert _register(client).status_code == 201
        assert client.post("/api/auth/recovery-codes",
                           json={"username": "owner"}).status_code == 422
        r = _generate(client, password="totally-wrong-pass")
        assert r.status_code == 401
        assert r.json()["detail"] == "current password is incorrect"
        # the wrong re-auth is a credential rejection: persistent audit
        # with the card's own action, no material
        actions = [row["action"] for row in _auth_log(app_module)]
        assert "auth.recovery_codes.failed" in actions
        for row in _auth_log(app_module):
            assert "totally-wrong-pass" not in row["detail"]

    def test_anonymous_401(self, client):
        assert client.post("/api/auth/recovery-codes",
                           json={"password": PASSWORD}).status_code == 401

    def test_non_ui_bearer_401(self, client, app_module):
        """Header present -> the header leg ONLY (ADR 0014 Ф2): a
        machine-class bearer is a 401 even with valid credentials."""
        from conftest import BOARD_TOKEN
        assert _register(client).status_code == 201
        r = client.post(
            "/api/auth/recovery-codes",
            headers={"Authorization": f"Bearer {BOARD_TOKEN}"},
            json={"username": "owner", "password": PASSWORD})
        assert r.status_code == 401

    def test_ui_token_leg_mints_for_named_owner(self, client, app_module):
        assert _register(client).status_code == 201
        client.cookies.clear()
        assert _ui_login(client, app_module).status_code == 200
        r = _generate(client, username="owner")
        assert r.status_code == 200, r.text
        assert len(r.json()["codes"]) == 10

    def test_ui_leg_requires_username_422(self, client, app_module):
        assert _register(client).status_code == 201
        assert _ui_login(client, app_module).status_code == 200
        r = _generate(client)
        assert r.status_code == 422
        assert "username is required" in r.json()["detail"]

    def test_ui_leg_nonexistent_target_403_and_equalized(self, client,
                                                         app_module,
                                                         monkeypatch):
        """Existence-neutral 403 that STILL burns the re-auth scrypt —
        a missing name is time-indistinguishable from a real one."""
        assert _register(client).status_code == 201
        assert _ui_login(client, app_module).status_code == 200
        calls = _counting_verify(app_module, monkeypatch)
        r = _generate(client, username="ghost")
        assert r.status_code == 403
        assert r.json()["detail"] == REFUSED_DETAIL
        assert len(calls) == 1, "dummy verify burned for the ghost target"

    def test_ui_leg_wrong_reauth_401_and_audited(self, client, app_module):
        """Cascade P1-1: the ui leg verifies the re-auth too — a live ui
        cookie with a WRONG password is a 401 (the token admits to the
        surface, the password proves the caller KNOWS the account),
        with the same persistent audit as the session leg."""
        assert _register(client).status_code == 201
        assert _ui_login(client, app_module).status_code == 200
        r = _generate(client, username="owner",
                      password="totally-wrong-pass")
        assert r.status_code == 401
        assert r.json()["detail"] == "current password is incorrect"
        rows = [row for row in _auth_log(app_module)
                if row["action"] == "auth.recovery_codes.failed"]
        assert len(rows) == 1
        assert "owner" in rows[0]["detail"]
        assert "totally-wrong-pass" not in rows[0]["detail"]

    def test_ui_leg_equalizer_one_verify_per_outcome(self, client,
                                                     app_module,
                                                     monkeypatch):
        """Cascade P1-1 equalizer pin: EVERY ui-leg outcome — success,
        wrong re-auth, existence-neutral 403 — burns EXACTLY one scrypt
        verify; a shape 422 burns zero."""
        assert _register(client).status_code == 201
        assert _ui_login(client, app_module).status_code == 200
        calls = _counting_verify(app_module, monkeypatch)
        assert _generate(client, username="ghost").status_code == 403
        assert len(calls) == 1, "ghost 403: the dummy verify"
        calls.clear()
        assert _generate(client, username="owner",
                         password="totally-wrong-pass").status_code == 401
        assert len(calls) == 1, "wrong re-auth: the real verify"
        calls.clear()
        assert _generate(client, username="owner").status_code == 200
        assert len(calls) == 1, "success: exactly one verify"
        calls.clear()
        assert client.post("/api/auth/recovery-codes",
                           json={"username": "ghost"}).status_code == 422
        assert len(calls) == 0, "no credential offered — nothing to verify"

    def test_ui_leg_member_target_403(self, client, app_module,
                                      monkeypatch):
        """The role gate: the ui leg mints for role=owner accounts ONLY
        (the /api/auth/password recovery-leg rule)."""
        monkeypatch.setenv("VESMARO_ALLOW_REGISTRATION", "1")
        assert _register(client).status_code == 201
        assert _register(client, username="member",
                         password=MEMBER_PASSWORD).status_code == 201
        assert _ui_login(client, app_module).status_code == 200
        r = _generate(client, username="member",
                      password=MEMBER_PASSWORD)
        assert r.status_code == 403
        assert r.json()["detail"] == REFUSED_DETAIL

    def test_session_leg_foreign_name_403_after_credential(self, client):
        """Deterministic order: credential 401 beats authorization 403 —
        wrong-password + foreign name answers 401."""
        assert _register(client).status_code == 201
        assert _login(client).status_code == 200
        r = _generate(client, username="ghost",
                      password="totally-wrong-pass")
        assert r.status_code == 401
        r = _generate(client, username="ghost")
        assert r.status_code == 403
        assert r.json()["detail"] == REFUSED_DETAIL

    def test_rotation_invalidates_previous_set(self, client, app_module,
                                               monkeypatch):
        """Generation IS rotation: after minting set B, no code of set A
        logs in anymore, and the status reports B as the active set.
        (The login limiter is widened here — this test walks 11 code
        logins; the budget itself is pinned in TestRateLimits.)"""
        monkeypatch.setattr(app_module, "_auth_login_ip_limiter",
                            RateLimiter(100, 60.0))
        assert _register(client).status_code == 201
        set_a = _generate(client).json()["codes"]
        set_b = _generate(client).json()["codes"]
        assert set_a != set_b
        stamp_b = _status(client).json()["generated_at"]
        assert _status(client).json()["remaining"] == 10
        for code in set_a:
            assert _login_by_code(client, "owner", code).status_code == 401
        assert _status(client).json()["remaining"] == 10, \
            "failed logins must not spend active codes"
        assert _login_by_code(client, "owner", set_b[0]).status_code == 200
        assert _status(client).json()["remaining"] == 9
        assert _status(client).json()["generated_at"] == stamp_b, \
            "the active set is B"

    def test_hash_only_at_rest(self, client, app_module):
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        with app_module.store._lock, app_module.store._conn() as db:
            rows = db.execute(
                "SELECT code_hash FROM recovery_codes").fetchall()
        assert len(rows) == 10
        for row in rows:
            assert row["code_hash"].startswith("scrypt$"), row["code_hash"]
        for code in codes:
            for row in rows:
                assert code not in row["code_hash"]

    def test_codes_never_logged(self, client, app_module, caplog):
        assert _register(client).status_code == 201
        with caplog.at_level("DEBUG"):
            codes = _generate(client).json()["codes"]
            wrong = _generate(client, password="totally-wrong-pass")
            assert wrong.status_code == 401
        blob = caplog.text + " ".join(
            row["detail"] for row in _auth_log(app_module))
        for code in codes:
            assert code not in blob
        assert not any(
            code in (row["action"] + row["detail"])
            for code in codes for row in _auth_log(app_module))

    def test_no_read_back_path(self, client):
        """The codes ride ONE response body: status exposes metadata
        only, and no endpoint ever echoes a code afterwards."""
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        status = _status(client).json()
        assert set(status) == {"generated_at", "remaining"}
        for code in codes:
            assert code not in str(status)
        r = _login_by_code(client, "owner", codes[0])
        assert r.status_code == 200
        assert set(r.json()) == {"ok", "username", "role"}
        assert codes[0] not in r.text

    def test_equalizer_one_verify_per_outcome(self, client, app_module,
                                              monkeypatch):
        """Re-auth discipline: always exactly ONE scrypt verify on a
        credential-bearing outcome; a shape 422 burns zero."""
        assert _register(client).status_code == 201
        assert _login(client).status_code == 200
        calls = _counting_verify(app_module, monkeypatch)
        assert _generate(client,
                         password="totally-wrong-pass").status_code == 401
        assert len(calls) == 1, "wrong re-auth: exactly one verify"
        calls.clear()
        assert _generate(client).status_code == 200
        assert len(calls) == 1, "success: exactly one verify"
        calls.clear()
        assert client.post("/api/auth/recovery-codes",
                           json={"username": "ghost"}).status_code == 422
        assert len(calls) == 0, "no credential offered — nothing to verify"

    def test_429_per_ip_and_retry_after(self, client, app_module,
                                        monkeypatch):
        monkeypatch.setattr(app_module, "_auth_password_ip_limiter",
                            RateLimiter(1, 60.0))
        assert _register(client).status_code == 201
        assert _generate(client).status_code == 200
        r = _generate(client)
        assert r.status_code == 429
        assert "per client" in r.json()["detail"]
        assert int(r.headers["Retry-After"]) >= 1

    def test_budget_shared_with_password_change(self, client, app_module,
                                                monkeypatch):
        """ONE budget per credential class: the generation endpoint
        verifies a current password at the door, so it spends the SAME
        per-IP bucket as POST /api/auth/password — no endpoint split."""
        monkeypatch.setattr(app_module, "_auth_password_ip_limiter",
                            RateLimiter(1, 60.0))
        assert _register(client).status_code == 201
        assert client.post(
            "/api/auth/password",
            json={"new_password": "parol-rotated-1", "current_password":
                  PASSWORD}).status_code == 204
        r = client.post("/api/auth/recovery-codes",
                        json={"password": "parol-rotated-1"})
        assert r.status_code == 429, "the change spent the shared bucket"
        assert "per client" in r.json()["detail"]

    @pytest.mark.parametrize("body", [
        {},
        {"password": ""},
        {"password": "x" * 513},
        {"password": PASSWORD, "username": ""},
        {"password": PASSWORD, "username": "x" * 33},
        {"password": PASSWORD, "extra": 1},
    ])
    def test_422_bounds(self, client, body):
        assert _register(client).status_code == 201
        assert client.post("/api/auth/recovery-codes",
                           json=body).status_code == 422

    def test_422_never_echoes_password(self, client):
        assert _register(client).status_code == 201
        marker = "qa-rc-422-marker-7b19c"
        r = client.post("/api/auth/recovery-codes",
                        json={"password": "x" * 513, "marker": marker})
        assert r.status_code == 422
        assert marker not in r.text


# --------------------------------------------------------- login by code
class TestRecoveryLogin:
    def test_login_by_code_opens_the_same_session(self, client):
        """The recovery leg opens the SAME admission class: vesmaro_auth
        cookie, /api/auth/me hydrated, ui mutations available."""
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        r = _login_by_code(client, "owner", codes[0])
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "username": "owner",
                            "role": "owner"}
        assert "vesmaro_auth" in r.headers.get("set-cookie", "")
        me = client.get("/api/auth/me").json()
        assert me == {"authenticated": True, "username": "owner",
                      "role": "owner"}
        assert client.post("/api/tasks",
                           json={"title": "via recovery session"}) \
            .status_code == 201

    def test_code_is_single_use(self, client):
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        assert _login_by_code(client, "owner", codes[0]).status_code == 200
        r = _login_by_code(client, "owner", codes[0])
        assert r.status_code == 401
        assert r.json()["detail"] == CODE_401_DETAIL
        assert _login_by_code(client, "owner", codes[1]).status_code == 200
        assert _status(client).json()["remaining"] == 8

    def test_wrong_code_401_neutral(self, client):
        assert _register(client).status_code == 201
        _generate(client)
        bogus = "aaaa-bbbb-cccc"
        r = _login_by_code(client, "owner", bogus)
        assert r.status_code == 401
        assert r.json()["detail"] == CODE_401_DETAIL

    def test_unknown_username_401_neutral(self, client):
        assert _register(client).status_code == 201
        _generate(client)
        r = _login_by_code(client, "ghost", "aaaa-bbbb-cccc")
        assert r.status_code == 401
        assert r.json()["detail"] == CODE_401_DETAIL

    def test_malformed_code_401_not_422(self, client):
        """Bounds-only model: a NON-EMPTY malformed code reaches the SAME
        neutral 401 as a wrong one — no cheap shape oracle. The empty
        string is a bounds fact (1..64, the password-leg convention:
        {"current_password": ""} → 422) and answers 422."""
        assert _register(client).status_code == 201
        _generate(client)
        for bad in ("short", "x" * 12, "abcdefghjklo",
                    "abcdefghjkl0", "1234-5678-9abc"):
            r = _login_by_code(client, "owner", bad)
            assert r.status_code == 401, bad
            assert r.json()["detail"] == CODE_401_DETAIL
        assert _login_by_code(client, "owner", "").status_code == 422
        assert _login_by_code(client, "owner",
                              "x" * 65).status_code == 422

    def test_paste_variants_verify(self, client):
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        naked = codes[0].replace("-", "").upper()
        assert _login_by_code(client, "owner", naked).status_code == 200

    def test_unused_code_from_rotated_out_set_401(self, client):
        assert _register(client).status_code == 201
        set_a = _generate(client).json()["codes"]
        _generate(client)  # rotation invalidates the whole of set A
        assert _login_by_code(client, "owner", set_a[3]).status_code == 401

    def test_exactly_one_credential_422(self, client):
        assert _register(client).status_code == 201
        both = {"username": "owner", "password": PASSWORD,
                "recovery_code": "aaaa-bbbb-cccc"}
        assert client.post("/api/auth/login", json=both).status_code == 422
        neither = {"username": "owner"}
        assert client.post("/api/auth/login",
                           json=neither).status_code == 422
        assert "exactly one credential" in client.post(
            "/api/auth/login", json=neither).json()["detail"]

    def test_ten_slot_equalizer(self, client, app_module, monkeypatch):
        """Every credential-bearing recovery outcome burns EXACTLY ten
        scrypt verifies — real hashes while the active set lasts, dummy
        slots after — so remaining-count, code shape and account
        existence never leak through wall clock. The password leg stays
        at exactly one."""
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        calls = _counting_verify(app_module, monkeypatch)
        assert _login_by_code(client, "owner", codes[0]).status_code == 200
        assert len(calls) == 10, "success: one slot per set member"
        calls.clear()
        assert _login_by_code(client, "owner", codes[0]).status_code == 401
        assert len(calls) == 10, "replay: same ten slots (8 real + dummy)"
        calls.clear()
        assert _login_by_code(client, "owner",
                              "aaaa-bbbb-cccc").status_code == 401
        assert len(calls) == 10, "wrong code: same ten slots"
        calls.clear()
        assert _login_by_code(client, "owner", "x").status_code == 401
        assert len(calls) == 10, "malformed code: same ten slots"
        calls.clear()
        assert _login_by_code(client, "ghost",
                              "aaaa-bbbb-cccc").status_code == 401
        assert len(calls) == 10, "unknown user: same ten slots"
        calls.clear()
        assert _login(client).status_code == 200
        assert len(calls) == 1, "password leg keeps its single verify"

    def test_failed_code_login_audited_without_material(self, client,
                                                        app_module):
        assert _register(client).status_code == 201
        code = "aaaa-bbbb-cccc"
        assert _login_by_code(client, "owner", code).status_code == 401
        rows = [r for r in _auth_log(app_module)
                if r["action"] == "login.failed"]
        assert len(rows) == 1
        assert "owner" in rows[0]["detail"]
        assert code not in rows[0]["detail"]

    def test_password_leg_regression(self, client):
        """The password leg is UNTOUCHED by the model widening: wrong
        password keeps its neutral 401 with the password detail."""
        assert _register(client).status_code == 201
        r = _login(client, password="totally-wrong-pass")
        assert r.status_code == 401
        assert r.json()["detail"] == "invalid username or password"
        assert _login(client).status_code == 200

    def test_consume_cas_loses_the_race(self, client, app_module):
        """Store-level: the CAS consume flips used_at exactly once — a
        second presentation of the same row gets False (the DB, not a
        check-then-act window, enforces single-use)."""
        assert _register(client).status_code == 201
        _generate(client)
        account_id = app_module.store.get_account_by_username("owner")["id"]
        rows = app_module.store.active_recovery_code_hashes(account_id)
        assert len(rows) == 10
        assert app_module.store.consume_recovery_code(rows[0]["id"]) is True
        assert app_module.store.consume_recovery_code(rows[0]["id"]) is False
        assert len(app_module.store.active_recovery_code_hashes(
            account_id)) == 9

    def test_exhausted_set_neutral_401_and_equalizer(self, client,
                                                     app_module,
                                                     monkeypatch):
        """QA P3-1: a fully consumed set leaves NO oracle — the 11th
        presentation of an already-used code is the same neutral 401,
        status reads {generated_at: '', remaining: 0}, and the equalizer
        still burns exactly ten slots (checked=0: all dummy). The login
        limiter is widened — this test walks 11 code logins."""
        monkeypatch.setattr(app_module, "_auth_login_ip_limiter",
                            RateLimiter(100, 60.0))
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        for code in codes:
            assert _login_by_code(client, "owner", code).status_code == 200
        assert _status(client).json() == {"generated_at": "", "remaining": 0}
        calls = _counting_verify(app_module, monkeypatch)
        r = _login_by_code(client, "owner", codes[0])
        assert r.status_code == 401
        assert r.json()["detail"] == CODE_401_DETAIL
        assert len(calls) == 10, "exhausted set: all ten slots dummy"

    def test_login_429_carries_retry_after(self, client, app_module,
                                           monkeypatch):
        """Cascade P3-1: the login 429s carry the Retry-After hint like
        the neighboring credential surfaces (password change /
        recovery generation)."""
        monkeypatch.setattr(app_module, "_auth_login_ip_limiter",
                            RateLimiter(1, 60.0))
        assert _register(client).status_code == 201
        assert _login(client).status_code == 200
        r = _login(client)
        assert r.status_code == 429
        assert "per client" in r.json()["detail"]
        assert int(r.headers["Retry-After"]) >= 1


# --------------------------------- password reset kills the codes (cascade P1-2)
class TestPasswordChangeInvalidation:
    """Cascade P1-2 (OWASP ASVS V2.5/V3.3): a credential reset must not
    leave backup credentials alive — BOTH legs of POST /api/auth/password
    invalidate the account's active recovery-code set in the SAME
    transaction as the new hash, and the audit row carries the count."""

    def test_own_password_change_invalidates_codes(self, client, app_module):
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        assert client.post(
            "/api/auth/password",
            json={"new_password": "parol-rotated-99",
                  "current_password": PASSWORD}).status_code == 204
        r = _login_by_code(client, "owner", codes[0])
        assert r.status_code == 401
        assert r.json()["detail"] == CODE_401_DETAIL
        assert _status(client).json() == {"generated_at": "", "remaining": 0}
        rows = [row for row in _auth_log(app_module)
                if row["action"] == "auth.password.changed"]
        assert len(rows) == 1
        assert json.loads(rows[0]["detail"])["invalidated"] == 10
        # the reset must not lock the owner OUT of the feature: the fresh
        # password mints a fresh set
        assert _login(client, password="parol-rotated-99").status_code == 200
        assert _generate(client,
                         password="parol-rotated-99").status_code == 200

    def test_ui_recovery_leg_invalidates_codes(self, client, app_module):
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        assert _ui_login(client, app_module).status_code == 200
        assert client.post(
            "/api/auth/password",
            json={"username": "owner",
                  "new_password": "parol-recovered-7"}).status_code == 204
        assert _login_by_code(client, "owner", codes[5]).status_code == 401
        assert _status(client, "owner").json() == {
            "generated_at": "", "remaining": 0}
        rows = [row for row in _auth_log(app_module)
                if row["action"] == "auth.password.recovery"]
        assert len(rows) == 1
        assert json.loads(rows[0]["detail"])["invalidated"] == 10


# ---------------------------------------------------------------- status
class TestStatus:
    def test_empty_set(self, client):
        assert _register(client).status_code == 201
        assert _status(client).json() == {"generated_at": "", "remaining": 0}

    def test_after_generation_and_use(self, client):
        assert _register(client).status_code == 201
        codes = _generate(client).json()["codes"]
        body = _status(client).json()
        assert body["remaining"] == 10
        assert body["generated_at"]
        assert _login_by_code(client, "owner", codes[0]).status_code == 200
        assert _status(client).json()["remaining"] == 9

    def test_ui_leg_requires_username(self, client, app_module):
        assert _register(client).status_code == 201
        _generate(client)
        assert _ui_login(client, app_module).status_code == 200
        assert _status(client).status_code == 422
        assert _status(client, "owner").status_code == 200
        assert _status(client, "owner").json()["remaining"] == 10

    def test_session_leg_foreign_name_403(self, client):
        assert _register(client).status_code == 201
        _generate(client)
        r = _status(client, "ghost")
        assert r.status_code == 403
        assert r.json()["detail"] == REFUSED_DETAIL

    def test_anonymous_401(self, client):
        assert _status(client).status_code == 401

    def test_422_bounds(self, client):
        assert _register(client).status_code == 201
        assert _status(client, "").status_code == 422
        assert _status(client, "x" * 33).status_code == 422
