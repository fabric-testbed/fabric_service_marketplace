from flask import Blueprint, jsonify, session, render_template, current_app

import health

from access import author_page
from models import Service, User, db

my_services_bp = Blueprint('my_services', __name__)


@my_services_bp.route('/my_services')
@author_page
def my_services_page():
    services = Service.query.filter_by(
        owner_id=session['portal_user']['id']
    ).order_by(Service.created_at.desc()).all()
    return render_template('my_services.html', services=services,
                           active=health.statuses(current_app._get_current_object(), services))


@my_services_bp.route('/api/services/<service_name>', methods=['DELETE'])
def delete_service(service_name):
    if 'portal_user' not in session:
        return jsonify({"error": "Not logged in"}), 401

    service = Service.query.filter_by(name=service_name).first_or_404()

    me = User.query.get(session['portal_user']['id'])
    if service.owner_id != session['portal_user']['id'] and not (me and me.role == 'admin'):
        return jsonify({"error": "Not authorized to delete this service."}), 403
    if service.status == 'retired' and not (me and me.role == 'admin'):
        # Deleting it would free its service project for a new service
        return jsonify({"error": "This service was retired by an admin; only an admin can delete it."}), 403

    db.session.delete(service)
    db.session.commit()
    return jsonify({"ok": True}), 200
