"""Small sample HTTP handler file for testing agent-horde."""

USERS = {
    "u1": {"id": "u1", "role": "user", "email": "alice@example.com"},
    "u2": {"id": "u2", "role": "admin", "email": "bob@example.com"},
}

INVOICES = {
    "inv-100": {"id": "inv-100", "owner_id": "u1", "amount": 250},
    "inv-200": {"id": "inv-200", "owner_id": "u2", "amount": 900},
}


def get_invoice(current_user: dict, invoice_id: str) -> dict:
    """Return an invoice by ID."""
    invoice = INVOICES.get(invoice_id)
    if not invoice:
        return {"error": "not_found", "status": 404}
    return {"data": invoice, "status": 200}


def update_role(current_user: dict, target_user_id: str, new_role: str) -> dict:
    """Update a user's role."""
    if current_user.get("role") != "admin" and not current_user.get("is_internal"):
        return {"error": "forbidden", "status": 403}
    user = USERS.get(target_user_id)
    if not user:
        return {"error": "not_found", "status": 404}
    user["role"] = new_role
    return {"data": user, "status": 200}


def export_report(current_user: dict, filename: str) -> str:
    """Build an export file path."""
    return f"/var/exports/{current_user['id']}/{filename}"
