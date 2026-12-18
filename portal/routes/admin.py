from datetime import datetime
from functools import wraps

from flask import Blueprint, request, jsonify, session, redirect, render_template, abort, current_app

import health

from sqlalchemy.exc import IntegrityError

from models import User, Service, UsageLog, AuthLog, db

admin_bp = Blueprint('admin', __name__)


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'portal_user' not in session:
            return redirect('/login')
        # Re-check role from database instead of trusting session cookie
        user = User.query.get(session['portal_user']['id'])
        if not user or user.role != 'admin':
            abort(403)
        return f(*args, **kwargs)
    return decorated


@admin_bp.route('/admin')
@admin_required
def admin_dashboard():
    users = User.query.order_by(User.created_at.desc()).all()
    services = Service.query.order_by(Service.created_at.desc()).all()
    recent_auth = AuthLog.query.order_by(AuthLog.created_at.desc()).limit(50).all()
    recent_usage = UsageLog.query.order_by(UsageLog.created_at.desc()).limit(50).all()
    return render_template(
        'admin.html',
        users=users,
        services=services,
        # Services waiting for their security review, and rejected ones
        pending=[svc for svc in services if svc.status in ('pending', 'rejected')],
        requests=[svc for svc in services if svc.status == 'requested'],
        active=health.statuses(current_app._get_current_object(), services),
        recent_auth=recent_auth,
        recent_usage=recent_usage
    )


@admin_bp.route('/admin/services/<service_name>/review', methods=['POST'])
@admin_required
def review_service(service_name):
    """Approve or reject a service after its security review."""
    service = Service.query.filter_by(name=service_name).first_or_404()
    data = request.json or {}
    decision = data.get('decision')
    if decision not in ('approve', 'reject'):
        return jsonify({"error": "Invalid decision"}), 400
    if service.status not in ('pending', 'rejected'):
        return jsonify({"error": "This service is not waiting for a security review. Reload the page."}), 409
    # The decision is about where the service runs as the admin was shown it. If the
    # owner changed it in the meantime, the admin has to look again. Check and change
    # are one database statement, so an edit arriving at the same moment cannot slip
    # a different address in between them.
    query = Service.query.filter(Service.id == service.id,
                                 Service.status.in_(('pending', 'rejected')))
    if decision == 'approve':
        # ...and for the security review ticket the admin was shown
        query = query.filter_by(hosting=data.get('hosting'), auth_mode=data.get('auth_mode'),
                                link_url=data.get('link_url') or None,
                                nodes_json=data.get('nodes_json') or None,
                                canvas_json=data.get('canvas_json') or '[]',
                                review_ticket=data.get('review_ticket') or None)
    new_status = 'active' if decision == 'approve' else 'rejected'
    changed = query.update({'status': new_status}, synchronize_session=False)
    db.session.commit()
    if not changed:
        return jsonify({"error": "Where the service runs or its review ticket was changed after you "
                                 "opened this page. Reload the page and check them again."}), 409
    return jsonify({"ok": True, "status": new_status})


@admin_bp.route('/admin/web_requests/<service_name>/complete', methods=['POST'])
@admin_required
def complete_request(service_name):
    """Add a requested web service from its security review: its name, address of its
    page, web address and description. It is listed at once, owned by the requester."""
    from routes.registration import (SERVICE_NAME_RE, RESERVED_NAMES, MAX_TITLE_LENGTH,
                                     MAX_DETAILS_LENGTH, _validate_public_address, _review_ticket)
    service = Service.query.filter_by(name=service_name, status='requested').first_or_404()
    data = request.json or {}
    name = (data.get('service_name') or '').strip().lower()
    title = (data.get('title') or '').strip()
    url = (data.get('link_url') or '').strip()
    details = (data.get('details') or '').strip()
    if not SERVICE_NAME_RE.match(name) or name in RESERVED_NAMES:
        return jsonify({"field": "service_name",
                        "error": "Address of its page: lowercase letters, numbers and hyphens, "
                                 "3 to 50 characters (and not a reserved word)."}), 400
    if not title or len(title) > MAX_TITLE_LENGTH:
        return jsonify({"field": "title", "error": f"Give the service a name (up to {MAX_TITLE_LENGTH} characters)."}), 400
    error = _validate_public_address(url)
    if error:
        return jsonify({"field": "link_url", "error": str(error)}), 400
    if len(details) > MAX_DETAILS_LENGTH:
        return jsonify({"field": "details", "error": f"At most {MAX_DETAILS_LENGTH} characters."}), 400
    if name != service.name and Service.query.filter_by(name=name).first():
        return jsonify({"field": "service_name", "error": "Another service already uses that address."}), 409
    ticket = _review_ticket(data.get('review_ticket')) or service.review_ticket
    # Only while it is still a request: it may have been withdrawn or completed meanwhile
    try:
        changed = (Service.query.filter_by(id=service.id, status='requested')
                   .update({'name': name, 'title': title, 'link_url': url,
                            'description': (data.get('description') or '').strip(),
                            'details': details or None, 'review_ticket': ticket,
                            'status': 'active'}, synchronize_session=False))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"field": "service_name", "error": "Another service already uses that address."}), 409
    if not changed:
        return jsonify({"error": "This request was withdrawn or completed meanwhile. Reload the page."}), 409
    return jsonify({"ok": True, "url": f"/available_services/{name}"})


def _request_or_404(service_name):
    return Service.query.filter_by(name=service_name, status='requested').first_or_404()


