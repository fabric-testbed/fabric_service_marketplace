"""
Stand-in for FABRIC's user service (https://uis.fabric-testbed.net), for tests.

make_token() issues tokens shaped like real FABRIC tokens (header.claims.signature,
with a "scope" claim), and the app answers /whoami, /people/<uuid> and /projects
with the same response shapes as the real service, so the portal and the node
apps run their real token-checking code against it.

It also stands in for two more things "Sign in with FABRIC" needs:
  - the FABRIC login cookie (set by vouch-proxy in a real deployment): here the
    cookie's value is simply a make_token() token, see login_cookie()
  - the Credential Manager's POST /credmgr/tokens/create, which issues a token
    for one project to whoever the cookie belongs to
"""
import json
import time

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, jsonify, request

AUTHOR_RESEARCH_PROJECT = 'pppppppp-0000-0000-0000-000000000001'
CONSUMER_PROJECT = 'aaaaaaaa-0000-0000-0000-000000000001'
SECOND_SERVICE_PROJECT = 'aaaaaaaa-0000-0000-0000-000000000002'
RESEARCH_PROJECT = 'bbbbbbbb-0000-0000-0000-000000000001'
RETIRED_SERVICE_PROJECT = 'cccccccc-0000-0000-0000-000000000001'

# Only "service" projects give access to services
PROJECTS = {
    AUTHOR_RESEARCH_PROJECT: {"name": "Author Research", "project_type": "research", "active": True},
    CONSUMER_PROJECT: {"name": "Service - Echo", "project_type": "service", "active": True},
    SECOND_SERVICE_PROJECT: {"name": "Service - Second", "project_type": "service", "active": True},
    RESEARCH_PROJECT: {"name": "Some Research", "project_type": "research", "active": True},
    RETIRED_SERVICE_PROJECT: {"name": "Service - Retired", "project_type": "service", "active": False},
}
COOKIE_NAME = 'fabric-service'

USERS = [
    # Owner of a service project: can register services
    {"uuid": "11111111-1111-1111-1111-111111111111", "name": "TestAuthor",
     "email": "author@example.org", "project_ids": [AUTHOR_RESEARCH_PROJECT, CONSUMER_PROJECT],
     "owns": [CONSUMER_PROJECT]},
    # Can use services that allow CONSUMER_PROJECT, cannot register
    {"uuid": "22222222-2222-2222-2222-222222222222", "name": "TestConsumer",
     "email": "consumer@example.org", "project_ids": [CONSUMER_PROJECT]},
    # No projects: can browse, cannot use or register services
    {"uuid": "33333333-3333-3333-3333-333333333333", "name": "TestOutsider",
     "email": "outsider@example.org", "project_ids": []},
    # Only in projects that are not active service projects: cannot use services
    {"uuid": "44444444-4444-4444-4444-444444444444", "name": "TestResearcher",
     "email": "researcher@example.org", "project_ids": [RESEARCH_PROJECT, RETIRED_SERVICE_PROJECT]},
    # Only a member (not an owner) of a service project: cannot register services
    {"uuid": "66666666-6666-6666-6666-666666666666", "name": "TestMemberAuthor",
     "email": "member-author@example.org", "project_ids": [AUTHOR_RESEARCH_PROJECT, CONSUMER_PROJECT]},
    # In two service projects
    {"uuid": "55555555-5555-5555-5555-555555555555", "name": "TestTwoProjects",
     "email": "two@example.org", "project_ids": [SECOND_SERVICE_PROJECT, CONSUMER_PROJECT]},
    # A FABRIC facility operator (a plain FABRIC role): a portal admin
    {"uuid": "77777777-7777-7777-7777-777777777777", "name": "TestOperator",
     "email": "operator@example.org", "project_ids": [], "fabric_roles": ["facility-operators"]},
]

# Every token the stand-in Credential Manager issued: (user uuid, project id, comment)
ISSUED = []

# Tokens are signed as the Credential Manager signs them (RS256), with a key made for
# this run; its public half is served at /credmgr/certs, where node apps fetch it.
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KID = 'test-key'
# As in a real token: the CILogon issuer and the Credential Manager's client there
ISSUER = 'https://cilogon.org'
AUDIENCE = 'cilogon:/client_id/test'


def make_token(user_uuid, scope='service', lifetime=3600, project=None, key=None):
    """A token for the user, for `project`; without one, it lists every project the
    user is in. `key`: sign with another key (a forged token)."""
    user = next((u for u in USERS if u['uuid'] == user_uuid), {})
    projects = [project] if project else user.get('project_ids', [])
    data = {"iss": ISSUER, "aud": AUDIENCE,
            "uuid": user_uuid, "name": user.get('name'), "email": user.get('email'), "scope": scope,
            "exp": int(time.time()) + lifetime,
            "projects": [{"uuid": p, "name": PROJECTS.get(p, {}).get('name'),
                          "project_type": PROJECTS.get(p, {}).get('project_type', 'research')} for p in projects]}
    return jwt.encode(data, key or _KEY, algorithm='RS256', headers={'kid': _KID})


