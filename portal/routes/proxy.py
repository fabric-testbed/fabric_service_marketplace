"""
Widget calls from the browser. The portal checks that the consumer may use the
service, picks the target node, and hands the request to the gateway
(gateway_client.relay), which forwards it to the node over FABnet. A public service
(no web interface of its own) is called directly instead (public_client.call).

The node receives Authorization: Bearer <the user's FABRIC service token> plus
X-Fabric-User-* identity headers, and checks the token with FABRIC itself.
For a user who signed in with FABRIC, the token is for the service project that
gives them access to this service, issued by the Credential Manager.
Website links are not proxied; the portal only links to them.
"""
import json
import time

from flask import Blueprint, request, jsonify, session, current_app

import credmgr_client
import gateway_client
import public_client
import token_store
from access import current_user, service_project_for
from access import can_register
from fabric_auth import (vouch_cookies, fetch_fabric_identity, fetch_fabric_identity_from_cookies,
                         token_projects)
from models import Service, UsageLog, db
from routes.services import _allowed_projects

proxy_bp = Blueprint('proxy', __name__)


def _refresh_memberships(user):
    """
    Project memberships are read from FABRIC at login. Before a token is passed on,
    read them again if they are older than MEMBERSHIP_REFRESH_SECONDS, so someone
    removed from a service project cannot keep using its services (and the tokens
    kept for it) for the rest of their session. Returns an error or None.
    """
    max_age = current_app.config['MEMBERSHIP_REFRESH_SECONDS']
    if time.time() - user.get('projects_read_at', 0) < max_age:
        return None
    if user.get('signed_in_with') == 'fabric':
        identity, error = fetch_fabric_identity_from_cookies(vouch_cookies(request.cookies))
    else:
        identity, error = fetch_fabric_identity(token_store.get() or '')
    if error or identity['uuid'] != user['uuid']:
        return "Your FABRIC sign-in has expired. Please log out and log in again."
    user['project_ids'] = list(identity.get('project_ids', []))
    user['service_projects'] = list(identity.get('service_projects', []))
    user['can_register'] = can_register(user['service_projects'], user.get('role'))
    user['projects_read_at'] = time.time()
    session['portal_user'] = user
    session.modified = True
    token_store.forget_service_tokens_except({p['uuid'] for p in user['service_projects']})
    return None


def _service_token(service):
    """The FABRIC service token to pass to this service's nodes. Returns (token, error)."""
    user = current_user()
    error = _refresh_memberships(user)
    if error:
        return None, error
    project_id = service_project_for(user, _allowed_projects(service))
    if not project_id:
        return None, "You are not a member of this service's FABRIC service project."
    if user.get('signed_in_with') == 'fabric':
        return credmgr_client.service_token(user, project_id, vouch_cookies(request.cookies),
                                            service.name)
    # Logged in on the token test page: pass on the token that was pasted, but only to
    # a service of the project it was made for (it must not reach another project's nodes)
    token = token_store.get()
    if not token:
        return None, "This service needs your FABRIC token. Please log out and log in again."
    # Any of the service's projects that the user is in will do (services from before
    # the one-project rule may allow several)
    mine = {p['uuid'] for p in user.get('service_projects', [])}
    if not token_projects(token) & (set(_allowed_projects(service)) & mine):
        return None, ("The token you logged in with is for another project. Log in with a token "
                      "for this service's project, or sign in with FABRIC.")
    return token, None


@proxy_bp.route(
    '/available_services/<service_name>/proxy/<widget_id>',
    methods=['GET', 'POST']
)
def widget_proxy(service_name, widget_id):
    session_key = f'auth_{service_name}'
    if not session.get(session_key):
        return jsonify({"error": "Not authenticated"}), 401

    service = Service.query.filter_by(name=service_name).first()
    if not service:
        return jsonify({"error": "Service not found"}), 404
    if service.auth_mode == 'link':
        return jsonify({"error": "This service is hosted elsewhere; open its link instead."}), 400
    if service.status != 'active':
        if service.status == 'retired':
            return jsonify({"error": "This service has been retired and can no longer be used."}), 403
        return jsonify({"error": "This service can be used once an admin has approved its security review."}), 403

    bearer_token, error = _service_token(service)
    if error:
        return jsonify({"error": error}), 401

    widgets = json.loads(service.canvas_json)
    widget = next((w for w in widgets if w['id'] == widget_id), None)
    if not widget:
        return jsonify({"error": "Widget not found"}), 404

    # Build the list of allowed nodes for this service
    if service.hosting == 'public':
        allowed_nodes = []   # called at its public address, below
    elif service.nodes_json:
        allowed_nodes = json.loads(service.nodes_json)
    elif service.node_ipv6 and service.node_port:
        allowed_nodes = [{"ipv6": service.node_ipv6, "port": service.node_port}]
    else:
        return jsonify({"error": "No nodes configured for this service"}), 400

    # Default to the first registered node
    target_ipv6 = allowed_nodes[0]['ipv6'] if allowed_nodes else None
    target_port = int(allowed_nodes[0]['port']) if allowed_nodes else None

    # If user selected a specific node, validate it against the allowed list
    node_param = request.args.get('node')
    if node_param and ':' in node_param and allowed_nodes:
        last_colon = node_param.rfind(':')
        requested_ipv6 = node_param[:last_colon]
        try:
            requested_port = int(node_param[last_colon + 1:])
        except ValueError:
            return jsonify({"error": "Invalid port number"}), 400

        valid = any(
            n['ipv6'] == requested_ipv6 and int(n['port']) == requested_port
            for n in allowed_nodes
        )
        if not valid:
            return jsonify({"error": "Invalid node selection"}), 400

        target_ipv6 = requested_ipv6
        target_port = requested_port

    # Forward query params to the target, but strip out our internal 'node' param
    forward_params = {k: v for k, v in request.args.items() if k != 'node'}
    json_body = request.get_json(silent=True) if request.is_json else None

    # Capture request params for audit
    if json_body:
        request_params = json.dumps(json_body)
    elif forward_params:
        request_params = json.dumps(forward_params)
    else:
        request_params = None

    consumer_info = session[session_key]
    resp = None
    try:
        if service.hosting == 'public':
            resp = public_client.call(
                service.link_url, widget['method'], widget['endpoint'], params=forward_params,
                json_body=json_body, bearer_token=bearer_token, user=consumer_info)
        else:
            resp = gateway_client.relay(
                method=widget['method'],
                node_ipv6=target_ipv6,
                node_port=target_port,
                endpoint=widget['endpoint'],
                params=forward_params,
                json_body=json_body,
                bearer_token=bearer_token,
                user=consumer_info,
            )
        response_status = resp.status_code
    except (gateway_client.GatewayError, public_client.PublicServiceError) as e:
        current_app.logger.warning("Widget call to %s failed: %s", service.name, e)
        response_status = 502

    # Log usage
    log_entry = UsageLog(
        service_id=service.id,
        user_id=consumer_info['id'],
        consumer_name=consumer_info['name'],
        widget_id=widget_id,
        endpoint=widget['endpoint'],
        method=widget['method'],
        request_params=request_params,
        response_status=response_status
    )
    db.session.add(log_entry)
    db.session.commit()

    if resp is None:
        return jsonify({"error": "Service unavailable (it could not be reached)"}), 502

    # Force JSON content type to prevent XSS from proxied HTML responses
    return (
        resp.content,
        resp.status_code,
        {"Content-Type": "application/json", "X-Content-Type-Options": "nosniff"}
    )
