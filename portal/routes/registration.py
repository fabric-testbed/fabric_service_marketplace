import ipaddress
import json
import re
import secrets
from datetime import datetime
from urllib.parse import urlparse, urlencode

from sqlalchemy.orm.attributes import flag_modified
from flask import Blueprint, request, jsonify, session, redirect, render_template, current_app, url_for

import jira_client
from access import author_page, author_api
from sqlalchemy.exc import IntegrityError

import public_client
from models import Service, ServiceProjectClaim, User, SERVICE_AUTH_MODES, SERVICE_HOSTINGS, db
from template_generator import generate_flask_template

registration_bp = Blueprint('registration', __name__)

RESERVED_NAMES = {
    'login', 'auth', 'register_service', 'available_services',
    'api', 'static', 'admin', 'my_services', 'favicon.ico'
}

SERVICE_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9\-]{1,48}[a-z0-9]$')
MAX_TITLE_LENGTH = 80
MAX_DETAILS_LENGTH = 4000   # the longer "About this service" text
# Widget endpoints are paths on the service node, e.g. /api/service_config or /v1/measure
ENDPOINT_RE = re.compile(r'^/[A-Za-z0-9_\-./]+$')
# Help desk ticket of a web service's security review, e.g. ABC-123
TICKET_RE = re.compile(r'\b([A-Z][A-Z0-9_]{1,19}-[0-9]{1,9})\b')


def _review_ticket(value):
    """The ticket number in what the owner typed: the number itself or a link to the
    ticket (".../browse/ABC-123"; for a customer portal link, its last part). None if there is none."""
    if not isinstance(value, str):
        return None
    found = TICKET_RE.findall(value.strip().upper())
    return found[-1] if found else None


def _owned_service_projects():
    """The service projects the logged-in user owns (or created): [{"uuid", "name", "owner"}]."""
    return [p for p in session['portal_user'].get('service_projects', []) if p.get('owner')]


def _current_projects(service):
    """The projects a saved service allows. One, except for services registered
    before the one-project rule, which may have several."""
    if service.access_project_ids_json:
        return json.loads(service.access_project_ids_json)
    return [service.access_project_id] if service.access_project_id else []


def _validate_projects(access_project_ids, service):
    """A service belongs to exactly one service project, and only an owner of that
    project may register it. (An edit may keep the project the service has.)"""
    if (not isinstance(access_project_ids, list) or len(access_project_ids) != 1
            or not isinstance(access_project_ids[0], str) or not access_project_ids[0].strip()):
        return "Choose the service project this service belongs to."
    project = access_project_ids[0]
    owned = {p['uuid'] for p in _owned_service_projects()}
    if project not in owned and project != service.access_project_id:
        return "Choose a service project that you own."
    # One service per service project. A service keeps the project it has (some
    # registered before this rule share one); choosing another needs a free one.
    if project != service.access_project_id and current_app.config['ONE_SERVICE_PER_PROJECT']:
        other = _service_using_project(project, service)
        if other:
            return (f"The service project already has a service, {other.display_name}. Each service "
                    "project has one service: choose another project or request a new one.")
    return None


def _service_using_project(project, service=None):
    """The service (other than `service`) that belongs to `project`, or None."""
    query = Service.query.filter(db.or_(Service.access_project_id == project,
                                        Service.access_project_ids_json.contains(f'"{project}"')))
    if service is not None and service.id is not None:
        query = query.filter(Service.id != service.id)
    return query.first()


def _used_projects(service=None):
    """{project uuid: {title, name, mine}} for the service projects the user owns that
    already have a service (other than `service`). Registering, the form offers them
    for updating that service instead; editing, it shows them greyed out."""
    used = {}
    if not current_app.config['ONE_SERVICE_PER_PROJECT']:
        return used
    me = session['portal_user']['id']
    for p in _owned_service_projects():
        other = _service_using_project(p['uuid'], service)
        if other:
            used[p['uuid']] = {'title': other.display_name, 'name': other.name,
                               'mine': other.owner_id == me and other.status != 'retired'}
    return used


