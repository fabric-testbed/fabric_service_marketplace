import ipaddress
import json
import re
import secrets
from datetime import datetime
from urllib.parse import urlparse, urlencode

from sqlalchemy.orm.attributes import flag_modified
from flask import Blueprint, request, jsonify, session, redirect, render_template, current_app, url_for, abort

import jira_client
import service_images
from access import author_page, author_api, manages_service
from sqlalchemy.exc import IntegrityError

from models import Service, ServiceProjectClaim, User, SERVICE_AUTH_MODES, SERVICE_HOSTINGS, db
from template_generator import generate_flask_template, generate_auth_snippet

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
# Names of a widget's input fields and keys of its results: they become variable names
# and keys in the generated app, and parameter names in the calls to the service
FIELD_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,49}$')
COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')
MAX_DESCRIPTION_LENGTH = 600
MAX_LABEL_LENGTH = 200       # labels and help texts of a widget
MAX_INSTRUCTIONS_LENGTH = 2000
MAX_FIELDS = 30              # input fields, and results, of a widget
MAX_NODES = 10
MAX_WIDGETS = 5
TICKET_RE = re.compile(r'\b([A-Z][A-Z0-9_]{1,19}-[0-9]{1,9})\b')


class FieldError(str):
    """A problem with what the owner entered, and the form field it is about."""
    def __new__(cls, message, field=None):
        error = super().__new__(cls, message)
        error.field = field
        return error


def _error_json(error):
    return {"error": str(error), "field": getattr(error, 'field', None)}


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
        return FieldError("Choose the service project this service belongs to.", 'project')
    project = access_project_ids[0]
    owned = {p['uuid'] for p in _owned_service_projects()}
    if project not in owned and project != service.access_project_id:
        return FieldError("Choose a service project that you own.", 'project')
    # One service per service project. A service keeps the project it has (some
    # registered before this rule share one); choosing another needs a free one.
    if project != service.access_project_id and current_app.config['ONE_SERVICE_PER_PROJECT']:
        other = _service_using_project(project, service)
        if other:
            return FieldError(
                f"The service project already has a service, {other.display_name}. Each service "
                "project has one service: choose another project or request a new one.", 'project')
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
    me = session['portal_user']
    for p in _owned_service_projects():
        other = _service_using_project(p['uuid'], service)
        if other:
            # mine: this user can update it (every owner of its project can, see manages_service)
            used[p['uuid']] = {'title': other.display_name, 'name': other.name,
                               'mine': manages_service(me, other) and other.status != 'retired'}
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


def _text(value, limit):
    """Is this a one-line text of at most `limit` characters (or nothing)?"""
    return value is None or (isinstance(value, str) and len(value) <= limit
                             and not any(ord(c) < 32 for c in value))


def _validate_fields(fields, name_key, text_keys, what):
    """A widget's input fields or results: a list of {name_key: identifier, texts...}."""
    if fields is None:
        return None
    if not isinstance(fields, list) or len(fields) > MAX_FIELDS or not all(isinstance(f, dict) for f in fields):
        return FieldError(f"A form can have at most {MAX_FIELDS} {what}.", 'widget')
    names = []
    for f in fields:
        name = f.get(name_key)
        if not isinstance(name, str) or not FIELD_NAME_RE.match(name):
            return FieldError(
                f"'{str(name)[:60]}' cannot be used as a name: use letters, digits and _ only, not "
                f"starting with a digit (e.g. start_time). The label next to it can be any text.", 'widget')
        if name in names:
            return FieldError(f"The name '{name}' is used twice.", 'widget')
        names.append(name)
        if not all(_text(f.get(k), MAX_LABEL_LENGTH) for k in text_keys):
            return FieldError(f"Labels and help texts can be at most {MAX_LABEL_LENGTH} characters, on one line.",
                              'widget')
    return None


