"""Reproduce the findings against the ORIGINAL code (.horde/sample_api_prefix.py, a copy taken before the fixes).
Run from horde-sandbox/: python -B .horde/repro.py. The fixed code is checked by .horde/test_fixes.py."""
import copy
import posixpath
import sys

sys.path.insert(0, ".horde")
import sample_api_prefix as api  # noqa: E402

ORIG_USERS = copy.deepcopy(api.USERS)
ORIG_INVOICES = copy.deepcopy(api.INVOICES)


def reset():
    api.USERS.clear()
    api.USERS.update(copy.deepcopy(ORIG_USERS))
    api.INVOICES.clear()
    api.INVOICES.update(copy.deepcopy(ORIG_INVOICES))


alice = {"id": "u1", "role": "user"}
results = {}

# H1: IDOR in get_invoice
reset()
r = api.get_invoice(alice, "inv-200")
results["H1 IDOR get_invoice"] = r["status"] == 200 and r["data"]["owner_id"] == "u2"

# H2: path traversal in export_report
p1 = api.export_report(alice, "../u2/secret.csv")
p2 = api.export_report(alice, "../../../etc/passwd")
results["H2 path traversal"] = (
    posixpath.normpath(p1) == "/var/exports/u2/secret.csv"
    and posixpath.normpath(p2) == "/etc/passwd"
)

# M1: non-admin escalates via self-asserted is_internal flag
reset()
r = api.update_role({"id": "u1", "role": "user", "is_internal": True}, "u1", "admin")
results["M1 is_internal bypass"] = r["status"] == 200 and api.USERS["u1"]["role"] == "admin"

# M2: arbitrary role string accepted
reset()
r = api.update_role({"id": "u2", "role": "admin"}, "u1", "root; DROP")
results["M2 unvalidated role"] = r["status"] == 200 and api.USERS["u1"]["role"] == "root; DROP"

# M3: last admin can demote self -> no admins left
reset()
api.update_role({"id": "u2", "role": "admin"}, "u2", "user")
results["M3 last-admin lockout"] = not any(u["role"] == "admin" for u in api.USERS.values())

# L1: returned objects alias the in-memory store
reset()
r = api.get_invoice(alice, "inv-100")
r["data"]["amount"] = 0
results["L1 mutable alias"] = api.INVOICES["inv-100"]["amount"] == 0

# L2: missing id -> unhandled KeyError
try:
    api.export_report({"role": "user"}, "a.csv")
    results["L2 KeyError"] = False
except KeyError:
    results["L2 KeyError"] = True

# ---- Run 2 (horde) additions ----
# HF-1b: anonymous caller reads any invoice
reset()
r = api.get_invoice({}, "inv-200")
results["HF-1b anonymous get_invoice"] = r["status"] == 200

# HF-3a: is_internal is a truthiness check; the string "false" passes, and no id is needed
reset()
r = api.update_role({"role": "user", "is_internal": "false"}, "u1", "admin")
results["HF-3a is_internal 'false' passes"] = r["status"] == 200 and api.USERS["u1"]["role"] == "admin"
reset()
r = api.update_role({"is_internal": True}, "u2", "user")
results["HF-3a no-id caller demotes admin"] = r["status"] == 200 and api.USERS["u2"]["role"] == "user"

# HF-3b: role trusted from the caller dict, never looked up in USERS (forged and stale claims)
reset()
r = api.update_role({"role": "admin"}, "u1", "admin")
forged = r["status"] == 200
reset()
api.USERS["u2"]["role"] = "user"  # u2 was demoted
r = api.update_role({"id": "u2", "role": "admin"}, "u1", "admin")
results["HF-3b forged/stale role passes"] = forged and r["status"] == 200

# HF-2b: traversal through current_user['id']
p = api.export_report({"id": "../../etc"}, "passwd")
results["HF-2b id traversal"] = posixpath.normpath(p) == "/etc/passwd"

# MF-1b: non-string role stored
reset()
r = api.update_role({"id": "u2", "role": "admin"}, "u1", {"x": 1})
results["MF-1b dict role stored"] = api.USERS["u1"]["role"] == {"x": 1}

# MF-2b: lockout cannot be undone through the normal admin path
reset()
cu = api.USERS["u2"]
api.update_role(cu, "u2", "user")
results["MF-2b lockout irreversible"] = api.update_role(cu, "u2", "admin")["status"] == 403

# LF-1b: unhashable id and None user raise instead of returning an error dict
crashes = 0
for call in (lambda: api.get_invoice({"id": "u1"}, ["x"]), lambda: api.update_role(None, "u1", "x")):
    try:
        call()
    except (TypeError, AttributeError):
        crashes += 1
results["LF-1b unhandled TypeError/AttributeError"] = crashes == 2

# Disputed R1-2 part: update_role fails closed for an empty caller
reset()
results["(check) update_role({}) is 403"] = api.update_role({}, "u1", "admin")["status"] == 403

for k, v in results.items():
    print(f"{'REPRODUCED' if v else 'not reproduced'}: {k}")