def _set_project(service, access_project_ids):
    """Store the (validated, single) project. A service from before the one-project
    rule keeps all its projects for as long as its first project is left unchanged:
    an edit of something else must not take access away from the others."""
    if access_project_ids[0] != service.access_project_id or not _current_projects(service):
        # Take the new project (one service per project): the service's one claim is
        # changed in place, so it never holds two. The claim's unique project refuses
        # a project another service took meanwhile.
        if not current_app.config['ONE_SERVICE_PER_PROJECT']:
            service.project_claim = None
        elif service.project_claim is not None:
            service.project_claim.project_id = access_project_ids[0]
            # Always written, even if it already reads as this project: a request that
            # read the service earlier may load a claim another one changed since, and
            # its save must put service and claim on the same project.
            flag_modified(service.project_claim, 'project_id')
        else:
            service.project_claim = ServiceProjectClaim(project_id=access_project_ids[0])
        service.access_project_id = access_project_ids[0]
        flag_modified(service, 'access_project_id')
        service.access_project_ids_json = json.dumps(access_project_ids)
        service.access_project_name = None
    # Keep the project's name, to show to people who are not members of it (they
    # cannot look it up themselves). Refreshed whenever an owner saves the service.
    names = {p['uuid']: p['name'] for p in _owned_service_projects()}
    if service.access_project_id in names:
        service.access_project_name = names[service.access_project_id]


def _validate_widgets(widgets):
    if not widgets:
        return "At least one widget is required."
    for w in widgets:
        endpoint = w.get('endpoint', '')
        if not ENDPOINT_RE.match(endpoint) or '..' in endpoint or '//' in endpoint:
            return (f"Invalid endpoint '{endpoint}'. Use a path on your node like "
                    f"/api/service_config or /v1/measure (letters, digits, - _ . /).")
        if endpoint.rstrip('/') == '/health':
            return "/health is used by the app's health check; choose another endpoint."
        if w.get('method') not in ('GET', 'POST'):
            return "Widget method must be GET or POST."
    return None


def _validate_nodes(nodes):
    if not nodes or not isinstance(nodes, list) or not all(
        n.get('name') and n.get('ipv6') and n.get('port') for n in nodes
    ):
        return "Add at least one node; each node needs a name, an address and a port."

    # Node addresses must be inside a service node network (FABnetv6 or FABNetv4)
    networks = [ipaddress.ip_network(v.strip(), strict=False)
                for v in current_app.config['SERVICE_NODE_NETWORK'].split(',') if v.strip()]
    for n in nodes:
        try:
            address = ipaddress.ip_address(str(n['ipv6']).strip())
        except ValueError:
            return f"Node {n['name']}: '{n['ipv6']}' is not an IP address."
        # Same version only: an IPv4 address is never "in" an IPv6 network
        if not any(address.version == net.version and address in net for net in networks):
            allowed = ' or '.join(str(net) for net in networks)
            return (f"Node {n['name']}: {address} is not a FABnet address. "
                    f"It must be inside {allowed}.")
        n['ipv6'] = str(address)
        try:
            port = int(n['port'])
            if port < 1 or port > 65535:
                raise ValueError
        except (ValueError, TypeError):
            return f"Invalid port for node {n['name']}"
    return None


def _validate_link_url(url):
    parsed = urlparse(url or '')
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return "Enter the service's web address, starting with https://"
    return None


def _validate_public_address(url, api):
    """A public service's address: the web address users open, or (`api`) the base
    address the portal calls with the user's token, which must be HTTPS. Its host is
    a DNS name or a public IP address, never a FABnet or private one."""
    url = (url or '').strip()
    parsed = urlparse(url)
    if api and parsed.scheme != 'https' and not (
            parsed.scheme == 'http' and current_app.config['PUBLIC_SERVICE_ALLOW_PRIVATE']):
        return ("Enter the address of your service's API, starting with https:// (the portal "
                "sends users' FABRIC tokens to it), e.g. https://api.example.org:8443")
    error = _validate_link_url(url)
    if error:
        return error
    if parsed.username or parsed.password:
        return "The address cannot contain a user name or password."
    if api and (parsed.query or parsed.fragment):
        return "Give the base address only, without ? or #: the endpoint goes in the widget."
    try:
        parsed.port
    except ValueError:
        return "The port in the address is not valid."
    try:
        ip = ipaddress.ip_address(parsed.hostname.strip('[]'))
    except ValueError:
        return None   # a DNS name: checked again on every call (public_client)
    return public_client.address_problem(ip)


