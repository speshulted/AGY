"""Regression checks for the fixes in sample_api.py, one or more per horde finding (.horde/horde_findings.md).
Run from horde-sandbox/: python -B .horde/test_fixes.py   (also works under pytest)."""
import copy
import sys

sys.path.insert(0, ".")
import sample_api as api  # noqa: E402

ORIG_USERS = copy.deepcopy(api.USERS)
ORIG_INVOICES = copy.deepcopy(api.INVOICES)
ALICE = {"id": "u1"}
BOB = {"id": "u2"}  # the admin


def reset():
    api.USERS.clear()
    api.USERS.update(copy.deepcopy(ORIG_USERS))
    api.INVOICES.clear()
    api.INVOICES.update(copy.deepcopy(ORIG_INVOICES))
    api.AUDIT_LOG.clear()


def test_hf1_owner_only_and_no_anonymous():
    reset()
    assert api.get_invoice(ALICE, "inv-200") == {"error": "not_found", "status": 404}
    assert api.get_invoice(ALICE, "inv-100")["status"] == 200
    assert api.get_invoice(BOB, "inv-100")["status"] == 200  # admin may read any invoice
    assert api.get_invoice({}, "inv-200")["status"] == 401
    assert api.get_invoice({"id": "ghost"}, "inv-100")["status"] == 401
    assert api.get_invoice(ALICE, "inv-999") == api.get_invoice(ALICE, "inv-200")  # same answer: no ID probing


def test_hf2_export_path_stays_in_own_folder():
    reset()
    assert api.export_report(ALICE, "report.csv") == {"data": "/var/exports/u1/report.csv", "status": 200}
    for bad in ("../u2/secret.csv", "../../../etc/passwd", "/etc/passwd", "..", ".hidden", "a/b", "a\\b", "", 5):
        assert api.export_report(ALICE, bad)["status"] == 400, bad
    # traversal through the id: the id is now taken from USERS, so a forged id is simply unknown
    assert api.export_report({"id": "../../etc"}, "passwd")["status"] == 401
    api.USERS["../x"] = {"id": "../x", "role": "user", "email": "x@example.com"}  # unsafe stored id
    assert api.export_report({"id": "../x"}, "a.csv")["status"] == 400


def test_hf3a_is_internal_is_ignored():
    reset()
    for flag in (True, "false", 1):
        r = api.update_role({"id": "u1", "role": "user", "is_internal": flag}, "u1", "admin")
        assert r["status"] == 403 and api.USERS["u1"]["role"] == "user", flag
    assert api.update_role({"is_internal": True}, "u2", "user")["status"] == 401
    assert api.USERS["u2"]["role"] == "admin"


def test_hf3b_role_comes_from_users_not_the_caller():
    reset()
    assert api.update_role({"role": "admin"}, "u1", "admin")["status"] == 401  # no id
    assert api.update_role({"id": "u1", "role": "admin"}, "u1", "admin")["status"] == 403  # forged role
    # stale admin claim: promote u1, demote u2, then u2's old dict must fail
    assert api.update_role(BOB, "u1", "admin")["status"] == 200
    assert api.update_role({"id": "u1"}, "u2", "user")["status"] == 200
    assert api.update_role({"id": "u2", "role": "admin"}, "u1", "user")["status"] == 403


def test_mf1_only_known_roles():
    reset()
    for bad in ("superuser", None, {"x": 1}, "", "Admin"):
        assert api.update_role(BOB, "u1", bad) == {"error": "invalid_role", "status": 400}, bad
    assert api.USERS["u1"]["role"] == "user"


def test_mf2_last_admin_is_kept():
    reset()
    assert api.update_role(BOB, "u2", "user") == {"error": "last_admin", "status": 409}
    assert api.USERS["u2"]["role"] == "admin"
    assert api.update_role(BOB, "u1", "admin")["status"] == 200  # with a second admin, demotion is allowed
    assert api.update_role(BOB, "u2", "user")["status"] == 200


def test_mf3_no_live_objects_and_no_email():
    reset()
    g = api.get_invoice(ALICE, "inv-100")
    g["data"]["amount"] = 0
    assert api.INVOICES["inv-100"]["amount"] == 250
    r = api.update_role(BOB, "u1", "user")
    assert r["data"] == {"id": "u1", "role": "user"} and "email" not in r["data"]
    r["data"]["role"] = "admin"
    assert api.USERS["u1"]["role"] == "user"
    # the caller's own dict is never changed by the call
    cu = {"id": "u2"}
    api.update_role(cu, "u1", "user")
    assert cu == {"id": "u2"}


def test_lf1_bad_input_returns_errors_not_exceptions():
    reset()
    assert api.export_report({}, "a")["status"] == 401
    assert api.update_role(None, "u1", "x")["status"] == 401
    assert api.get_invoice(None, "inv-100")["status"] == 401
    assert api.get_invoice(ALICE, ["x"])["status"] == 400
    assert api.update_role(BOB, ["x"], "user")["status"] == 400
    assert api.update_role(BOB, "nobody", "user")["status"] == 404


def test_lf2_every_handler_returns_a_status_dict():
    reset()
    for r in (api.get_invoice(ALICE, "inv-100"), api.update_role(BOB, "u1", "user"),
              api.export_report(ALICE, "a.csv"), api.export_report(ALICE, "../x")):
        assert isinstance(r, dict) and "status" in r and ("data" in r or "error" in r)


def test_lf3_role_changes_are_audited():
    reset()
    api.update_role(BOB, "u1", "admin")
    api.update_role(ALICE, "u1", "user")  # u1 is admin now; one admin remains (u2), so this is allowed
    assert [(e["actor"], e["target"], e["old_role"], e["new_role"]) for e in api.AUDIT_LOG] == [
        ("u2", "u1", "user", "admin"), ("u1", "u1", "admin", "user")]
    assert all(e["at"] for e in api.AUDIT_LOG)
    api.update_role(ALICE, "u1", "admin")  # refused (u1 is a user again): no entry
    assert len(api.AUDIT_LOG) == 2


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {name}: {exc}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
