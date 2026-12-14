# Horde Findings: `sample_api.py` (Run 2, 2026-12-11 20:00 ET)

**Method**
- **Reviewers:** four parallel reviewers, each with one claimed focus:
  - R1: authorization
  - R2: input validation
  - R3: role logic
  - R4: data exposure and robustness
- **Independence:** reviewers did not read `.horde/`, so the solo review did not influence them.
- **Cross-verification:** each reviewer verified another reviewer's findings by running them: R2→R1, R3→R2, R4→R3, R1→R4.
- **Reproduction:** the coordinator re-ran every finding below with `python -B .horde/repro.py` (16 of 16 reproduced).

Source tags show which reviewers raised each item. "V:" names the verifier.

## High

### HF-1. Broken object-level authorization in `get_invoice`, including anonymous callers
- **Location:** `sample_api.py:14-19`
- **Summary:**
  - The function never uses `current_user`, so any caller can read any invoice.
  - An empty identity (`{}`) also gets the data.
- **Evidence:** `invoice = INVOICES.get(invoice_id)` … `return {"data": invoice, "status": 200}`. The parameter `current_user` is never read.
- **Reproduction:**
  - `get_invoice({"id": "u1"}, "inv-200")` returns u2's invoice with status 200.
  - `get_invoice({}, "inv-200")` returns the same.
- **Fix:**
  1. Return 401 when the caller has no known identity.
  2. Return 404 unless `invoice["owner_id"] == current_user["id"]` or the stored role is admin.
- **Sources:** R1-1, R1-2 (partial), R4-1, R2-O1, R3-O1. V: R2, R1.
- **Disputed item:** R1-2 said "no authentication check anywhere". R2 disproved that for `update_role`: `update_role({}, ...)` returns 403. The anonymous bypass applies to `get_invoice` only.

### HF-2. Path traversal in `export_report`
- **Location:** `sample_api.py:35`
- **Summary:** `filename` goes into the path without validation. `current_user['id']` is not validated either.
- **Evidence:** `return f"/var/exports/{current_user['id']}/{filename}"`
- **Reproduction:**
  - (a) `export_report({"id": "u1"}, "../u2/secret.csv")` normalizes to `/var/exports/u2/secret.csv`.
  - (a) `"../../../etc/passwd"` normalizes to `/etc/passwd`.
  - (b) **Medium, conditional.** `export_report({"id": "../../etc"}, "passwd")` normalizes to `/etc/passwd`. This applies only if an attacker can set `id`.
  - (c) **Informational.** An absolute `filename` stays inside the user folder today (`/var/exports/u1//etc/passwd`). It would escape only if someone changes the code to `os.path.join`.
- **Fix:**
  1. Allow-list both parts, for example `^[A-Za-z0-9._-]+$`, with no leading dot.
  2. Reject absolute paths.
  3. Resolve the final path and confirm that it stays under `/var/exports/<id>/`.
- **Sources:** R2-1, R2-2 (partial), R1-O1, R3-O2, R4-O1. V: R3.

### HF-3. Authorization is decided only from caller-supplied fields
- **Location:** `sample_api.py:24`
- **Summary:** This is one root cause with two exploit paths. Fix both paths, because a fix for one leaves the other open.
- **Evidence:** `if current_user.get("role") != "admin" and not current_user.get("is_internal"):`. The code never looks up the caller in `USERS`.
- **(a) `is_internal` bypass:**
  - Any truthy value passes, including the string `"false"`.
  - The caller needs no `id`.
  - `update_role({"role": "user", "is_internal": "false"}, "u1", "admin")` makes u1 an admin (status 200).
  - `update_role({"is_internal": True}, "u2", "user")` demotes the only admin (status 200).
- **(b) Forged or stale role:**
  - The role is read from the caller's dict and never checked against `USERS`.
  - `update_role({"role": "admin"}, "u1", "admin")` returns 200, although the caller has no `id`.
  - After u2 is demoted, a stale `{"id": "u2", "role": "admin"}` still passes.
- **Fix:**
  1. Resolve the caller from an authenticated session.
  2. Load the role from `USERS[current_user["id"]]`, and reject unknown IDs.
  3. Remove `is_internal`, or set it only from a trusted server-side credential, never from the request dict.