def _input_mode(data):
    """(hosting, auth_mode, error) from the form: where the service runs, and whether it
    has a web interface of its own. Only a public one can be opened directly; on FABnet
    (which browsers cannot reach) users call it through its page here."""
    auth_mode = data.get('auth_mode')
    if auth_mode is not None and auth_mode not in SERVICE_AUTH_MODES:
        return None, None, "Unknown access mode."
    hosting = data.get('hosting') or ('public' if auth_mode == 'link' else 'fabnet')
    if hosting not in SERVICE_HOSTINGS:
        return None, None, "Choose where the service runs: on FABRIC nodes or at a public address."
    web_interface = data.get('web_interface')
    if web_interface is None:
        web_interface = auth_mode == 'link'
    if hosting == 'public' and web_interface is True:
        return hosting, 'link', None
    return hosting, 'fabric_token', None


def _location(service):
    """Where a service runs, how it is reached and which endpoints the portal calls:
    what its security review is about. Changing it sends the service for review again
    (labels, help texts and fields of the widget do not)."""
    if service.nodes_json:
        nodes = json.loads(service.nodes_json)
    elif service.node_ipv6 and service.node_port:   # registered before services had several nodes
        nodes = [{'ipv6': service.node_ipv6, 'port': service.node_port}]
    else:
        nodes = []
    widgets = json.loads(service.canvas_json) if service.canvas_json else []
    return (service.hosting, service.auth_mode, service.link_url or None,
            tuple(sorted((str(n['ipv6']), int(n['port'])) for n in nodes)),
            tuple(sorted((str(w.get('method')), str(w.get('endpoint'))) for w in widgets)))


def _apply_service_input(service, data):
    """Validate the form and copy it onto `service`. Returns (error, needs_review):
    a new service, a rejected one, and one whose location changed are sent for
    security review (status 'pending'; the caller files it)."""
    hosting, auth_mode, error = _input_mode(data)
    if error:
        return error, False
    if service.status == 'requested':
        return "This web service request is waiting for its security review; an admin adds its details.", False
    # The name people see; the short name (service.name) is the one in the address
    title = data.get('title') or ''
    if not isinstance(title, str) or len(title.strip()) > MAX_TITLE_LENGTH:
        return f"The service name can be at most {MAX_TITLE_LENGTH} characters.", False
    details = data.get('details') or ''
    if not isinstance(details, str) or len(details) > MAX_DETAILS_LENGTH:
        return f"The text about the service can be at most {MAX_DETAILS_LENGTH} characters.", False
    title = title.strip()
    before = _location(service) if service.id is not None else None

    access_project_ids = data.get('access_project_ids') or []
    widgets = data.get('widgets') or []
    nodes = data.get('nodes') or []
    url = (data.get('link_url') or '').strip()
    if auth_mode == 'link':
        error = (_validate_projects(access_project_ids, service)
                 or _validate_public_address(url, api=False))
    elif hosting == 'public':
        error = (_validate_projects(access_project_ids, service)
                 or _validate_public_address(url, api=True) or _validate_widgets(widgets))
    else:
        error = (_validate_projects(access_project_ids, service)
                 or _validate_widgets(widgets) or _validate_nodes(nodes))
    if error:
        return error, False

    _set_project(service, access_project_ids)
    if hosting == 'fabnet':
        # First node also goes in the legacy single-value columns
        service.link_url = None
        service.node_ipv6 = nodes[0]['ipv6']
        service.node_port = int(nodes[0]['port'])
        service.nodes_json = json.dumps(nodes)
    else:
        service.link_url = url.rstrip('/') if auth_mode == 'fabric_token' else url
        service.node_ipv6 = service.node_port = service.nodes_json = None
    service.canvas_json = json.dumps(widgets if auth_mode == 'fabric_token' else [])
    service.hosting = hosting
    service.auth_mode = auth_mode
    service.title = title or None
    service.allow_owner_email = data.get('allow_owner_email') is True
    service.description = data.get('description', '')
    service.details = details.strip() or None
    service.icon_color = data.get('icon_color', '#3B82F6')

    # A retired one stays retired (only an admin restores it; update_service refuses it)
    needs_review = service.status != 'retired' and (
        before is None or service.status == 'rejected' or _location(service) != before)
    if needs_review:
        service.status = 'pending'
        service.review_ticket = None
        # The help desk form asks whether this is a new service or an update of one
        service.review_is_update = before is not None
    return None, needs_review