def _validate_widgets(widgets):
    # The form registers one; services registered through the API may have a few
    if (not isinstance(widgets, list) or not 1 <= len(widgets) <= MAX_WIDGETS
            or not all(isinstance(w, dict) for w in widgets)):
        return FieldError("Describe the form users fill in: its title and endpoint.", 'widget')
    if len({w.get('id') for w in widgets if isinstance(w.get('id'), str)}) != len(widgets):
        return FieldError("Each form needs its own ID.", 'widget')
    for w in widgets:
        endpoint = w.get('endpoint', '')
        if not isinstance(endpoint, str) or not ENDPOINT_RE.match(endpoint) or '..' in endpoint or '//' in endpoint:
            return FieldError(f"Invalid endpoint '{str(endpoint)[:80]}'. Use a path on your node like "
                              f"/api/service_config or /v1/measure (letters, digits, - _ . /).", 'endpoint')
        if len(endpoint) > 200:
            return FieldError("The endpoint can be at most 200 characters.", 'endpoint')
        if endpoint.rstrip('/') == '/health':
            return FieldError("/health is used by the app's health check; choose another endpoint.", 'endpoint')
        if w.get('method') not in ('GET', 'POST'):
            return FieldError("Widget method must be GET or POST.", 'widget')
        if not isinstance(w.get('id'), str) or not FIELD_NAME_RE.match(w['id']):
            return FieldError("The form has no valid ID.", 'widget')
        label = w.get('label')
        if not isinstance(label, str) or not label.strip() or not _text(label, MAX_LABEL_LENGTH):
            return FieldError(f"Give the form a title (at most {MAX_LABEL_LENGTH} characters).", 'label')
        instructions = w.get('instructions')
        if instructions is not None and (not isinstance(instructions, str)
                                         or len(instructions) > MAX_INSTRUCTIONS_LENGTH):
            return FieldError(f"The instructions can be at most {MAX_INSTRUCTIONS_LENGTH} characters.", 'widget')
        error = (_validate_fields(w.get('input_fields'), 'name', ('label', 'help_text'), 'input fields')
                 or _validate_fields(w.get('output_fields'), 'key', ('label', 'description'), 'results'))
        if error:
            return error
    return None


def _validate_nodes(nodes):
    if not nodes or not isinstance(nodes, list) or not all(
        isinstance(n, dict) and n.get('name') and n.get('ipv6') and n.get('port') for n in nodes
    ):
        return FieldError("Add at least one node; each node needs a name, an address and a port.", 'nodes')
    if len(nodes) > MAX_NODES:
        return FieldError(f"A service can have at most {MAX_NODES} nodes.", 'nodes')

    # Node addresses must be inside a service node network (FABnetv6 or FABNetv4)
    networks = [ipaddress.ip_network(v.strip(), strict=False)
                for v in current_app.config['SERVICE_NODE_NETWORK'].split(',') if v.strip()]
    for i, n in enumerate(nodes):
        if not isinstance(n['name'], str) or not _text(n['name'], 80):
            return FieldError("A node's name can be at most 80 characters.", f'node:{i}:name')
        try:
            address = ipaddress.ip_address(str(n['ipv6']).strip())
        except ValueError:
            return FieldError(f"Node {n['name']}: '{str(n['ipv6'])[:80]}' is not an IP address.", f'node:{i}:address')
        # Same version only: an IPv4 address is never "in" an IPv6 network
        if not any(address.version == net.version and address in net for net in networks):
            allowed = ' or '.join(str(net) for net in networks)
            return FieldError(f"Node {n['name']}: {address} is not a FABnet address. "
                              f"It must be inside {allowed}.", f'node:{i}:address')
        n['ipv6'] = str(address)
        try:
            port = int(n['port'])
            if port < 1 or port > 65535:
                raise ValueError
        except (ValueError, TypeError):
            return FieldError(f"Invalid port for node {n['name']}", f'node:{i}:port')
        n['port'] = port
    return None


def address_problem(ip):
    """Why this address (an ip_address) cannot be a public service's, or None."""
    networks = [ipaddress.ip_network(v.strip(), strict=False)
                for v in current_app.config['SERVICE_NODE_NETWORK'].split(',') if v.strip()]
    if any(ip.version == net.version and ip in net for net in networks):
        return f"{ip} is a FABnet address: choose \"On FABRIC nodes\" for a service on FABnet."
    if current_app.config['PUBLIC_SERVICE_ALLOW_PRIVATE']:
        return None   # development and tests only
    if not ip.is_global:
        return f"{ip} is not a public address."
    return None