- **Sources:** R1-3, R2-4, R3-1, R3-2, R4-O2. V: R2, R3, R4, R1.
- **Severity:**
  - All four verifiers rate this High.
  - R2 notes it becomes Critical if clients can shape `current_user`.

## Medium

### MF-1. `new_role` is not validated
- **Location:** `sample_api.py:29`
- **Summary:** Any value is stored as the role: any string, `None`, or a dict.
- **Evidence:** `user["role"] = new_role`
- **Reproduction:** `"superuser"`, `None` and `{"x": 1}` are each stored with status 200.
- **Fix:** Require `isinstance(new_role, str) and new_role in {"user", "admin"}`. Otherwise, return 400.
- **Sources:** R1-4, R2-3, R3-3, R4-4. V: R2, R3, R4, R1.

### MF-2. Last-admin lockout, which the API cannot undo
- **Location:** `sample_api.py:26-29`
- **Summary:**
  - An admin can demote themselves or the last admin.
  - Afterwards, every normal admin call returns 403. Only the HF-3 bypass can restore an admin.
  - When `current_user is USERS[...]`, the call also changes the caller's own dict.
- **Reproduction:**
  - `cu = USERS["u2"]; update_role(cu, "u2", "user")` returns 200, and no admin remains.
  - `update_role(cu, "u2", "admin")` then returns 403.
- **Fix:** Reject a change that leaves zero admins, or block self-demotion.
- **Sources:** R1-4, R3-4. V: R2, R4.

### MF-3. Responses return live store objects, including email (PII)
- **Location:** `sample_api.py:19`, `sample_api.py:30`
- **Summary:**
  - `r["data"] is USERS["u1"]` and `g["data"] is INVOICES["inv-100"]` are both `True`, so a change to a response changes the stored data.
  - `update_role` returns `email`.
- **Reproduction:**
  - Setting `r["data"]["amount"] = 0` changes `INVOICES["inv-100"]`.
  - Setting `r["data"]["email"] = "x@evil"` changes `USERS["u1"]`.
- **Fix:** Return new dicts that hold only the needed fields, for example `{"id", "role"}`.
- **Sources:** R4-2, R4-3, R1-5. V: R1, R2.
- **Severity:**
  - R4 proposed Medium.
  - R1 and R2 rated it Low to Medium, because the aliasing needs an in-process caller.
  - It stays Medium because of the PII exposure.

## Low

### LF-1. Bad input raises unhandled exceptions instead of an error response
- **Location:** `sample_api.py:16`, `:24`, `:26`, `:35`
- **Reproduction:**
  - `export_report({}, "a")` raises `KeyError: 'id'`.
  - `update_role(None, "u1", "x")` raises `AttributeError`.
  - `get_invoice({"id": "u1"}, ["x"])` raises `TypeError: unhashable type: 'list'`.
- **Fix:**
  - Validate `current_user` and the ID types at entry.
  - Return 401 or 400.
  - Map unexpected errors to a generic 500.
- **Sources:** R4-5, R2-5, R1-2 (part). V: R1, R3.
- **Severity:** R4 proposed Medium. R1 and R3 rated it Low, because the crashes fail closed and leak no data. The final rating is Low.

### LF-2. Response shape is not the same in all handlers
- **Location:** `sample_api.py:33-35`
- **Summary:** `export_report` returns a bare `str`. The other handlers return `{"data"|"error", "status"}`.
- **Fix:** Return `{"data": path, "status": 200}`, or an error dict.
- **Sources:** R4-6. V: R1.

### LF-3. No audit record, and shared state changes without control
- **Location:** `sample_api.py:22-30`
- **Summary:**
  - Role changes record no actor, target, old role or time.
  - `USERS` changes in place.
  - The race-condition part is inferred, not executed.
- **Fix:** Write an audit entry for each role change. Use a store with transactions.
- **Sources:** R3-5, R1-O2, R2-O2. V: R4, R2.

## Rejected or informational

- **R4-7** (`if not invoice:` / `if not user:` treat an empty record as not found): V: R1. It fails safe (404), and the current data cannot trigger it. This is a style note, not a defect.
- **R1-2 claim "no authentication anywhere":** partly disproved. `update_role({}, ...)` returns 403. The valid part is merged into HF-1 and LF-1.
- **R2-2 absolute-filename part:** informational only. See HF-2 (c).