RETIRED = "This service was retired by an admin and cannot be changed. Ask an admin to restore it."

PROJECT_TAKEN = ("The service project already has a service: another one was registered "
                 "under it just now. Choose another project or request a new one.")


def _commit_service():
    """Commit; False if another service took the project in the meantime."""
    try:
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


def _form_answers(service):
    """A service's answers to help desk form 134, in the form's order and wording, so
    its owner can copy each one into the matching question."""
    nodes = json.loads(service.nodes_json) if service.nodes_json else []
    widgets = json.loads(service.canvas_json) if service.canvas_json else []
    public = service.hosting != 'fabnet'
    lines = [
        "This request is for: " + ("Update of an existing service" if service.review_is_update
                                   else "Review of a new service"),
        f"Name: {service.display_name}",
        "Where it runs: " + ("At a public address" if public else "On FABRIC nodes over FABnet"),
        "Own web interface: " + ("Yes" if service.auth_mode == 'link' else "No"),
    ]
    if public:
        lines.append(f"Address: {service.link_url}")
    lines += [
        f"Short Description: {service.description or '-'}",
        f"Long Description: {service.details or '-'}",
        "Nodes and endpoints:" + ("" if nodes or widgets else " -"),
        *[f"  Node {n['name']}: {n['ipv6']} port {n['port']}" for n in nodes],
        *[f"  Endpoint: {w.get('method')} {w.get('endpoint')}" for w in widgets],
        "Access requests by email: " + ("Yes" if service.allow_owner_email else "No"),
    ]
    return lines


def _review_text(service):
    """(summary, description) of the security review a service needs now: a service
    waiting for approval, or (from before the details were part of registering) a web
    service request. None if it needs none."""
    base = request.host_url.rstrip('/')
    project = f"{service.access_project_name or 'service project'} ({service.access_project_id})"
    owner = service.owner
    requester = f"{owner.username} <{owner.email or 'no email'}> (FABRIC {owner.fabric_uuid})" if owner else '-'
    if service.status == 'requested':
        return (f"Web service request: {service.access_project_name or service.access_project_id}",
                "\n".join([
                    "Request for a Web Service on the FABRIC Service Marketplace.",
                    f"Service project: {project}",
                    f"Requested by: {requester}",
                    f"Request: {service.name}",
                    "",
                    "Please give the service's name, web address and a short description.",
                    f"Admins add it to the Marketplace once reviewed: {base}/admin",
                ]))
    if service.status == 'pending':
        return (f"Security review{' (update)' if service.review_is_update else ''}: {service.display_name}",
                "\n".join([
                    *_form_answers(service),
                    "",
                    f"Service project: {project}",
                    f"Requested by: {requester}",
                    f"Marketplace page: {base}/available_services/{service.name}",
                    f"Admins approve it once reviewed: {base}/admin",
                ]))
    return None