def _validate_public_address(url, api=False):
    """A public service's address, which users open: HTTPS only (they send their FABRIC
    token to it, or sign in there). Its host is a DNS name or a public IP address,
    never a FABnet or private one. (`api` is kept for callers; it changes nothing.)"""
    def bad(message):
        return FieldError(message, 'link_url')
    if not isinstance(url, str) or len(url) > 500:
        return bad("Enter the service's web address, starting with https://")
    parsed = urlparse(url)
    if parsed.scheme != 'https' and not (
            parsed.scheme == 'http' and current_app.config['PUBLIC_SERVICE_ALLOW_PRIVATE']):
        return bad("Enter the service's address, starting with https:// (users send their "
                   "FABRIC token to it, or sign in there).")
    try:
        port, host = parsed.port, parsed.hostname
    except ValueError:
        return bad("The port in the address is not valid.")
    if not host:
        return bad("Enter the service's web address, starting with https://")
    if parsed.username or parsed.password:
        return bad("The address cannot contain a user name or password.")
    try:
        ip = ipaddress.ip_address(host.strip('[]'))
    except ValueError:
        return None   # a DNS name
    problem = address_problem(ip)
    return bad(problem) if problem else None


def _input_mode(data):
    """(hosting, auth_mode, error) from the form: where the service runs. A public
    service is opened by its users directly, so the portal only links to it ('link').
    On FABnet, which browsers cannot reach, users call it through its page here
    ('fabric_token'), through the gateway."""
    auth_mode = data.get('auth_mode')
    if auth_mode is not None and auth_mode not in SERVICE_AUTH_MODES:
        return None, None, "Unknown access mode."
    hosting = data.get('hosting') or ('public' if auth_mode == 'link' else 'fabnet')
    if hosting not in SERVICE_HOSTINGS:
        return None, None, FieldError("Choose where the service runs: on FABRIC nodes or at a public address.")
    return hosting, ('link' if hosting == 'public' else 'fabric_token'), None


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


MAX_TAGS = 6
MAX_TAG_LENGTH = 24
TAG_RE = re.compile(r'^[a-z0-9][a-z0-9 .+-]*$')
# The FABRIC badge is an admin's mark (Service.fabric_hosted), not a tag anyone can give
RESERVED_TAGS = {'fabric team', 'fabric-team', 'fabric hosted', 'fabric-hosted', 'hosted by fabric',
                 'official', 'featured', 'verified'}


def _validate_tags(tags):
    """(tags, error): the owner's tags, lowercased, without repeats."""
    if tags is None:
        return [], None
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return None, FieldError("Tags are a list of words.", 'tags')
    clean = []
    for tag in tags:
        tag = ' '.join(tag.lower().split())
        if not tag or tag in clean:
            continue
        if len(tag) > MAX_TAG_LENGTH or not TAG_RE.match(tag):
            return None, FieldError(f'"{tag[:40]}" is not a tag: use at most {MAX_TAG_LENGTH} lowercase '
                                    'letters, digits, spaces, hyphens, dots or +.', 'tags')
        if tag in RESERVED_TAGS:
            return None, FieldError(f'"{tag}" cannot be used as a tag: services run by the FABRIC '
                                    'team are marked by an admin.', 'tags')
        clean.append(tag)
    if len(clean) > MAX_TAGS:
        return None, FieldError(f"A service can have at most {MAX_TAGS} tags.", 'tags')
    return clean, None