def login_cookie(user_uuid, lifetime=3600):
    """The value of the FABRIC login cookie for this user."""
    return make_token(user_uuid, scope='login', lifetime=lifetime)


def _user_from_token(token):
    try:
        data = jwt.decode(token, _KEY.public_key(), algorithms=['RS256'], audience=AUDIENCE, issuer=ISSUER,
                          options={'require': ['exp']})
    except (jwt.PyJWTError, ValueError, TypeError):
        return None
    return next((u for u in USERS if u['uuid'] == data.get('uuid')), None)


def _cookie_user():
    """Whoever the login cookie belongs to. Like FABRIC's user service and
    Credential Manager, only the cookie itself is read: never pieces of it."""
    value = request.cookies.get(COOKIE_NAME, '')
    return _user_from_token(value) if value else None


def _caller():
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        return _user_from_token(auth[len('Bearer '):].strip())
    return _cookie_user()


app = Flask(__name__)


@app.route('/credmgr/certs')
def certs():
    """The Credential Manager's public keys (JWKS)."""
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key()))
    return jsonify({"keys": [dict(jwk, kid=_KID, use='sig', alg='RS256')]})


@app.route('/whoami')
def whoami():
    user = _caller()
    if not user:
        return jsonify({"errors": [{"message": "Invalid token"}]}), 401
    return jsonify({"results": [{"uuid": user['uuid'], "name": user['name'],
                                 "email": user['email']}]})


@app.route('/people/<uuid>')
def people(uuid):
    user = _caller()
    if not user or user['uuid'] != uuid:
        return jsonify({"errors": [{"message": "Invalid token"}]}), 401
    roles = [{"name": f"{pid}-pm"} for pid in user['project_ids']]
    roles += [{"name": name} for name in user.get('fabric_roles', [])]
    return jsonify({"results": [{"uuid": user['uuid'], "roles": roles}]})


@app.route('/projects')
def projects():
    user = _caller()
    if not user or user['uuid'] != request.args.get('person_uuid'):
        return jsonify({"errors": [{"message": "Invalid token"}]}), 401
    offset = int(request.args.get('offset', 0))
    limit = int(request.args.get('limit', 5))
    # As FABRIC does: each project says what the caller is in it
    mine = [dict(PROJECTS[pid], uuid=pid, memberships={
                "is_creator": False, "is_member": True, "is_token_holder": False,
                "is_owner": pid in user.get('owns', [])})
            for pid in user['project_ids']]
    page = mine[offset:offset + limit]
    return jsonify({"results": page, "size": len(page), "total": len(mine),
                    "offset": offset, "limit": limit})


@app.route('/credmgr/tokens/create', methods=['POST'])
def tokens_create():
    """Like the Credential Manager: login cookie only, one project, scope by project type."""
    user = _cookie_user()
    if not user:
        return jsonify({"errors": [{"message": "Login required"}]}), 401
    project_id = request.args.get('project_id')
    comment = request.args.get('comment', '')
    if not 10 <= len(comment) <= 100:
        return jsonify({"errors": [{"message": "Comment must be between 10 and 100 characters."}]}), 400
    project = PROJECTS.get(project_id)
    if not project or project_id not in user['project_ids'] or not project['active']:
        return jsonify({"errors": [{"message": "User is not a member of Project"}]}), 500
    ISSUED.append((user['uuid'], project_id, comment))
    scope = 'service' if project['project_type'] == 'service' else 'resource'
    lifetime = int(request.args.get('lifetime', 4)) * 3600
    return jsonify({"data": [{"id_token": make_token(user['uuid'], scope=scope, lifetime=lifetime,
                                                     project=project_id)}],
                    "size": 1, "type": "token"})


# ── Stand-in for the FABRIC help desk (Jira Service Management) ──

JIRA_USER, JIRA_TOKEN = 'marketplace-bot', 'jira-test-token'
JIRA_REQUESTS = []                          # every request body it accepted
JIRA_CUSTOMERS = {'author@example.org'}     # who requests may be raised on behalf of


@app.route('/rest/servicedeskapi/request', methods=['POST'])
def servicedesk_request():
    """Like Jira Service Management: basic auth, and raiseOnBehalfOf must be a customer."""
    auth = request.authorization
    if not auth or (auth.username, auth.password) != (JIRA_USER, JIRA_TOKEN):
        return jsonify({"errorMessage": "Unauthorized"}), 401
    body = request.get_json() or {}
    if body.get('raiseOnBehalfOf') and body['raiseOnBehalfOf'] not in JIRA_CUSTOMERS:
        return jsonify({"errorMessage": "The user is not a customer of this service desk"}), 400
    fields = body.get('requestFieldValues') or {}
    if not body.get('serviceDeskId') or not body.get('requestTypeId') or not fields.get('summary'):
        return jsonify({"errorMessage": "Missing fields"}), 400
    JIRA_REQUESTS.append(body)
    return jsonify({"issueKey": f"FSR-{100 + len(JIRA_REQUESTS)}"}), 201