def _file_review(service):
    """With a help desk account set up: file the review the service needs now.
    Returns (ticket or None, error or None)."""
    if not jira_client.enabled():
        return None, None
    summary, description = _review_text(service)
    owner = service.owner or User.query.get(service.owner_id)
    return jira_client.create_review_request(summary, description,
                                             on_behalf_of=owner.email if owner else None)


def review_form_url(service):
    """The help desk form for the review a service needs now, its Service Project UUID
    and Name fields filled in from the link. The form's other questions cannot be filled from a
    link: the owner copies the review text (review_text) into them. None when it needs
    no review or the portal files reviews itself."""
    form = current_app.config['WEB_SERVICE_REVIEW_URL']
    if not form or jira_client.enabled() or not _review_text(service):
        return None
    fields = {current_app.config['JIRA_PROJECT_UUID_FIELD']: service.access_project_id,
              current_app.config['JIRA_PROJECT_NAME_FIELD']: service.access_project_name}
    fields = {field: value for field, value in fields.items() if field and value}
    if not fields:
        return form
    return f"{form}{'&' if '?' in form else '?'}{urlencode(fields)}"


def review_text(service):
    """The security review a service needs now, as text to copy into the form; None if none."""
    text = _review_text(service)
    return f"{text[0]}\n\n{text[1]}" if text else None


@registration_bp.app_context_processor
def _review_form_helper():
    # Pages that list services waiting for approval link to their review form
    return {'review_form_url': review_form_url, 'review_text': review_text}


def _template_for(service):
    """The Flask app the author runs, or None for a service with its own web interface."""
    if service.auth_mode == 'link':
        return None
    nodes = json.loads(service.nodes_json) if service.nodes_json else []
    port = nodes[0]['port'] if nodes else (service.node_port or 8080)
    projects = (json.loads(service.access_project_ids_json)
                if service.access_project_ids_json else [service.access_project_id])
    return generate_flask_template(json.loads(service.canvas_json), port,
                                   allowed_projects=projects)


@registration_bp.route('/register_service')
@author_page
def register_service_page():
    # Without a service project there is nothing to fill in: show how to request one
    # instead of the form (admins too). Projects that have a service are offered for
    # updating it.
    if not _owned_service_projects():
        return render_template('not_author.html'), 403
    return render_template('register_service.html', used_projects=_used_projects())


@registration_bp.route('/api/register_service', methods=['POST'])
@author_api
def register_service():
    data = request.json or {}
    service_name = data.get('service_name', '').strip().lower()

    if not SERVICE_NAME_RE.match(service_name):
        return jsonify({
            "field": "service_name",
            "error": "The address can only have lowercase letters, numbers and hyphens: "
                     "3 to 50 characters, starting and ending with a letter or number."
        }), 400
    if service_name in RESERVED_NAMES:
        return jsonify({"field": "service_name",
                        "error": "That address is reserved. Please choose another."}), 400
    if Service.query.filter_by(name=service_name).first():
        return jsonify({"field": "service_name",
                        "error": "Another service already uses that address. Please choose another."}), 409

    service = Service(
        name=service_name,
        owner_id=session['portal_user']['id'],
    )
    error, _ = _apply_service_input(service, data)
    if error:
        return jsonify({"error": error}), 400
    error = _send_for_review(service)
    if error:
        return jsonify({"error": error}), 502
    db.session.add(service)
    if not _commit_service():
        return jsonify({"error": PROJECT_TAKEN}), 409

    return jsonify({
        "status": service.status,
        "message": "Service sent for security review.",
        "review_ticket": service.review_ticket,
        "review_form_url": review_form_url(service),
        "url": f"/available_services/{service_name}",
        "flask_template": _template_for(service)
    }), 201


def _send_for_review(service):
    """File the security review of a service that needs one (with a help desk account).
    Returns an error, or None."""
    service.owner = service.owner or User.query.get(service.owner_id)
    ticket, error = _file_review(service)
    if error:
        db.session.rollback()   # setting the owner may have added it to the session
        return error
    service.review_ticket = ticket
    return None