def all_tags():
    """Every tag of a listed service, for suggestions in the form."""
    tags = set()
    for svc in Service.query.filter_by(status='active').all():
        tags.update(svc.tags)
    return sorted(tags)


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
    if not isinstance(title, str) or not _text(title.strip(), MAX_TITLE_LENGTH):
        return FieldError(f"The service name can be at most {MAX_TITLE_LENGTH} characters.", 'title'), False
    description = data.get('description') or ''
    if not isinstance(description, str) or not _text(description.strip(), MAX_DESCRIPTION_LENGTH):
        return FieldError(f"The description is one line of at most {MAX_DESCRIPTION_LENGTH} characters; "
                          "longer text goes in \"About this service\".", 'description'), False
    details = data.get('details') or ''
    if not isinstance(details, str) or len(details) > MAX_DETAILS_LENGTH:
        return FieldError(f"The text about the service can be at most {MAX_DETAILS_LENGTH} characters.",
                          'details'), False
    icon_color = data.get('icon_color') or '#3B82F6'
    if not isinstance(icon_color, str) or not COLOR_RE.match(icon_color):
        return FieldError("The icon color must look like #3B82F6."), False
    tags, error = _validate_tags(data.get('tags'))
    if error:
        return error, False
    # The card's picture: a data: URL to set it, null to remove it, left out to keep it
    image = image_hash = None
    if data.get('image'):
        try:
            image, image_hash = service_images.from_data_url(data['image'])
        except service_images.ImageError as e:
            return FieldError(str(e), 'image'), False
    title = title.strip()
    before = _location(service) if service.id is not None else None
    checked_tokens = service.fabric_auth is True   # as it was reviewed

    access_project_ids = data.get('access_project_ids') or []
    widgets = data.get('widgets') or []
    nodes = data.get('nodes') or []
    url = data.get('link_url') or ''
    url = url.strip() if isinstance(url, str) else url
    # Does the service check its users' FABRIC tokens itself? (No: its owner is given
    # the code to add.) Asked of every service; an older client may not send it.
    fabric_auth = data.get('fabric_auth')
    if fabric_auth is not None and not isinstance(fabric_auth, bool):
        return FieldError("Say whether the service checks FABRIC tokens itself.", 'fabric_auth'), False
    if hosting == 'public':
        error = (_validate_projects(access_project_ids, service)
                 or _validate_public_address(url))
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
        service.link_url = url
        service.node_ipv6 = service.node_port = service.nodes_json = None
    service.canvas_json = json.dumps(widgets if auth_mode == 'fabric_token' else [])
    service.hosting = hosting
    service.auth_mode = auth_mode
    if fabric_auth is not None:
        service.fabric_auth = fabric_auth
    service.title = title or None
    service.allow_owner_email = data.get('allow_owner_email') is True
    service.description = description.strip()
    service.details = details.strip() or None
    service.icon_color = icon_color
    # Older clients do not send tags: keep the ones the service has
    if 'tags' in data:
        service.tags_json = json.dumps(tags) if tags else None
    # Like the tags, the picture is not part of what is reviewed
    if 'image' in data:
        service.image, service.image_hash = image, image_hash

    # A retired one stays retired (only an admin restores it; update_service refuses it)
    # Saying that a service reviewed as checking FABRIC tokens no longer does is a
    # change of what was reviewed, like a change of where it runs. (The other way,
    # "it checks them now", is not: nothing was approved without the check in place.)
    needs_review = service.status != 'retired' and (
        before is None or service.status == 'rejected' or _location(service) != before
        or (checked_tokens and service.fabric_auth is False))
    if needs_review:
        service.status = 'pending'
        service.review_ticket = None
        # The help desk form asks whether this is a new service or an update of one
        service.review_is_update = before is not None
    return None, needs_review


RETIRED = "This service was retired by an admin and cannot be changed. Ask an admin to restore it."

