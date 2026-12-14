"""Small sample HTTP handler file for testing agent-horde.

Fixed 2026-12-14 from the horde review (.horde/horde_findings.md). Rules for every handler:
- Only `current_user["id"]` is trusted (it comes from the authentication layer). The caller's role is always loaded
  from USERS; `role` and `is_internal` in the caller dict are ignored (HF-3).
- Every handler returns {"data": ..., "status": 200} or {"error": <code>, "status": <4xx>}, never raises on bad input
  (LF-1, LF-2), and never returns a live object from the store (MF-3).
"""

import datetime as _dt
import posixpath
import re
import threading

USERS = {
    "u1": {"id": "u1", "role": "user", "email": "alice@example.com"},
    "u2": {"id": "u2", "role": "admin", "email": "bob@example.com"},
}

INVOICES = {
    "inv-100": {"id": "inv-100", "owner_id": "u1", "amount": 250},
    "inv-200": {"id": "inv-200", "owner_id": "u2", "amount": 900},
}

ALLOWED_ROLES = frozenset({"user", "admin"})
EXPORT_ROOT = "/var/exports"
# One path segment: letters, digits, dot, dash, underscore; no leading dot (blocks "..", ".hidden"); max 128.
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$")

AUDIT_LOG: list = []  # one entry per role change (LF-3)
_USERS_LOCK = threading.Lock()  # role changes read and write USERS as one step (LF-3)


def _error(code: str, status: int) -> dict:
    return {"error": code, "status": status}


def _authenticate(current_user) -> dict | None:
    """The stored record of the caller, or None. Only the id is read from the caller dict (HF-1, HF-3)."""
    if not isinstance(current_user, dict):
        return None
    user_id = current_user.get("id")
    if not isinstance(user_id, str):
        return None
    return USERS.get(user_id)


def _is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


def get_invoice(current_user: dict, invoice_id: str) -> dict:
    """Return an invoice by ID, only to its owner or an admin."""
    caller = _authenticate(current_user)
    if caller is None:
        return _error("unauthorized", 401)
    if not isinstance(invoice_id, str):
        return _error("bad_request", 400)
    invoice = INVOICES.get(invoice_id)
    # Not owned and not found give the same answer, so the response does not reveal which IDs exist (HF-1).
    if invoice is None or (invoice["owner_id"] != caller["id"] and not _is_admin(caller)):
        return _error("not_found", 404)
    return {"data": dict(invoice), "status": 200}


def update_role(current_user: dict, target_user_id: str, new_role: str) -> dict:
    """Update a user's role. Admins only; the last admin cannot be removed."""
    caller = _authenticate(current_user)
    if caller is None:
        return _error("unauthorized", 401)
    if not _is_admin(caller):  # the stored role, never the role or is_internal in the caller dict (HF-3)
        return _error("forbidden", 403)
    if not isinstance(target_user_id, str):
        return _error("bad_request", 400)
    if not isinstance(new_role, str) or new_role not in ALLOWED_ROLES:
        return _error("invalid_role", 400)  # MF-1
    with _USERS_LOCK:
        user = USERS.get(target_user_id)
        if user is None:
            return _error("not_found", 404)
        old_role = user["role"]
        admins = sum(1 for u in USERS.values() if u.get("role") == "admin")
        if old_role == "admin" and new_role != "admin" and admins <= 1:
            return _error("last_admin", 409)  # MF-2
        user["role"] = new_role
        AUDIT_LOG.append({
            "actor": caller["id"],
            "target": target_user_id,
            "old_role": old_role,
            "new_role": new_role,
            "at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        })
        # Only the fields the caller needs, in a new dict: no email, no live reference (MF-3)
        return {"data": {"id": user["id"], "role": user["role"]}, "status": 200}


def export_report(current_user: dict, filename: str) -> dict:
    """Build the export file path for the caller. The path always stays inside the caller's own export folder."""
    caller = _authenticate(current_user)
    if caller is None:
        return _error("unauthorized", 401)
    user_id = caller["id"]
    if not isinstance(filename, str) or not _SAFE_SEGMENT.match(filename) or not _SAFE_SEGMENT.match(user_id):
        return _error("bad_request", 400)  # HF-2: no separators, no "..", no absolute paths
    base = posixpath.join(EXPORT_ROOT, user_id)
    path = posixpath.normpath(posixpath.join(base, filename))
    if not path.startswith(base + "/"):  # second guard, in case the pattern is ever loosened
        return _error("bad_request", 400)
    return {"data": path, "status": 200}