@admin_bp.route('/admin/web_requests/<service_name>/reject', methods=['POST'])
@admin_required
def reject_request(service_name):
    """Turn a web service request down: it is removed and its service project is free again."""
    from models import ServiceProjectClaim
    service = _request_or_404(service_name)
    # One statement that deletes it only while it is still a request: another admin
    # may have added it meanwhile, and that service must stay. Its project claim goes
    # with it, in the same transaction.
    deleted = (Service.query.filter_by(id=service.id, status='requested')
               .delete(synchronize_session=False))
    if deleted:
        ServiceProjectClaim.query.filter_by(service_id=service.id).delete(synchronize_session=False)
    db.session.commit()
    if not deleted:
        return jsonify({"error": "This request was added or withdrawn meanwhile. Reload the page."}), 409
    return jsonify({"ok": True})


@admin_bp.route('/admin/services/<service_name>/link_url', methods=['POST'])
@admin_required
def change_link_url(service_name):
    """Change a public service's address after the change was reviewed on the help desk
    (an owner who changes it is sent for review again; this keeps the service listed).
    Applies only if the address is still the one the admin was shown."""
    from routes.registration import _validate_public_address, _review_ticket
    service = Service.query.filter_by(name=service_name, hosting='public').first_or_404()
    if service.status == 'requested':
        return jsonify({"error": "This is a request: add the service first."}), 400
    data = request.json or {}
    url = (data.get('link_url') or '').strip()
    error = _validate_public_address(url)
    if error:
        return jsonify({"field": "link_url", "error": error}), 400
    shown = data.get('current_link_url') or ''
    if url == shown:
        return jsonify({"field": "link_url", "error": "That is already its web address."}), 400
    values = {'link_url': url}
    ticket = _review_ticket(data.get('review_ticket'))
    if ticket:
        values['review_ticket'] = ticket
    changed = (Service.query.filter_by(id=service.id, link_url=shown)
               .update(values, synchronize_session=False))
    db.session.commit()
    if not changed:
        return jsonify({"error": "Its web address changed after you opened this page. Reload the page."}), 409
    return jsonify({"ok": True})


@admin_bp.route('/admin/services/<service_name>/fabric_hosted', methods=['POST'])
@admin_required
def set_fabric_hosted(service_name):
    """Mark a service as run by the FABRIC team (or take the mark away): it gets the
    FABRIC badge in the catalog and is listed first. Only admins can set it."""
    service = Service.query.filter_by(name=service_name).first_or_404()
    value = (request.get_json(silent=True) or {}).get('fabric_hosted')
    if not isinstance(value, bool):
        return jsonify({"error": "Say whether the FABRIC team runs it (true or false)."}), 400
    service.fabric_hosted = value
    db.session.commit()
    return jsonify({"ok": True, "fabric_hosted": value})


@admin_bp.route('/admin/services/<service_name>/retire', methods=['POST'])
@admin_required
def retire_service(service_name):
    """Take a listed service down: it is no longer listed and its widgets can no longer
    be called, but it is kept (with its service project and usage log) and can be
    restored. Its owner cannot delete it or bring it back."""
    service = Service.query.filter_by(name=service_name).first_or_404()
    # Only while it is still listed: one statement, so a concurrent change cannot slip in
    changed = (Service.query.filter_by(id=service.id, status='active')
               .update({'status': 'retired', 'updated_at': datetime.utcnow()},
                       synchronize_session=False))
    db.session.commit()
    if not changed:
        return jsonify({"error": "Only a listed service can be retired. Reload the page."}), 409
    return jsonify({"ok": True, "status": "retired"})


@admin_bp.route('/admin/services/<service_name>/restore', methods=['POST'])
@admin_required
def restore_service(service_name):
    """List a retired service again, as it was."""
    service = Service.query.filter_by(name=service_name).first_or_404()
    changed = (Service.query.filter_by(id=service.id, status='retired')
               .update({'status': 'active', 'updated_at': datetime.utcnow()},
                       synchronize_session=False))
    db.session.commit()
    if not changed:
        return jsonify({"error": "This service is not retired. Reload the page."}), 409
    return jsonify({"ok": True, "status": "active"})


@admin_bp.route('/admin/users/<int:user_id>/toggle_active', methods=['POST'])
@admin_required
def toggle_user_active(user_id):
    user = User.query.get_or_404(user_id)
    user.is_active = not user.is_active
    db.session.commit()
    return jsonify({"ok": True, "is_active": user.is_active})


@admin_bp.route('/admin/users/<int:user_id>/set_role', methods=['POST'])
@admin_required
def set_user_role(user_id):
    user = User.query.get_or_404(user_id)
    data = request.json or {}
    new_role = data.get('role')
    if new_role not in ('admin', 'user'):
        return jsonify({"error": "Invalid role"}), 400
    user.role = new_role
    # Set by hand now: logins no longer change it (except to make a facility operator an admin)
    user.admin_from_fabric = False
    db.session.commit()
    return jsonify({"ok": True, "role": user.role})


@admin_bp.route('/admin/usage_log')
@admin_required
def admin_usage_log():
    service_name = request.args.get('service')
    user_id = request.args.get('user_id', type=int)
    page = request.args.get('page', 1, type=int)

    query = UsageLog.query.order_by(UsageLog.created_at.desc())
    if service_name:
        svc = Service.query.filter_by(name=service_name).first()
        if svc:
            query = query.filter_by(service_id=svc.id)
    if user_id:
        query = query.filter_by(user_id=user_id)

    logs = query.paginate(page=page, per_page=100, error_out=False)
    return render_template('admin_usage_log.html', logs=logs,
                           filter_service=service_name, filter_user_id=user_id)


@admin_bp.route('/admin/auth_log')
@admin_required
def admin_auth_log():
    page = request.args.get('page', 1, type=int)
    query = AuthLog.query.order_by(AuthLog.created_at.desc())
    logs = query.paginate(page=page, per_page=100, error_out=False)
    return render_template('admin_auth_log.html', logs=logs)
