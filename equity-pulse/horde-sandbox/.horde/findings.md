# Verified Findings: `sample_api.py`

All findings reproduced by `.horde/repro.py`.

## High

### H1. Broken object-level authorization (IDOR) in `get_invoice`
- **Location:** `sample_api.py:14-19`
- **Summary:** The function ignores `current_user`. Any user can read any invoice.
- **Evidence:** `invoice = INVOICES.get(invoice_id)` … `return {"data": invoice, "status": 200}`. No ownership check. `get_invoice({"id": "u1"}, "inv-200")` returns u2's invoice (status 200).
- **Fix:** Return 404 unless `invoice["owner_id"] == current_user["id"]` or the user is an admin. Use 404 (not 403) to avoid ID enumeration.

### H2. Path traversal in `export_report`
- **Location:** `sample_api.py:35`
- **Summary:** `filename` goes into the path without validation.
- **Evidence:** `return f"/var/exports/{current_user['id']}/{filename}"`. `"../u2/secret.csv"` normalizes to `/var/exports/u2/secret.csv`. `"../../../etc/passwd"` normalizes to `/etc/passwd`.
- **Fix:** Reject names that contain `/`, `\`, or `..`, or use an allow-list regex such as `^[A-Za-z0-9._-]+$`. Resolve the final path and confirm it stays under the user's base directory.

## Medium

### M1. Privilege escalation through the `is_internal` flag
- **Location:** `sample_api.py:24`
- **Summary:** A truthy `is_internal` key on `current_user` bypasses the admin check. If any client input can set that key, a normal user can make themselves admin.
- **Evidence:** `if current_user.get("role") != "admin" and not current_user.get("is_internal"):`. `update_role({"id":"u1","role":"user","is_internal":True}, "u1", "admin")` succeeds.
- **Fix:** Remove the bypass, or take the flag only from a trusted server-side source (for example, a service identity), never from the request.

### M2. No validation of `new_role`
- **Location:** `sample_api.py:29`
- **Summary:** The function stores any string as a role.
- **Evidence:** `user["role"] = new_role`. `"root; DROP"` is accepted.
- **Fix:** Check `new_role` against an allowed set, for example `{"user", "admin"}`. Return 400 for other values.

### M3. Last-admin lockout
- **Location:** `sample_api.py:22-30`
- **Summary:** An admin can demote themselves or the last admin. The system is then left with no admin.
- **Evidence:** After `update_role({"id":"u2","role":"admin"}, "u2", "user")`, no user has `role == "admin"`.
- **Fix:** Block self-demotion, or reject a change that removes the last admin. Write an audit log entry for each role change.

## Low

### L1. Responses return references to the shared store
- **Location:** `sample_api.py:19`, `sample_api.py:30`
- **Summary:** Callers get the live dicts. A change to the response changes the stored data. `update_role` also returns the full user record, including `email`.
- **Evidence:** Setting `r["data"]["amount"] = 0` changes `INVOICES["inv-100"]["amount"]` to `0`.
- **Fix:** Return a copy or a serialized DTO that includes only the needed fields.

### L2. Unhandled `KeyError` when `current_user` has no `id`
- **Location:** `sample_api.py:35`
- **Summary:** `current_user['id']` raises an error, which becomes a 500 response. Also, `export_report` returns a `str`, but the other handlers return `{"status": ...}` dicts.
- **Evidence:** `export_report({"role": "user"}, "a.csv")` raises `KeyError: 'id'`.
- **Fix:** Check that the user is authenticated first and return 401. Use the same response shape in all handlers.
