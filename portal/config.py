import os
import secrets

from dotenv import load_dotenv

_here = os.path.dirname(__file__)
load_dotenv(os.environ.get('PORTAL_ENV_FILE', os.path.join(_here, 'portal.env')))


def _bool(name, default):
    return os.environ.get(name, str(default)).strip().lower() == 'true'


# Generate and persist a secret key so sessions survive restarts
# (in Docker: PORTAL_SECRET_KEY_FILE points into the mounted data folder)
_secret_key_file = os.environ.get('PORTAL_SECRET_KEY_FILE') or os.path.join(_here, '.secret_key')
if os.environ.get('PORTAL_SECRET_KEY'):
    _secret_key = os.environ['PORTAL_SECRET_KEY']
elif os.path.exists(_secret_key_file):
    with open(_secret_key_file) as f:
        _secret_key = f.read().strip()
else:
    _secret_key = secrets.token_hex(32)
    # Readable by the owner only (root, which runs the portal)
    with os.fdopen(os.open(_secret_key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
        f.write(_secret_key)


def _tls_verify(value):
    """'true' -> system CAs, 'false' -> no verification, anything else -> CA file path."""
    v = value.strip()
    if v.lower() == 'true':
        return True
    if v.lower() == 'false':
        return False
    return v


class Config:
    SECRET_KEY = _secret_key
    SQLALCHEMY_DATABASE_URI = os.environ.get('PORTAL_DATABASE_URI', 'sqlite:///portal.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False


    # FABRIC user service: turns a FABRIC token into the user and their projects
    FABRIC_UIS_URL = os.environ.get('FABRIC_UIS_URL', 'https://uis.fabric-testbed.net').rstrip('/')
    # Where the "Sign in with FABRIC" button goes: the start of the automated
    # login (e.g. CILogon). Empty = not set up yet; testers use /token_test.
    LOGIN_URL = os.environ.get('PORTAL_LOGIN_URL', '').strip()

    # "Sign in with FABRIC" (routes/auth.py, /auth/fabric/start): the same login as
    # the Credential Manager. vouch-proxy sends the user to CILogon and sets a
    # cookie; the portal passes that cookie to FABRIC to find out who the user is.
    # The cookie's name, as in vouch's config (vouch.cookie.name)
    VOUCH_COOKIE_NAME = os.environ.get('PORTAL_VOUCH_COOKIE_NAME', 'fabric-service').strip()
    # Where the browser goes to log in / out: vouch-proxy behind this portal's Nginx
    VOUCH_LOGIN_URL = os.environ.get('PORTAL_VOUCH_LOGIN_URL', '/vouch/login').strip()
    VOUCH_LOGOUT_URL = os.environ.get('PORTAL_VOUCH_LOGOUT_URL', '/vouch/logout').strip()

    # The FABRIC portal, where users ask to join a project (<url>/projects/<uuid>)
    FABRIC_PORTAL_URL = os.environ.get('FABRIC_PORTAL_URL', 'https://portal.fabric-testbed.net').rstrip('/')
    # Each service project has one service (on by default). Services that already
    # shared a project keep it; only new registrations and project changes are checked.
    ONE_SERVICE_PER_PROJECT = os.environ.get('PORTAL_ONE_SERVICE_PER_PROJECT', 'true').strip().lower() not in ('0', 'false', 'no')

    # Asking for a new service project: help desk request type 135 on help portal 2.
    # The requester copies their FABRIC UUID into its Project Lead UUID question.
    SERVICE_PROJECT_REQUEST_URL = os.environ.get(
        'PORTAL_SERVICE_PROJECT_REQUEST_URL',
        'https://fabric-testbed.atlassian.net/servicedesk/customer/portal/2/group/52/create/135').strip()
    # The security review of a new service or of a change to one: request type 134.
    WEB_SERVICE_REVIEW_URL = os.environ.get(
        'PORTAL_WEB_SERVICE_REVIEW_URL',
        'https://fabric-testbed.atlassian.net/servicedesk/customer/portal/2/group/52/create/134').strip()
    # The form's request-type fields that the review link fills with the service
    # project's UUID and name (?customfield_10058=<uuid>&customfield_10059=<name>).
    # The customer portal fills only request-type fields from a link, and only by
    # field ID. Empty = leave that field for the owner to fill in.
    JIRA_PROJECT_UUID_FIELD = os.environ.get('PORTAL_JIRA_PROJECT_UUID_FIELD', 'customfield_10058').strip()
    JIRA_PROJECT_NAME_FIELD = os.environ.get('PORTAL_JIRA_PROJECT_NAME_FIELD', 'customfield_10059').strip()
    # Filing that review automatically (jira_client.py): a help desk account and API
    # token, the service desk and the request type of the security review form
    # (".../portal/2/group/52/create/134" = service desk 2, request type 134).
    # Without a user and token the owner files it and enters the ticket number.
    JIRA_URL = os.environ.get('PORTAL_JIRA_URL', 'https://fabric-testbed.atlassian.net').strip().rstrip('/')
    JIRA_USER = os.environ.get('PORTAL_JIRA_USER', '').strip()
    JIRA_API_TOKEN = os.environ.get('PORTAL_JIRA_API_TOKEN', '').strip()
    JIRA_SERVICE_DESK_ID = os.environ.get('PORTAL_JIRA_SERVICE_DESK_ID', '2').strip()
    JIRA_REVIEW_REQUEST_TYPE_ID = os.environ.get('PORTAL_JIRA_REVIEW_REQUEST_TYPE_ID', '134').strip()
    # Where admins open a review ticket: <url><ticket>. Empty = the ticket is shown without a link.
    JIRA_TICKET_URL = os.environ.get(
        'PORTAL_JIRA_TICKET_URL', 'https://fabric-testbed.atlassian.net/browse/').strip()
    # Where users can ask a service's owners about access: shown next to
    # "Request to join" on a service they cannot use. Empty = no such button.
    ACCESS_HELP_URL = os.environ.get('PORTAL_ACCESS_HELP_URL', 'https://learn.fabric-testbed.net/forums/forum/fabric-general-questions-and-discussion/').strip()

    # FABRIC Credential Manager: issues the service token passed to a service's
    # nodes, one per service project, for users who signed in with FABRIC.
    CREDMGR_URL = os.environ.get('FABRIC_CREDMGR_URL', 'https://cm.fabric-testbed.net').rstrip('/')
    SERVICE_TOKEN_HOURS = int(os.environ.get('PORTAL_SERVICE_TOKEN_HOURS', '4'))
    # How old the user's project memberships (read from FABRIC at login) may be when
    # they call a service; older ones are read again, so someone removed from a
    # service project loses access within this time. 0 = read them on every call.
    MEMBERSHIP_REFRESH_SECONDS = int(os.environ.get('PORTAL_MEMBERSHIP_REFRESH_SECONDS', '300'))
    # Only projects of this type give access to services (their tokens have scope "service")
    SERVICE_PROJECT_TYPE = os.environ.get('PORTAL_SERVICE_PROJECT_TYPE', 'service').strip()
    # FABRIC roles whose holders are portal admins, separated by commas (checked at every
    # login; losing the role takes admin away again). '' = only admins made in the portal.
    ADMIN_FABRIC_ROLES = {r.strip() for r in
                          os.environ.get('PORTAL_ADMIN_FABRIC_ROLES', 'facility-operators').split(',')
                          if r.strip()}

    # Only FABRIC tokens with this "scope" claim are accepted ('' = any).
    # 'service' tokens can only identify the user; 'resource' tokens can create slices.
    REQUIRED_TOKEN_SCOPE = os.environ.get('PORTAL_REQUIRED_TOKEN_SCOPE', 'service').strip()

    # Service nodes must live inside one of these networks, separated by commas:
    # FABnetv6 and FABNetv4. Keep it the same as the gateway's GATEWAY_ALLOWED_TARGETS.
    SERVICE_NODE_NETWORK = os.environ.get('PORTAL_SERVICE_NODE_NETWORK', '2602:fcfb::/40,10.128.0.0/10')

    # Public services without a web interface of their own: the portal calls them
    # directly, over HTTPS, and only at public addresses. Allowing private ones (and
    # plain http) is for development and tests only.
    PUBLIC_SERVICE_ALLOW_PRIVATE = _bool('PORTAL_PUBLIC_SERVICE_ALLOW_PRIVATE', False)
    PUBLIC_SERVICE_TLS_VERIFY = _tls_verify(os.environ.get('PORTAL_PUBLIC_SERVICE_TLS_VERIFY', 'true'))

    # The gateway that relays widget calls onto FABnetv6
    GATEWAY_URL = os.environ.get('GATEWAY_URL', '').rstrip('/')
    GATEWAY_SHARED_SECRET = os.environ.get('GATEWAY_SHARED_SECRET', '')
    GATEWAY_TLS_VERIFY = _tls_verify(os.environ.get('GATEWAY_TLS_VERIFY', 'true'))
    GATEWAY_TIMEOUT = float(os.environ.get('GATEWAY_TIMEOUT', '15'))

    # How often to check that each service's app is running (GET /health on its
    # nodes, through the gateway). 0 = no background check.
    HEALTH_CHECK_SECONDS = int(os.environ.get('PORTAL_HEALTH_CHECK_SECONDS', '60'))

    BEHIND_PROXY = _bool('PORTAL_BEHIND_PROXY', True)
    SESSION_COOKIE_SECURE = _bool('PORTAL_SECURE_COOKIES', True)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    PERMANENT_SESSION_LIFETIME = 14400  # 4 hours in seconds