@registration_bp.route('/api/preview_template', methods=['POST'])
@author_api
def preview_template():
    """Generate a Flask template preview without saving anything."""
    data = request.json or {}
    if _input_mode(data)[1] != 'fabric_token':
        return jsonify({"template": None}), 200
    try:
        port = int(data.get('port', 8080))
    except (TypeError, ValueError):
        port = 8080
    try:
        template = generate_flask_template(
            data.get('widgets', []), port,
            allowed_projects=data.get('access_project_ids') or [])
        return jsonify({"template": template}), 200
    except Exception:
        return jsonify({"error": "Failed to generate template"}), 500


@registration_bp.route('/edit_service/<service_name>')
@author_page
def edit_service_page(service_name):
    service = Service.query.filter_by(name=service_name).first_or_404()
    if service.owner_id != session['portal_user']['id'] or service.status == 'retired':
        # A retired service cannot be edited (see update_service): its page says why
        return redirect(url_for('services.service_page', service_name=service.name))

    # Build the service data for pre-filling the form
    if service.access_project_ids_json:
        projects = json.loads(service.access_project_ids_json)
    else:
        projects = [service.access_project_id] if service.access_project_id else []
    service_data = {
        'name': service.name,
        'title': service.display_name,
        'allow_owner_email': bool(service.allow_owner_email),
        'description': service.description or '',
        'details': service.details or '',
        'icon_color': service.icon_color or '#3B82F6',
        'auth_mode': service.auth_mode,
        'hosting': service.hosting,
        'link_url': service.link_url or '',
        'status': service.status,
        'review_ticket': service.review_ticket or '',
        'nodes': json.loads(service.nodes_json) if service.nodes_json else [],
        'access_project_ids': projects,
        'widgets': json.loads(service.canvas_json),
    }
    return render_template('register_service.html',
                           edit_mode=True,
                           service_data=service_data,
                           used_projects=_used_projects(service))


@registration_bp.route('/api/update_service', methods=['POST'])
@author_api
def update_service():
    data = request.json or {}
    service_name = data.get('service_name', '').strip().lower()

    service = Service.query.filter_by(name=service_name).first()
    if not service:
        return jsonify({"error": "Service not found."}), 404
    if service.owner_id != session['portal_user']['id']:
        return jsonify({"error": "You don't own this service."}), 403
    # Lock the service first, and only while it is not retired: changing a retired one
    # (its project above all, which would free the old one for a new service) would get
    # around the retirement, and only an admin restores it. Nothing is changed in the
    # session yet, so this statement writes only updated_at. Once it has run, a
    # retirement (one statement, for a listed service only) waits for this edit to
    # finish; one that came first makes it match no row.
    saved = (Service.query.filter(Service.id == service.id, Service.status != 'retired')
             .update({'updated_at': datetime.utcnow()}, synchronize_session=False))
    if not saved:
        db.session.rollback()
        return jsonify({"error": RETIRED}), 403
    # Edit what is saved now, not what was read before the lock (an admin may have
    # approved, rejected or retired it in between)
    db.session.refresh(service)
    if service.status == 'retired':
        db.session.rollback()
        return jsonify({"error": RETIRED}), 403

    error, needs_review = _apply_service_input(service, data)
    if error:
        db.session.rollback()
        return jsonify({"error": error}), 400
    if needs_review:
        error = _send_for_review(service)
        if error:
            return jsonify({"error": error}), 502
    if not _commit_service():
        return jsonify({"error": PROJECT_TAKEN}), 409

    return jsonify({"message": "Service sent for security review." if needs_review else "Service updated.",
                    "status": service.status, "review_needed": needs_review,
                    "review_ticket": service.review_ticket,
                    "url": f"/available_services/{service_name}"}), 200


@registration_bp.route('/register_service/success/<service_name>')
@author_page
def register_success(service_name):
    service = Service.query.filter_by(name=service_name).first_or_404()
    nodes = json.loads(service.nodes_json) if service.nodes_json else []
    return render_template('register_success.html',
                           service=service, nodes=nodes,
                           review_form_url=review_form_url(service),
                           flask_template=_template_for(service))