REVIEW_AGAIN = ("This changes where the service runs, which endpoint is called, or whether it checks "
                "FABRIC tokens, so it needs a new "
                "security review: the service is taken off the list, and cannot be used, until an "
                "admin approves it again.")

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
    ]
    if public:
        lines.append(f"Address: {service.link_url}")
    if service.fabric_auth is not None:
        # Not asked of services registered before the question was
        lines.append("Authenticates users with their FABRIC token: " + (
            "Yes, it already checks them" if service.fabric_auth
            else "No, not yet (its owner was given the code to add: check that it is in place)"))
    lines += [
        f"Short Description: {service.description or '-'}",
        f"Long Description: {service.details or '-'}",
        "Nodes and endpoints:" + ("" if nodes or widgets else " -"),
        *[f"  Node {n['name']}: {n['ipv6']} port {n['port']}" for n in nodes],
        *[f"  Endpoint: {w.get('method')} {w.get('endpoint')}" for w in widgets],
        "Access requests by email: " + ("Yes" if service.allow_owner_email else "No"),
        f"Marketplace page: {request.host_url.rstrip('/')}/available_services/{service.name}",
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


def _allowed_project_ids(service):
    return (json.loads(service.access_project_ids_json)
            if service.access_project_ids_json else [service.access_project_id])


def _template_for(service):
    """The code its owner adds: for a public service that does not check FABRIC tokens
    yet, the token check to put in it; for a FABnet service, the Flask app to run on
    its nodes. None when there is nothing to add: the service checks tokens itself."""
    if service.hosting == 'public':
        return generate_auth_snippet(_allowed_project_ids(service)) if service.fabric_auth is False else None
    if service.fabric_auth:
        return None
    nodes = json.loads(service.nodes_json) if service.nodes_json else []
    port = nodes[0]['port'] if nodes else (service.node_port or 8080)
    return generate_flask_template(json.loads(service.canvas_json), port,
                                   allowed_projects=_allowed_project_ids(service))


@registration_bp.route('/register_service')
@author_page
def register_service_page():
    # Without a service project there is nothing to fill in: show how to request one
    # instead of the form (admins too). Projects that have a service are offered for
    # updating it.
    if not _owned_service_projects():
        return render_template('not_author.html'), 403
    return render_template('register_service.html', used_projects=_used_projects(), known_tags=all_tags())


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
        return jsonify(_error_json(error)), 400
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


@registration_bp.route('/api/service_name_available')
@author_api
def service_name_available():
    """Is this page address free? Asked by the form while the owner types."""
    name = request.args.get('name', '').strip().lower()
    free = (bool(SERVICE_NAME_RE.match(name)) and name not in RESERVED_NAMES
            and not Service.query.filter_by(name=name).first())
    return jsonify({"available": free}), 200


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
    projects = data.get('access_project_ids') or []
    if not (isinstance(projects, list) and all(isinstance(p, str) for p in projects)):
        return jsonify({"error": "Unknown project."}), 400
    if _input_mode(data)[0] == 'public':
        # A public service is not called by the portal: the code is the token check
        return jsonify({"template": generate_auth_snippet(projects)}), 200
    try:
        port = int(data.get('port', 8080))
    except (TypeError, ValueError):
        port = 8080
    try:
        widgets = data.get('widgets') or []
        if _validate_widgets(widgets):
            return jsonify({"error": str(_validate_widgets(widgets))}), 400
        template = generate_flask_template(widgets, port, allowed_projects=projects)
        return jsonify({"template": template}), 200
    except Exception:
        return jsonify({"error": "Failed to generate template"}), 500


@registration_bp.route('/edit_service/<service_name>')
@author_page
def edit_service_page(service_name):
    service = Service.query.filter_by(name=service_name).first_or_404()
    if not manages_service(session['portal_user'], service) or service.status == 'retired':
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
        'tags': service.tags,
        'image_url': service.image_url,
        'auth_mode': service.auth_mode,
        'hosting': service.hosting,
        'fabric_auth': service.fabric_auth,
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
                           used_projects=_used_projects(service), known_tags=all_tags())


@registration_bp.route('/api/update_service', methods=['POST'])
@author_api
def update_service():
    data = request.json or {}
    service_name = data.get('service_name', '').strip().lower()

    service = Service.query.filter_by(name=service_name).first()
    if not service:
        return jsonify({"error": "Service not found."}), 404
    if not manages_service(session['portal_user'], service):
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

    was_active = service.status == 'active'
    error, needs_review = _apply_service_input(service, data)
    if error:
        db.session.rollback()
        return jsonify(_error_json(error)), 400
    if needs_review and was_active and data.get('confirm_review') is not True:
        # The change takes a listed service off the list until an admin approves it
        # again: nothing is saved until its owner says that is what they want
        db.session.rollback()
        return jsonify({"confirm_review": True, "error": REVIEW_AGAIN}), 409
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
    me = User.query.get(session['portal_user']['id'])
    if not manages_service(session['portal_user'], service) and not (me and me.role == 'admin'):
        # It shows the service's nodes and its review request (with the owner's email)
        abort(404)
    nodes = json.loads(service.nodes_json) if service.nodes_json else []
    return render_template('register_success.html',
                           service=service, nodes=nodes,
                           review_form_url=review_form_url(service),
                           flask_template=_template_for(service))
