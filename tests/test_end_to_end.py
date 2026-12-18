"""
End-to-end test of the unified service-registration architecture on one machine:

    portal (in-process)  ->  gateway (subprocess, 127.0.0.1)
                         ->  FABnet service app (subprocess, [::1])
    portal (in-process)  ->  public API app (subprocess, 127.0.0.1)

Users log in with tokens from a stand-in for FABRIC's user service
(fabric_uis_standin.py), which the portal and the node apps check tokens against.

Covers services on FABnet and at public addresses, with or without their own
web interface. Every registration starts pending a security review; an admin
approves the exact location payload before the service is listed or callable.

Run from the repo root:  python -m pytest tests -v
"""
import contextlib
import json
import re
import os
import socket
import subprocess
import sys
import time

import pytest
import requests

import fabric_uis_standin
from fabric_uis_standin import make_token

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORTAL_DIR = os.path.join(ROOT, 'portal')
sys.path.insert(0, PORTAL_DIR)
SECRET = 'test-shared-secret'
from fabric_uis_standin import AUTHOR_RESEARCH_PROJECT, CONSUMER_PROJECT  # noqa: E402


def _free_port(family=socket.AF_INET, host='127.0.0.1'):
    with socket.socket(family) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def _wait_for(url, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            requests.get(url, timeout=1)
            return
        except requests.ConnectionError:
            time.sleep(0.1)
    raise RuntimeError(f'{url} did not start')


def _start_gateway(port, allowed_sources):
    env = dict(os.environ,
               GATEWAY_ENV_FILE='/nonexistent',
               GATEWAY_SHARED_SECRET=SECRET,
               GATEWAY_ALLOWED_SOURCES=allowed_sources,
               GATEWAY_ALLOWED_TARGETS='::1/128',
               GATEWAY_BEHIND_PROXY='false')
    proc = subprocess.Popen(
        [sys.executable, '-m', 'flask', '--app', 'gateway', 'run', '--port', str(port)],
        cwd=os.path.join(ROOT, 'gateway'), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _wait_for(f'http://127.0.0.1:{port}/health')
    return proc


@pytest.fixture(scope='session')
def node():
    yield {'port': _free_port(socket.AF_INET6, '::1')}


@pytest.fixture(scope='session')
def gateway():
    port = _free_port()
    proc = _start_gateway(port, '127.0.0.1/32')
    yield f'http://127.0.0.1:{port}'
    proc.terminate()


@pytest.fixture(scope='session')
def fabric_uis():
    """Serve the stand-in FABRIC user service over HTTP (portal and node apps use it)."""
    import threading
    from werkzeug.serving import make_server
    port = _free_port()
    server = make_server('127.0.0.1', port, fabric_uis_standin.app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{port}'
    server.shutdown()


@pytest.fixture(scope='session')
def portal(gateway, fabric_uis, tmp_path_factory):
    tmp = tmp_path_factory.mktemp('portal')
    os.environ.update(
        PORTAL_ENV_FILE='/nonexistent',
        PORTAL_SECRET_KEY='test-secret-key',
        PORTAL_DATABASE_URI=f'sqlite:///{tmp}/portal.db',
        FABRIC_UIS_URL=fabric_uis,
        FABRIC_CREDMGR_URL=fabric_uis,  # the stand-in also plays the Credential Manager
        PORTAL_SERVICE_NODE_NETWORK='::1/128',
        # The default: many services under the one test project. The optional
        # one-service rule has its own tests (test_one_service_per_project*)
        GATEWAY_URL=gateway,
        GATEWAY_SHARED_SECRET=SECRET,
        GATEWAY_TLS_VERIFY='false',
        PORTAL_BEHIND_PROXY='false',
        PORTAL_SECURE_COOKIES='false',
        PORTAL_HEALTH_CHECK_SECONDS='0',
    )
    from app import app
    app.config['WTF_CSRF_ENABLED'] = False
    return app


USER_IDS = {u['name']: u['uuid'] for u in fabric_uis_standin.USERS}


def login(client, user_name, project=CONSUMER_PROJECT):
    """Log in by pasting a FABRIC service token (made for `project`); return the landing path."""
    client.post('/auth/logout')
    resp = client.post('/auth/login', json={'id_token': make_token(USER_IDS[user_name], project=project)})
    assert resp.status_code == 200, resp.json
    return resp.json['next']


@pytest.fixture(scope='session')
def service(portal, node):
    """The author registers a service; then the echo node is started."""
    client = portal.test_client()
    assert login(client, 'TestAuthor') == '/available_services'
    resp = client.post('/api/register_service', json={
        'service_name': 'echo-svc',
        'description': 'test',
        'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n1', 'ipv6': '::1', 'port': node['port']}],
        'widgets': [
            {'id': 'w1', 'type': 'form', 'label': 'Echo GET', 'endpoint': '/api/echo',
             'method': 'GET', 'input_fields': [{'name': 'host', 'label': 'Host'}]},
            {'id': 'w2', 'type': 'form', 'label': 'Echo POST', 'endpoint': '/api/echo',
             'method': 'POST', 'input_fields': [{'name': 'title', 'label': 'Title'}]},
        ],
    })
    assert resp.status_code == 201, resp.json
    approve(portal, 'echo-svc')

    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, 'tests', 'fake_service_node.py'), str(node['port'])],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _wait_for(f'http://[::1]:{node["port"]}/api/echo')
    yield
    proc.terminate()


# ── Login and permissions ──

def test_author_lands_on_register(portal):
    assert login(portal.test_client(), 'TestAuthor') == '/available_services'


def test_consumer_cannot_register(portal):
    client = portal.test_client()
    assert login(client, 'TestConsumer') == '/available_services'
    assert client.get('/register_service').status_code == 403
    assert client.post('/api/register_service', json={}).status_code == 403


# ── Registration validation ──

@pytest.mark.parametrize('node_ip,endpoint,expected_error', [
    ('2001:db8::1', '/api/x', 'inside'),
    ('::1', '@evil.example/x', 'Invalid endpoint'),
    ('::1', '/api/../admin', 'Invalid endpoint'),
    ('::1', '/', 'Invalid endpoint'),
    ('::1', '//evil/x', 'Invalid endpoint'),
    ('::1', 'api/no-slash', 'Invalid endpoint'),
    ('::1', '/health', 'health check'),
])
def test_registration_validation(portal, node_ip, endpoint, expected_error):
    client = portal.test_client()
    login(client, 'TestAuthor')
    resp = client.post('/api/register_service', json={
        'service_name': 'bad-svc', 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': node_ip, 'port': 8080}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x',
                     'endpoint': endpoint, 'method': 'GET'}],
    })
    assert resp.status_code == 400 and expected_error in resp.json['error']


# ── Full path: portal -> gateway -> node ──

def test_consumer_get_through_gateway(portal, service):
    client = portal.test_client()
    login(client, 'TestConsumer')
    page = client.get('/available_services/echo-svc')
    assert b'Echo GET' in page.data  # auto-granted, widgets visible

    resp = client.get('/available_services/echo-svc/proxy/w1?host=example.org')
    assert resp.status_code == 200, resp.data
    data = resp.json
    assert data['method'] == 'GET'
    assert data['args'] == {'host': 'example.org'}
    assert data['user_name'] == 'TestConsumer'
    assert data['user_uuid'] == '22222222-2222-2222-2222-222222222222'
    assert data['cookie'] is None          # browser cookies never reach the node
    assert data['gateway_secret'] is None  # gateway secret never reaches the node
    assert data['authorization'].startswith('Bearer ')  # the user's FABRIC token
    assert data['api_key'] is None


def test_consumer_post_through_gateway(portal, service):
    client = portal.test_client()
    login(client, 'TestConsumer')
    client.get('/available_services/echo-svc')
    resp = client.post('/available_services/echo-svc/proxy/w2', json={'title': 'hi'})
    assert resp.status_code == 200, resp.data
    assert resp.json['method'] == 'POST' and resp.json['json'] == {'title': 'hi'}


def test_usage_is_logged(portal, service):
    from models import UsageLog
    with portal.app_context():
        assert UsageLog.query.filter_by(consumer_name='TestConsumer').count() >= 1


def test_outsider_denied(portal, service):
    client = portal.test_client()
    login(client, 'TestOutsider')
    page = client.get('/available_services/echo-svc')
    assert b'not a\n            member' in page.data or b'not a member' in page.data
    assert client.get('/available_services/echo-svc/proxy/w1').status_code == 401


def test_check_gateway_cli(portal):
    result = portal.test_cli_runner().invoke(args=['check-gateway'])
    assert 'OK' in result.output, result.output


# ── Gateway guards (called directly, as an attacker would) ──

def test_gateway_passes_on_only_json(gateway, node, service):
    headers = {'X-Gateway-Secret': SECRET, 'X-Target-Host': '::1', 'X-Target-Port': str(node['port'])}
    ok = requests.get(f'{gateway}/relay/api/echo', headers=headers)
    assert ok.status_code == 200 and ok.headers['Content-Type'] == 'application/json'
    assert ok.headers['X-Content-Type-Options'] == 'nosniff' and ok.json()['method'] == 'GET'
    # A node that answers with HTML gets an error, never its HTML
    html = requests.get(f'{gateway}/relay/api/html', headers=headers)
    assert html.status_code == 502 and b'<script>' not in html.content
    assert html.json() == {'error': 'Gateway: service node did not return JSON'}


def _start_gateway_gunicorn(port, extra_args):
    env = dict(os.environ, GATEWAY_ENV_FILE='/nonexistent', GATEWAY_SHARED_SECRET=SECRET,
               GATEWAY_ALLOWED_SOURCES='127.0.0.1/32', GATEWAY_ALLOWED_TARGETS='::1/128',
               GATEWAY_BEHIND_PROXY='false')
    proc = subprocess.Popen(
        [sys.executable, '-m', 'gunicorn', '-w', '1', '-b', f'127.0.0.1:{port}', *extra_args, 'gateway:app'],
        cwd=os.path.join(ROOT, 'gateway'), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _wait_for(f'http://127.0.0.1:{port}/health')
    return proc


def test_gateway_accepts_long_fabric_tokens(node, service):
    """Real FABRIC tokens can be over 8 KB; the gateway runs Gunicorn with the
    options from deploy.sh, which must let such an Authorization header through."""
    pytest.importorskip('gunicorn')
    import re
    import shlex
    deploy = open(os.path.join(ROOT, 'gateway', 'deploy.sh')).read()
    args = shlex.split(re.search(r'ExecStart=\S*gunicorn (.*) gateway:app', deploy).group(1))
    args = [a for i, a in enumerate(args)  # keep everything but workers and bind address
            if a not in ('-w', '-b') and (i == 0 or args[i - 1] not in ('-w', '-b'))]
    long_token = 'x' * 9000
    headers = {'X-Gateway-Secret': SECRET, 'X-Target-Host': '::1', 'X-Target-Port': str(node['port']),
               'Authorization': f'Bearer {long_token}'}
    # deploy.sh options vs Gunicorn's defaults (400 or 431 "header too large", by version)
    for extra, expected in ((args, {200}), ([], {400, 431})):
        port = _free_port()
        proc = _start_gateway_gunicorn(port, extra)
        try:
            resp = requests.get(f'http://127.0.0.1:{port}/relay/api/echo', headers=headers)
            assert resp.status_code in expected, (extra, resp.status_code)
            if expected == {200}:
                assert resp.json()['authorization'] == f'Bearer {long_token}'
        finally:
            proc.terminate()


def test_gateway_nginx_allows_long_headers():
    conf = open(os.path.join(ROOT, 'gateway', 'nginx', 'gateway.conf')).read()
    assert 'large_client_header_buffers 4 32k;' in conf


def test_gateway_rejects_wrong_secret(gateway, node):
    resp = requests.get(f'{gateway}/relay/api/echo', headers={
        'X-Gateway-Secret': 'wrong', 'X-Target-Host': '::1',
        'X-Target-Port': str(node['port'])})
    assert resp.status_code == 403


def test_gateway_rejects_target_outside_allowed_network(gateway):
    resp = requests.get(f'{gateway}/relay/api/echo', headers={
        'X-Gateway-Secret': SECRET, 'X-Target-Host': '127.0.0.1', 'X-Target-Port': '22'})
    assert resp.status_code == 403
    assert 'target address not allowed' in resp.json()['error']


def test_gateway_rejects_unlisted_source_ip():
    port = _free_port()
    proc = _start_gateway(port, '10.0.0.0/8')  # portal IP is not 127.0.0.1 here
    try:
        resp = requests.get(f'http://127.0.0.1:{port}/health',
                            headers={'X-Gateway-Secret': SECRET})
        assert resp.status_code == 403 and 'caller IP' in resp.json()['error']
    finally:
        proc.terminate()


def test_gateway_down_gives_502(portal, service):
    client = portal.test_client()
    login(client, 'TestConsumer')
    client.get('/available_services/echo-svc')
    original = portal.config['GATEWAY_URL']
    portal.config['GATEWAY_URL'] = f'http://127.0.0.1:{_free_port()}'
    try:
        resp = client.get('/available_services/echo-svc/proxy/w1')
        assert resp.status_code == 502
    finally:
        portal.config['GATEWAY_URL'] = original



# ── Active / Inactive: is the service's app answering GET /health? ──

ACTIVE = b'badge bg-success fs-6'
INACTIVE = b'badge bg-secondary fs-6'


def test_running_service_is_active(portal, service):
    import health
    health.forget()
    page = portal.test_client().get('/available_services/echo-svc').data
    assert ACTIVE in page and INACTIVE not in page
    assert b'>Active</span>' in portal.test_client().get('/available_services').data


def test_service_is_inactive_until_its_app_runs(portal, fabric_uis):
    import health
    name, port = 'not-running-yet', _free_port(socket.AF_INET6, '::1')
    _register(portal, name, 'GET', port)
    health.forget()
    page = portal.test_client().get(f'/available_services/{name}').data
    assert INACTIVE in page and b'not running right now' in page

    proc = _start_node_app(EXAMPLE_APP, port, FABRIC_UIS_URL=fabric_uis)
    try:
        # Before the next check the old result stays; the next check sees it running
        assert INACTIVE in portal.test_client().get(f'/available_services/{name}').data
        health.check_all(portal)
        assert ACTIVE in portal.test_client().get(f'/available_services/{name}').data
    finally:
        proc.terminate()
        proc.wait()
    health.check_all(portal)
    assert INACTIVE in portal.test_client().get(f'/available_services/{name}').data


def test_gateway_down_means_inactive(portal, service):
    import health
    health.forget()
    original = portal.config['GATEWAY_URL']
    portal.config['GATEWAY_URL'] = f'http://127.0.0.1:{_free_port()}'
    try:
        assert INACTIVE in portal.test_client().get('/available_services/echo-svc').data
    finally:
        portal.config['GATEWAY_URL'] = original
        health.forget()


def test_website_links_have_no_status(portal):
    add_web_service(portal, 'link-no-status', 'https://example.org')
    page = portal.test_client().get('/available_services/link-no-status')
    assert page.status_code == 200
    assert ACTIVE not in page.data and INACTIVE not in page.data


def test_background_check_runs_every_interval(portal, service):
    """With PORTAL_HEALTH_CHECK_SECONDS set, a background thread refreshes the results."""
    import health
    health.forget()
    portal.config['HEALTH_CHECK_SECONDS'] = 1
    try:
        health.start(portal)
        deadline = time.time() + 10
        while time.time() < deadline and ('::1', int(service_port(portal))) not in health._results:
            time.sleep(0.2)
        assert health._results.get(('::1', int(service_port(portal)))) is True
    finally:
        health.stop()
        portal.config['HEALTH_CHECK_SECONDS'] = 0
        time.sleep(1.5)  # let the last round finish
        health.forget()


def service_port(portal):
    from models import Service
    with portal.app_context():
        return Service.query.filter_by(name='echo-svc').first().node_port


# ── The example app and the generated app work behind the gateway ──

EXAMPLE_APP = os.path.join(ROOT, 'service_node', 'example_app.py')


def _start_node_app(script, port, log_file=None, **extra_env):
    out = open(log_file, 'w') if log_file else subprocess.DEVNULL
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        env=dict(os.environ, SERVICE_PORT=str(port), **extra_env),
        stdout=out, stderr=out)
    _wait_for(f'http://[::1]:{port}/health')
    return proc


def _register(portal, name, method, port, endpoint='/api/service_config'):
    """Register a one-widget service as the author. Returns the generated app."""
    client = portal.test_client()
    login(client, 'TestAuthor')
    resp = client.post('/api/register_service', json={
        'service_name': name, 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n1', 'ipv6': '::1', 'port': port}],
        'widgets': [{'id': 'w1', 'type': 'form', 'label': 'Config',
                     'endpoint': endpoint, 'method': method,
                     'input_fields': [{'name': 'target', 'label': 'Target'}]}],
    })
    assert resp.status_code == 201, resp.json
    approve(portal, name)
    return resp.json['flask_template']


def _call_as_consumer(portal, name, method):
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    consumer.get(f'/available_services/{name}')
    url = f'/available_services/{name}/proxy/w1'
    if method == 'GET':
        return consumer.get(url + '?target=n2')
    return consumer.post(url, json={'target': 'n2'})


# ── The node checks the user's FABRIC token itself ──


CONSUMER = '22222222-2222-2222-2222-222222222222'
OUTSIDER = '33333333-3333-3333-3333-333333333333'


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_token_example_behind_gateway(portal, fabric_uis, method):
    name, port = f'token-example-{method.lower()}', _free_port(socket.AF_INET6, '::1')
    _register(portal, name, method, port)
    proc = _start_node_app(EXAMPLE_APP, port,
                           FABRIC_UIS_URL=fabric_uis, ALLOWED_PROJECTS=CONSUMER_PROJECT)
    try:
        resp = _call_as_consumer(portal, name, method)
        assert resp.status_code == 200, resp.data
        assert resp.json['inputs'] == {'target': 'n2'}
        assert resp.json['caller']['name'] == 'TestConsumer'  # verified via the token, not headers
    finally:
        proc.terminate()


def test_token_direct_calls_from_a_vm(portal, fabric_uis):
    """Nodes can be called without the portal, using the user's own token."""
    port = _free_port(socket.AF_INET6, '::1')
    proc = _start_node_app(EXAMPLE_APP, port,
                           FABRIC_UIS_URL=fabric_uis, ALLOWED_PROJECTS=CONSUMER_PROJECT)
    url = f'http://[::1]:{port}/api/service_config?target=x'
    try:
        assert requests.get(url).status_code == 401
        assert requests.get(url, headers={'Authorization': 'Bearer forged'}).status_code == 401
        consumer = requests.get(url, headers={'Authorization': f'Bearer {make_token(CONSUMER)}'})
        assert consumer.status_code == 200 and consumer.json()['caller']['name'] == 'TestConsumer'
        outsider = requests.get(url, headers={'Authorization': f'Bearer {make_token(OUTSIDER)}'})
        assert outsider.status_code == 403  # valid token, but not in an allowed project
        resource = requests.get(url, headers={
            'Authorization': f'Bearer {make_token(CONSUMER, scope="resource")}'})
        assert resource.status_code == 401  # only service tokens are accepted
        assert 'service token' in resource.json()['error']

        # The node checks the token itself, with the Credential Manager's public keys:
        def call(token):
            return requests.get(url, headers={'Authorization': f'Bearer {token}'})
        from cryptography.hazmat.primitives.asymmetric import rsa
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        assert call(make_token(CONSUMER, key=other_key)).status_code == 401   # signed by someone else
        assert call(make_token(CONSUMER, lifetime=-60)).status_code == 401    # expired
        good = make_token(CONSUMER, project=CONSUMER_PROJECT)
        assert call(good).status_code == 200
        header, claims, signature = good.split('.')
        other = make_token(AUTHOR, project=CONSUMER_PROJECT).split('.')[1]
        assert call(f'{header}.{other}.{signature}').status_code == 401       # claims changed after signing
        import jwt as pyjwt
        unsigned = pyjwt.encode(pyjwt.decode(good, options={'verify_signature': False}), None, algorithm='none')
        assert call(unsigned).status_code == 401                              # not signed at all
        # A token for another project, or for a project that is not a service project
        assert call(make_token(TWO_PROJECTS, project=fabric_uis_standin.SECOND_SERVICE_PROJECT)).status_code == 403
    finally:
        proc.terminate()


def test_node_refuses_a_token_of_a_project_that_is_not_a_service_project(fabric_uis):
    """Service tokens are issued for service projects: a token that names the allowed
    project as another type of project is refused."""
    port = _free_port(socket.AF_INET6, '::1')
    proc = _start_node_app(EXAMPLE_APP, port, ALLOWED_PROJECTS=fabric_uis_standin.RESEARCH_PROJECT)
    url = f'http://[::1]:{port}/api/service_config'
    try:
        token = make_token(RESEARCHER, project=fabric_uis_standin.RESEARCH_PROJECT)
        resp = requests.get(url, headers={'Authorization': f'Bearer {token}'})
        assert resp.status_code == 403, resp.text
    finally:
        proc.terminate()


def test_node_says_so_when_it_cannot_reach_the_credential_manager(fabric_uis):
    """Without the Credential Manager's keys no token can be checked: the node answers
    503, not "invalid token"."""
    port = _free_port(socket.AF_INET6, '::1')
    proc = _start_node_app(EXAMPLE_APP, port, ALLOWED_PROJECTS=CONSUMER_PROJECT,
                           FABRIC_CREDMGR_URL='http://127.0.0.1:9')
    try:
        resp = requests.get(f'http://[::1]:{port}/api/service_config',
                            headers={'Authorization': f'Bearer {make_token(CONSUMER)}'})
        assert resp.status_code == 503 and 'Cannot reach FABRIC' in resp.json()['error']
        assert requests.get(f'http://[::1]:{port}/health').status_code == 200
    finally:
        proc.terminate()


@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_token_generated_template_behind_gateway(portal, fabric_uis, tmp_path, method):
    name, port = f'token-generated-{method.lower()}', _free_port(socket.AF_INET6, '::1')
    template = _register(portal, name, method, port)
    assert CONSUMER_PROJECT in template  # allowed projects are baked in
    script = tmp_path / 'app.py'
    script.write_text(template)
    log_file = tmp_path / 'app.log'
    proc = _start_node_app(script, port, log_file=log_file, FABRIC_UIS_URL=fabric_uis)
    try:
        resp = _call_as_consumer(portal, name, method)
        assert resp.status_code == 200, resp.data
        assert resp.json['caller']['name'] == 'TestConsumer'
        direct = requests.request(method, f'http://[::1]:{port}/api/service_config', json={})
        assert direct.status_code == 401
        # /health answers without a token
        assert requests.get(f'http://[::1]:{port}/health').json() == {'status': 'ok'}
    finally:
        proc.terminate()
        proc.wait()
    # The app printed who made the request
    assert '/api/service_config requested by TestConsumer' in log_file.read_text()


def test_generated_template_marks_optional_and_fill_in_parts(portal):
    template = _register(portal, 'template-parts', 'GET', 8080)
    for text in ('2. Health check (GET /health)', '3. FABRIC token check', 'OPTIONAL',
                 'CHECK_FABRIC_TOKEN = True', '>>> FILL IN', 'target = request.args.get("target")',
                 'user = caller()', 'user["uuid"] as the key'):
        assert text in template, text


def test_token_check_can_be_turned_off(portal, fabric_uis, tmp_path):
    """With CHECK_FABRIC_TOKEN = False the app trusts the portal's identity headers."""
    name, port = 'token-off', _free_port(socket.AF_INET6, '::1')
    template = _register(portal, name, 'GET', port)
    script = tmp_path / 'app.py'
    script.write_text(template.replace('CHECK_FABRIC_TOKEN = True', 'CHECK_FABRIC_TOKEN = False'))
    proc = _start_node_app(script, port, FABRIC_UIS_URL=fabric_uis)
    try:
        resp = _call_as_consumer(portal, name, 'GET')
        assert resp.status_code == 200, resp.data
        assert resp.json['caller'] == {'uuid': CONSUMER, 'name': 'TestConsumer', 'verified': False}
        # Anyone on FABnetv6 can now call it directly
        assert requests.get(f'http://[::1]:{port}/api/service_config').status_code == 200
    finally:
        proc.terminate()


def test_whoami_shows_whether_the_token_arrived(fabric_uis):
    port = _free_port(socket.AF_INET6, '::1')
    proc = _start_node_app(EXAMPLE_APP, port, FABRIC_UIS_URL=fabric_uis, ALLOWED_PROJECTS=CONSUMER_PROJECT)
    url = f'http://[::1]:{port}/whoami'
    try:
        none = requests.get(url).json()
        assert none['token_received'] is False and none['user'] is None
        good = requests.get(url, headers={'Authorization': f'Bearer {make_token(CONSUMER)}'}).json()
        assert good['token_received'] and good['token_valid'] and good['in_allowed_project']
        assert good['token_scope'] == 'service' and good['user']['name'] == 'TestConsumer'
        outsider = requests.get(url, headers={'Authorization': f'Bearer {make_token(OUTSIDER)}'}).json()
        assert outsider['token_valid'] and not outsider['in_allowed_project']
        resource = requests.get(url, headers={
            'Authorization': f'Bearer {make_token(CONSUMER, scope="resource")}'}).json()
        assert resource['token_scope'] == 'resource'
        assert make_token(CONSUMER) not in requests.get(
            url, headers={'Authorization': f'Bearer {make_token(CONSUMER)}'}).text  # never echoed
    finally:
        proc.terminate()


def test_whoami_widget_through_the_portal(portal, fabric_uis):
    """A widget with endpoint /whoami on the example app shows that the portal passed the user's token."""
    name, port = 'whoami-test', _free_port(socket.AF_INET6, '::1')
    _register(portal, name, 'GET', port, endpoint='/whoami')
    proc = _start_node_app(EXAMPLE_APP, port, FABRIC_UIS_URL=fabric_uis, ALLOWED_PROJECTS=CONSUMER_PROJECT)
    try:
        resp = _call_as_consumer(portal, name, 'GET')
        assert resp.status_code == 200, resp.data
        assert resp.json['token_received'] and resp.json['token_valid'] and resp.json['in_allowed_project']
        assert resp.json['user']['name'] == 'TestConsumer'
        assert resp.json['portal_headers']['name'] == 'TestConsumer'
    finally:
        proc.terminate()
        proc.wait()


def test_example_app_logs_calls_with_the_caller(portal, fabric_uis, tmp_path):
    name, port = 'logged-calls', _free_port(socket.AF_INET6, '::1')
    _register(portal, name, 'GET', port)
    log_file = tmp_path / 'app.log'
    proc = _start_node_app(EXAMPLE_APP, port, log_file=log_file,
                           FABRIC_UIS_URL=fabric_uis, ALLOWED_PROJECTS=CONSUMER_PROJECT)
    try:
        resp = _call_as_consumer(portal, name, 'GET')
        assert resp.status_code == 200 and resp.json['requested_by'] == 'TestConsumer'
    finally:
        proc.terminate()
        proc.wait()
    log = log_file.read_text()
    assert '/api/service_config requested by TestConsumer' in log and 'verified=True' in log


def test_example_app_health_and_token_off(fabric_uis):
    port = _free_port(socket.AF_INET6, '::1')
    proc = _start_node_app(EXAMPLE_APP, port, FABRIC_UIS_URL=fabric_uis, CHECK_FABRIC_TOKEN='false')
    try:
        assert requests.get(f'http://[::1]:{port}/health').json() == {'status': 'ok'}
        resp = requests.get(f'http://[::1]:{port}/api/service_config?target=x')
        assert resp.status_code == 200 and resp.json()['caller']['verified'] is False
    finally:
        proc.terminate()


# ── Security review and public web interfaces ──

@contextlib.contextmanager
def as_admin(portal, client, user_name):
    """Log in as user_name with the admin role; the role is reset afterwards."""
    from models import User, db
    login(client, user_name)  # creates the user row on first login
    with portal.app_context():
        User.query.filter_by(fabric_uuid=USER_IDS[user_name]).first().role = 'admin'
        db.session.commit()
    login(client, user_name)
    try:
        yield client
    finally:
        with portal.app_context():
            User.query.filter_by(fabric_uuid=USER_IDS[user_name]).first().role = 'user'
            db.session.commit()


def _review_payload(portal, name, decision='approve'):
    """The exact location payload an admin was shown for an optimistic review."""
    from models import Service
    with portal.app_context():
        service = Service.query.filter_by(name=name).one()
        return {'decision': decision, 'hosting': service.hosting, 'auth_mode': service.auth_mode,
                'link_url': service.link_url or '', 'nodes_json': service.nodes_json or '',
                'canvas_json': service.canvas_json or '[]',
                'review_ticket': service.review_ticket or ''}


def _saved_widgets(portal, name):
    from models import Service
    with portal.app_context():
        return json.loads(Service.query.filter_by(name=name).one().canvas_json)


def approve_as(portal, admin_client, name):
    resp = admin_client.post(f'/admin/services/{name}/review',
                             json=_review_payload(portal, name))
    assert resp.status_code == 200, resp.json
    return resp


def approve(portal, name):
    """Approve a pending service through the real admin review endpoint."""
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        approve_as(portal, admin, name)


def add_web_service(portal, name, url, owner='TestAuthor', project=CONSUMER_PROJECT, **details):
    """Register and approve a public service with its own web interface."""
    owner_client = portal.test_client()
    login(owner_client, owner)
    body = {'service_name': name, 'title': details.pop('title', name),
            'description': details.pop('description', ''),
            'details': details.pop('details', ''), 'hosting': 'public',
            'web_interface': True, 'link_url': url, 'access_project_ids': [project]}
    body.update(details)
    resp = owner_client.post('/api/register_service', json=body)
    assert resp.status_code == 201, resp.json
    approve(portal, name)
    return owner_client


def _legacy_web_request(portal, name, owner='TestAuthor', project=CONSUMER_PROJECT):
    """Create a pre-unification requested row for the two retained legacy routes."""
    from models import Service, User, db
    client = portal.test_client()
    login(client, owner)
    with portal.app_context():
        user = User.query.filter_by(fabric_uuid=USER_IDS[owner]).one()
        db.session.add(Service(name=name, owner_id=user.id, hosting='public', auth_mode='link',
                               status='requested', access_project_id=project,
                               access_project_ids_json=json.dumps([project]), canvas_json='[]'))
        db.session.commit()
    return client


def test_public_web_interface_is_registered_pending_then_approved(portal, service):
    from html import escape
    from urllib.parse import parse_qs, urlparse
    from models import Service
    owner = portal.test_client()
    login(owner, 'TestAuthor')

    page = owner.get('/register_service').get_data(as_text=True)
    assert '3. Where does it run?' in page and 'name="hosting"' in page
    assert 'name="fabric-auth"' in page and 'name="web-interface"' not in page
    assert 'Submit for review' in page
    resp = owner.post('/api/register_service', json={
        'service_name': 'direct-link', 'hosting': 'public', 'web_interface': True,
        'link_url': 'https://example.org/direct',
        'access_project_ids': [CONSUMER_PROJECT]})
    assert resp.status_code == 201 and resp.json['status'] == 'pending'
    # The form fills only request-type fields from its link, by field ID: the link
    # carries the service project's UUID and name and nothing else
    form = resp.json['review_form_url']
    assert form.startswith(portal.config['WEB_SERVICE_REVIEW_URL'] + '?')
    assert parse_qs(urlparse(form).query) == {'customfield_10058': [CONSUMER_PROJECT],
                                              'customfield_10059': ['Service - Echo']}
    # The rest of the review is copied from the portal page into the form
    page = owner.get('/register_service/success/direct-link').get_data(as_text=True)
    assert f'href="{escape(form)}"' in page and 'id="review-text"' in page
    assert 'Security review: direct-link' in page and 'https://example.org/direct' in page
    # in the form's own questions and answers
    for answer in ('This request is for: Review of a new service',
                   'Where it runs: At a public address', 'Address: https://example.org/direct',
                   'Access requests by email: No', 'Marketplace page: http://localhost/available_services/direct-link'):
        assert answer in page
    # Not a question: a public service's own address is what users open
    assert 'Own web interface' not in page
    assert f'data-copy="{CONSUMER_PROJECT}"' in page and 'id="copy-review-text"' in page
    assert 'Copy review text' in owner.get('/my_services').get_data(as_text=True)

    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    assert 'direct-link' not in consumer.get('/available_services').get_data(as_text=True)
    assert consumer.get('/available_services/direct-link').status_code == 404
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        assert 'direct-link' in admin.get('/admin').get_data(as_text=True)
        approve_as(portal, admin, 'direct-link')
    with portal.app_context():
        svc = Service.query.filter_by(name='direct-link').one()
        assert (svc.status, svc.hosting, svc.auth_mode) == ('active', 'public', 'link')
    assert b'href="https://example.org/direct"' in consumer.get('/available_services/direct-link').data


def test_legacy_web_request_can_be_completed_or_rejected(portal, service):
    from models import Service
    owner = _legacy_web_request(portal, 'legacy-complete')
    _legacy_web_request(portal, 'legacy-reject')
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        details = {'service_name': 'legacy-added', 'title': 'Legacy Added',
                   'link_url': 'https://example.org/legacy'}
        assert admin.post('/admin/web_requests/legacy-complete/complete', json=details).status_code == 200
        assert admin.post('/admin/web_requests/legacy-reject/reject').json == {'ok': True}
    assert owner.post('/admin/web_requests/legacy-added/reject').status_code == 403
    with portal.app_context():
        assert Service.query.filter_by(name='legacy-added').one().status == 'active'
        assert Service.query.filter_by(name='legacy-reject').first() is None


def test_every_registration_waits_for_approval_before_listing_or_use(portal, service, node):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    fabnet = {
        'service_name': 'pending-fabnet', 'hosting': 'fabnet',
        'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'Echo',
                     'endpoint': '/api/echo', 'method': 'GET'}],
    }
    resp = owner.post('/api/register_service', json=fabnet)
    assert resp.status_code == 201 and resp.json['status'] == 'pending'
    assert b'pending-fabnet' not in portal.test_client().get('/available_services').data
    assert owner.get('/available_services/pending-fabnet').status_code == 200
    denied = owner.get('/available_services/pending-fabnet/proxy/w1')
    assert denied.status_code == 403 and b'approved its security review' in denied.data
    approve(portal, 'pending-fabnet')
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    consumer.get('/available_services/pending-fabnet')
    assert consumer.get('/available_services/pending-fabnet/proxy/w1').status_code == 200

    # A public service is only linked to: one sent with a form has none, and is never called
    public = {
        'service_name': 'pending-public', 'hosting': 'public',
        'link_url': 'https://example.org/public', 'access_project_ids': [CONSUMER_PROJECT],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET'}],
    }
    resp = owner.post('/api/register_service', json=public)
    assert resp.status_code == 201 and resp.json['status'] == 'pending'
    assert b'pending-public' not in portal.test_client().get('/available_services').data
    approve(portal, 'pending-public')
    assert _saved_widgets(portal, 'pending-public') == []
    consumer.get('/available_services/pending-public')
    assert consumer.get('/available_services/pending-public/proxy/w1').status_code in (400, 401)


def test_public_service_is_linked_and_given_the_token_check_if_it_has_none(portal, service):
    """A public service is reached by its users directly: the portal links to it and
    never calls it. Its owner says whether it checks FABRIC tokens itself; if not, they
    get the token check to add, and the reviewer is told."""
    from models import Service
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    base = {'hosting': 'public', 'access_project_ids': [CONSUMER_PROJECT]}

    for name, address in (('public-http-off', 'http://example.org'),
                          ('public-loopback-off', 'https://127.0.0.1:8443')):
        resp = owner.post('/api/register_service', json=dict(base, service_name=name, link_url=address))
        assert resp.status_code == 400 and resp.json['field'] == 'link_url', (address, resp.json)
    resp = owner.post('/api/register_service', json=dict(
        base, service_name='bad-answer', link_url='https://example.org', fabric_auth='yes'))
    assert resp.status_code == 400 and resp.json['field'] == 'fabric_auth'

    # Not checking tokens yet: the token check to add, filled in with the project
    resp = owner.post('/api/register_service', json=dict(
        base, service_name='public-no-check', link_url='https://example.org/api', fabric_auth=False))
    assert resp.status_code == 201, resp.json
    code = resp.json['flask_template']
    compile(code, 'fabric_auth.py', 'exec')
    assert 'def check_fabric_token(' in code and CONSUMER_PROJECT in code and '@app.route' not in code.split('# ── Example')[0]
    page = owner.get('/register_service/success/public-no-check').get_data(as_text=True)
    assert 'add the FABRIC token check' in page and 'check_fabric_token' in page
    assert 'Authenticates users with their FABRIC token: No, not yet (its owner was given the code to add' in page   # in the review text
    with portal.app_context():
        saved = Service.query.filter_by(name='public-no-check').one()
        assert (saved.auth_mode, saved.fabric_auth, saved.canvas_json) == ('link', False, '[]')
    approve(portal, 'public-no-check')
    assert b'>Public</span>' in owner.get('/my_services').data
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    page = consumer.get('/available_services/public-no-check').get_data(as_text=True)
    assert 'href="https://example.org/api"' in page and 'Inactive' not in page   # linked, not health-checked
    assert consumer.get('/available_services/public-no-check/proxy/w1').status_code in (400, 401)

    # It checks them now: nothing to add, and no new review (it was not approved without the check)
    resp = owner.post('/api/update_service', json=dict(
        base, service_name='public-no-check', link_url='https://example.org/api', fabric_auth=True))
    assert resp.status_code == 200 and resp.json['review_needed'] is False, resp.json
    page = owner.get('/register_service/success/public-no-check').get_data(as_text=True)
    assert 'Nothing to install' in page and 'check_fabric_token' not in page
    # The live preview gives the same code before anything is saved
    preview = owner.post('/api/preview_template', json=dict(base, fabric_auth=False))
    assert preview.status_code == 200 and 'def check_fabric_token(' in preview.json['template']


def test_fabnet_service_that_checks_tokens_itself_gets_no_app(portal, service, node):
    """On FABnet users always call the service from its page. An owner whose API already
    checks FABRIC tokens gives its endpoint and gets no generated app."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = {'service_name': 'own-api', 'hosting': 'fabnet', 'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}],
            'widgets': [{'id': 'w1', 'type': 'form', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET'}]}
    resp = owner.post('/api/register_service', json=dict(body, fabric_auth=True))
    assert resp.status_code == 201 and resp.json['flask_template'] is None
    page = owner.get('/register_service/success/own-api').get_data(as_text=True)
    assert 'Nothing to install' in page and 'GET /health' in page and 'id="flask-template"' not in page
    assert 'Authenticates users with their FABRIC token: Yes, it already checks them' in page
    approve(portal, 'own-api')
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    consumer.get('/available_services/own-api')
    assert consumer.get('/available_services/own-api/proxy/w1').status_code == 200
    # Saying it no longer checks them changes what was reviewed: the owner is asked,
    # and the service goes back to review, now with the generated app
    resp = owner.post('/api/update_service', json=dict(body, fabric_auth=False))
    assert resp.status_code == 409 and resp.json['confirm_review'] is True
    resp = owner.post('/api/update_service', json=dict(body, fabric_auth=False, confirm_review=True))
    assert resp.status_code == 200 and resp.json['review_needed'] is True and resp.json['status'] == 'pending'
    page = owner.get('/register_service/success/own-api').get_data(as_text=True)
    assert 'id="flask-template"' in page and 'set up the Flask app' in page
    assert 'Authenticates users with their FABRIC token: No, not yet (its owner was given the code to add' in page
    # Admins see the answer in the review queue, worded as in the help desk form
    with as_admin(portal, portal.test_client(), 'TestOutsider') as admin:
        queue = admin.get('/admin').get_data(as_text=True)
    assert 'Authenticates users with their FABRIC token:' in ' '.join(queue.split())
    assert 'No, not yet (its owner was given the code to add)' in queue
    # "It checks them now" needs no new review, and an edit that leaves the question out keeps the answer
    approve(portal, 'own-api')
    resp = owner.post('/api/update_service', json=dict(body, fabric_auth=True))
    assert resp.status_code == 200 and resp.json['review_needed'] is False
    assert owner.post('/api/update_service', json=body).json['review_needed'] is False
    with portal.app_context():
        from models import Service
        assert Service.query.filter_by(name='own-api').one().fabric_auth is True


def test_public_api_from_before_becomes_a_link_waiting_for_review(portal):
    """The portal no longer calls public APIs: one registered as such is turned into a
    link at startup, and an admin looks at it before it is listed again."""
    from app import _upgrade_database
    from models import Service, User, db
    with portal.app_context():
        owner = User.query.filter_by(fabric_uuid=USER_IDS['TestAuthor']).one()
        db.session.add(Service(name='old-public-api', owner_id=owner.id, hosting='public',
                               auth_mode='fabric_token', status='active', link_url='https://api.example.org',
                               access_project_id=CONSUMER_PROJECT,
                               access_project_ids_json=json.dumps([CONSUMER_PROJECT]),
                               canvas_json=json.dumps([{'id': 'w1', 'endpoint': '/x', 'method': 'GET'}])))
        db.session.commit()
        _upgrade_database()
        db.session.expire_all()
        svc = Service.query.filter_by(name='old-public-api').one()
        assert (svc.auth_mode, svc.status, svc.canvas_json, svc.fabric_auth) == ('link', 'pending', '[]', None)
        db.session.delete(svc)
        db.session.commit()


def test_fabnet_address_cannot_be_a_public_link(portal):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    resp = owner.post('/api/register_service', json={
        'service_name': 'fabnet-public-link', 'hosting': 'public', 'web_interface': True,
        'link_url': 'http://[::1]:8080', 'access_project_ids': [CONSUMER_PROJECT]})
    assert resp.status_code == 400 and 'address' in resp.json['error']


def test_editing_active_service_reviews_only_location_changes(portal, service, node):
    from models import Service, db
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = {
        'service_name': 'edit-review', 'hosting': 'fabnet',
        'access_project_ids': [CONSUMER_PROJECT], 'description': 'before',
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'Echo',
                     'endpoint': '/api/echo', 'method': 'GET'}],
    }
    assert owner.post('/api/register_service', json=body).status_code == 201
    approve(portal, 'edit-review')
    resp = owner.post('/api/update_service', json=dict(body, description='after'))
    assert resp.status_code == 200 and resp.json['status'] == 'active'
    assert resp.json['review_needed'] is False
    changed = dict(body, description='after')
    changed['nodes'] = [{'name': 'n', 'ipv6': '::1', 'port': node['port'] + 1}]
    # Nothing is saved until the owner confirms taking a listed service off the list
    resp = owner.post('/api/update_service', json=changed)
    assert resp.status_code == 409 and resp.json['confirm_review'] is True
    with portal.app_context():
        saved = Service.query.filter_by(name='edit-review').one()
        assert saved.status == 'active' and json.loads(saved.nodes_json)[0]['port'] == node['port']
    resp = owner.post('/api/update_service', json=dict(changed, confirm_review=True))
    assert resp.status_code == 200 and resp.json['status'] == 'pending'
    assert resp.json['review_needed'] is True


def test_approve_rejects_stale_nodes_json(portal, service, node):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = {
        'service_name': 'stale-nodes', 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'Echo',
                     'endpoint': '/api/echo', 'method': 'GET'}],
    }
    assert owner.post('/api/register_service', json=body).status_code == 201
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        stale = _review_payload(portal, 'stale-nodes')
        stale['nodes_json'] = json.dumps([{'name': 'n', 'ipv6': '::1', 'port': node['port'] + 1}])
        assert admin.post('/admin/services/stale-nodes/review', json=stale).status_code == 409
        approve_as(portal, admin, 'stale-nodes')


def test_owner_changes_web_address_and_service_returns_to_review(portal, service):
    owner = add_web_service(portal, 'fixed-link', 'https://example.org/fixed', title='Fixed Link')
    body = {'service_name': 'fixed-link', 'title': 'Fixed Link', 'hosting': 'public',
            'web_interface': True,
            'link_url': 'https://example.org/fixed', 'access_project_ids': [CONSUMER_PROJECT]}
    resp = owner.post('/api/update_service', json=dict(body, description='new words', title='Renamed'))
    assert resp.status_code == 200 and not resp.json['review_needed'] and resp.json['status'] == 'active'
    resp = owner.post('/api/update_service', json=dict(body, link_url='https://example.org/elsewhere',
                                                        confirm_review=True))
    assert resp.status_code == 200 and resp.json['review_needed'] and resp.json['status'] == 'pending'
    page = owner.get('/edit_service/fixed-link').get_data(as_text=True)
    assert 'id="address-change-btn"' not in page and 'readonly' not in page
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    assert consumer.get('/available_services/fixed-link').status_code == 404
    approve(portal, 'fixed-link')
    assert b'href="https://example.org/elsewhere"' in consumer.get('/available_services/fixed-link').data


def test_link_service(portal):
    _check_link_service(portal)


def _check_link_service(portal):
    client = add_web_service(portal, 'link-svc', 'https://example.org/my-service', description='hosted elsewhere')

    # Listed for everyone; the link itself is for members of its service project
    anonymous = portal.test_client()
    page = anonymous.get('/available_services/link-svc')
    assert page.status_code == 200
    assert b'href="https://example.org/my-service"' not in page.data
    assert b'>Public</span>' in anonymous.get('/available_services').data

    # Never proxied, even for a logged-in project member
    login(anonymous, 'TestConsumer')
    assert b'href="https://example.org/my-service"' in anonymous.get('/available_services/link-svc').data
    assert anonymous.get('/available_services/link-svc/proxy/w1').status_code in (400, 401)
    login(client, 'TestAuthor')
    assert b'>Public</span>' in client.get('/my_services').data
    assert b'Nothing to install' in client.get('/register_service/success/link-svc').data


@pytest.mark.parametrize('url', ['javascript:alert(1)', 'ftp://example.org', 'example.org', '',
                                 'data:text/html,hi', ' javascript:alert(1)'])
def test_link_rejects_bad_urls(portal, url):
    """A public web interface registration rejects a non-web address."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    resp = owner.post('/api/register_service', json={
        'service_name': 'link-bad', 'title': 'Bad', 'hosting': 'public',
        'web_interface': True, 'link_url': url, 'access_project_ids': [CONSUMER_PROJECT]})
    assert resp.status_code == 400 and 'address' in resp.json['error']


def test_switch_mode_on_edit(portal):
    """A service can move from FABnet to a public web interface, which needs review."""
    client = portal.test_client()
    _register(portal, 'switcher', 'GET', 8080)
    login(client, 'TestAuthor')
    resp = client.post('/api/update_service', json={
        'service_name': 'switcher', 'hosting': 'public', 'web_interface': True, 'confirm_review': True,
        'access_project_ids': [CONSUMER_PROJECT], 'link_url': 'https://example.org'})
    assert resp.status_code == 200 and resp.json['review_needed'] and resp.json['status'] == 'pending'

    # A failed update leaves the service unchanged (the API-key mode does not exist)
    resp = client.post('/api/update_service', json={'service_name': 'switcher', 'auth_mode': 'api_key'})
    assert resp.status_code == 400
    from models import Service
    with portal.app_context():
        assert Service.query.filter_by(name='switcher').first().auth_mode == 'link'


# ── Existing databases get the new columns ──

def test_old_database_is_upgraded(tmp_path):
    import sqlite3
    db_file = tmp_path / 'old.db'
    conn = sqlite3.connect(db_file)
    conn.execute("""CREATE TABLE services (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
        description VARCHAR, owner_id INTEGER NOT NULL, access_project_id VARCHAR,
        access_project_ids_json TEXT, node_ipv6 VARCHAR, node_port INTEGER, nodes_json TEXT,
        api_key VARCHAR, icon_color VARCHAR, canvas_json TEXT NOT NULL, status VARCHAR NOT NULL,
        created_at DATETIME, updated_at DATETIME)""")
    conn.execute("INSERT INTO services (name, owner_id, canvas_json, status) VALUES ('old', 1, '[]', 'active')")
    conn.commit()
    conn.close()

    env = dict(os.environ, PORTAL_ENV_FILE='/nonexistent', PORTAL_SECRET_KEY='k',
               PORTAL_DATABASE_URI=f'sqlite:///{db_file}')
    subprocess.run([sys.executable, '-c', 'import app'], cwd=os.path.join(ROOT, 'portal'),
                   env=env, check=True, capture_output=True)

    conn = sqlite3.connect(db_file)
    row = conn.execute("SELECT auth_mode, hosting, link_url FROM services WHERE name='old'").fetchone()
    assert row == ('fabric_token', 'fabnet', None)


def test_workers_starting_together_upgrade_an_old_database_once(tmp_path):
    """gunicorn starts its workers at the same moment and each one upgrades the database:
    they take turns, and none fails on a column another one has just added."""
    import sqlite3
    db_file = tmp_path / 'old.db'
    conn = sqlite3.connect(db_file)
    conn.execute("""CREATE TABLE services (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
        description VARCHAR, owner_id INTEGER NOT NULL, access_project_id VARCHAR,
        access_project_ids_json TEXT, node_ipv6 VARCHAR, node_port INTEGER, nodes_json TEXT,
        api_key VARCHAR, icon_color VARCHAR, canvas_json TEXT NOT NULL, status VARCHAR NOT NULL,
        created_at DATETIME, updated_at DATETIME)""")
    conn.commit()
    conn.close()

    env = dict(os.environ, PORTAL_ENV_FILE='/nonexistent', PORTAL_SECRET_KEY='k',
               PORTAL_DATABASE_URI=f'sqlite:///{db_file}')
    workers = [subprocess.Popen([sys.executable, '-c', 'import app'], cwd=os.path.join(ROOT, 'portal'),
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
               for _ in range(6)]
    for worker in workers:
        _, err = worker.communicate(timeout=60)
        assert worker.returncode == 0, err.decode()[-2000:]
    conn = sqlite3.connect(db_file)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(services)')}
    assert {'auth_mode', 'hosting', 'fabric_auth'} <= columns


def test_api_key_services_become_token_services(tmp_path):
    import sqlite3
    db_file = tmp_path / 'with_api_key.db'
    conn = sqlite3.connect(db_file)
    conn.execute("""CREATE TABLE services (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL,
        description VARCHAR, owner_id INTEGER NOT NULL, access_project_id VARCHAR,
        access_project_ids_json TEXT, node_ipv6 VARCHAR, node_port INTEGER, nodes_json TEXT,
        api_key VARCHAR, auth_mode VARCHAR NOT NULL, link_url VARCHAR, icon_color VARCHAR,
        canvas_json TEXT NOT NULL, status VARCHAR NOT NULL, created_at DATETIME, updated_at DATETIME)""")
    conn.execute("INSERT INTO services (name, owner_id, auth_mode, canvas_json, status) "
                 "VALUES ('a', 1, 'api_key', '[]', 'active'), ('b', 1, 'link', '[]', 'active')")
    conn.commit()
    conn.close()

    env = dict(os.environ, PORTAL_ENV_FILE='/nonexistent', PORTAL_SECRET_KEY='k',
               PORTAL_DATABASE_URI=f'sqlite:///{db_file}')
    subprocess.run([sys.executable, '-c', 'import app'], cwd=os.path.join(ROOT, 'portal'),
                   env=env, check=True, capture_output=True)

    conn = sqlite3.connect(db_file)
    rows = {name: (auth_mode, hosting)
            for name, auth_mode, hosting in conn.execute("SELECT name, auth_mode, hosting FROM services")}
    assert rows == {'a': ('fabric_token', 'fabnet'), 'b': ('link', 'public')}


def test_api_key_mode_cannot_be_registered(portal):
    client = portal.test_client()
    login(client, 'TestAuthor')
    resp = client.post('/api/register_service', json={
        'service_name': 'old-style', 'auth_mode': 'api_key', 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]})
    assert resp.status_code == 400



# ── Handover contract: any login method only has to supply a valid FABRIC token ──

AUTHOR = '11111111-1111-1111-1111-111111111111'


@pytest.mark.parametrize('user_uuid,can_register,projects', [
    (AUTHOR, True, {AUTHOR_RESEARCH_PROJECT, CONSUMER_PROJECT}),  # full project list, not just one
    (CONSUMER, False, {CONSUMER_PROJECT}),
])
def test_login_with_fabric_token(portal, fabric_uis, user_uuid, can_register, projects):
    """What a new login method (e.g. CILogon) calls once it has the token.
    Runs the real FABRIC lookup code against the stand-in FABRIC user service."""
    from flask import session
    from routes.auth import login_with_fabric_token
    token = make_token(user_uuid)

    with portal.test_request_context():
        user, error = login_with_fabric_token(token)
        assert error is None
        assert user['can_register'] is can_register
        assert set(user['project_ids']) == projects
        assert session['portal_user']['uuid'] == user_uuid
        import token_store
        assert token_store.get() == token  # passed on to service nodes


def test_login_rejects_resource_token(portal, fabric_uis):
    """Resource tokens can create slices as the user, so they must never reach services."""
    from routes.auth import login_with_fabric_token
    with portal.test_request_context():
        user, error = login_with_fabric_token(make_token(CONSUMER, scope='resource'))
        assert user is None and "'resource' token" in error
    # The login page refuses it too
    resp = portal.test_client().post('/auth/login',
                                     json={'id_token': make_token(CONSUMER, scope='resource')})
    assert resp.status_code == 401 and 'service' in resp.json['error']


@pytest.mark.parametrize('token', ['', 'not-a-fabric-token'])
def test_login_with_invalid_fabric_token(portal, fabric_uis, token):
    from routes.auth import login_with_fabric_token
    with portal.test_request_context():
        user, error = login_with_fabric_token(token)
        assert user is None and error


# ── Token test page: checks a real token with FABRIC, no login ──

def test_token_test_page(portal, fabric_uis):
    client = portal.test_client()
    assert b'Test a FABRIC token' in client.get('/token_test').data

    resp = client.post('/api/token_test', json={'id_token': make_token(CONSUMER)})
    assert resp.status_code == 200
    assert resp.json['name'] == 'TestConsumer'
    assert resp.json['project_ids'] == [CONSUMER_PROJECT]
    assert resp.json['can_register'] is False
    with client.session_transaction() as s:
        assert 'portal_user' not in s  # checking does not log in

    author_info = client.post('/api/token_test', json={'id_token': make_token(AUTHOR)}).json
    assert author_info['can_register'] is True
    assert set(author_info['project_ids']) == {AUTHOR_RESEARCH_PROJECT, CONSUMER_PROJECT}

    assert client.post('/api/token_test', json={'id_token': 'garbage'}).status_code == 401
    resource = client.post('/api/token_test',
                           json={'id_token': make_token(CONSUMER, scope='resource')})
    assert resource.status_code == 401 and 'service' in resource.json['error']
    assert client.post('/api/token_test', json={}).status_code == 400


# ── Login page: "Sign in with FABRIC" button, token paste only on /token_test ──

def test_login_page_without_automated_login(portal):
    page = portal.test_client().get('/login?next=/available_services/x').data
    assert b'Sign in with FABRIC' in page and b'disabled' in page
    assert b'token_test' not in page   # the token test page is not linked from here
    assert b'<textarea' not in page  # no token paste on the login page


def test_login_page_points_at_automated_login(portal, monkeypatch):
    monkeypatch.setitem(portal.config, 'LOGIN_URL', '/auth/fabric/start')
    page = portal.test_client().get('/login?next=/my_services').data
    assert b'href="/auth/fabric/start?next=/my_services"' in page


def test_service_page_asks_to_log_in(portal, service):
    page = portal.test_client().get('/available_services/echo-svc').data
    assert b'href="/login?next=/available_services/echo-svc"' in page
    assert b'<textarea' not in page
    assert portal.test_client().post('/available_services/echo-svc/auth',
                                     json={'id_token': make_token(CONSUMER)}).status_code in (404, 405)


def test_token_test_login_keeps_next(portal):
    page = portal.test_client().get('/token_test?next=/available_services/echo-svc').data
    assert b'"/available_services/echo-svc"' in page



# ── Authors can use their own endpoint paths (e.g. an existing API) ──

@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_custom_endpoint_behind_gateway(portal, fabric_uis, tmp_path, method):
    name, port = f'custom-path-{method.lower()}', _free_port(socket.AF_INET6, '::1')
    template = _register(portal, name, method, port, endpoint='/v1/2d-scan')
    assert "@app.route('/v1/2d-scan'" in template
    script = tmp_path / 'app.py'
    script.write_text(template)
    proc = _start_node_app(script, port, FABRIC_UIS_URL=fabric_uis)
    try:
        resp = _call_as_consumer(portal, name, method)
        assert resp.status_code == 200, resp.data
        assert resp.json['caller']['name'] == 'TestConsumer'
    finally:
        proc.terminate()


@pytest.mark.parametrize('path,expected', [
    ('/api/service_config', 'api_service_config'),
    ('/v1/2d-scan', 'v1_2d_scan'),
    ('/2d/scan', 'endpoint_2d_scan'),
    ('/class', 'endpoint_class'),
    ('/x.json', 'x_json'),
])
def test_generated_function_names_are_valid(path, expected):
    from template_generator import _func_name, generate_flask_template
    assert _func_name(path) == expected
    widget = {'id': 'w1', 'type': 'form', 'label': 'x', 'endpoint': path, 'method': 'GET'}
    compile(generate_flask_template([widget], 8080), 'app.py', 'exec')


# ── Sign in with FABRIC: login cookie -> service projects -> a service token per project ──

from urllib.parse import parse_qs, urlparse  # noqa: E402

from fabric_uis_standin import (COOKIE_NAME, ISSUED, RESEARCH_PROJECT,  # noqa: E402
                                SECOND_SERVICE_PROJECT, login_cookie)

RESEARCHER = '44444444-4444-4444-4444-444444444444'
TWO_PROJECTS = '55555555-5555-5555-5555-555555555555'


def _claims(token):
    import base64, json
    payload = token.split('.')[1]
    return json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))


def fabric_sign_in(client, user_uuid, next_url=None):
    """What the browser does after vouch-proxy has set the FABRIC login cookie."""
    client.post('/auth/logout')
    client.set_cookie(COOKIE_NAME, login_cookie(user_uuid))
    return client.get('/auth/fabric/callback' + (f'?next={next_url}' if next_url else ''))


def test_sign_in_starts_at_vouch(portal):
    """Without the login cookie, the browser is sent to vouch-proxy, to come back to the callback."""
    resp = portal.test_client().get('/auth/fabric/start?next=/available_services/echo-svc')
    assert resp.status_code == 302
    target = urlparse(resp.headers['Location'])
    assert target.path == '/vouch/login'
    callback = urlparse(parse_qs(target.query)['url'][0])
    assert callback.scheme and callback.netloc  # vouch needs a full address
    assert callback.path == '/auth/fabric/callback'
    assert parse_qs(callback.query)['next'] == ['/available_services/echo-svc']


def test_sign_in_does_not_return_to_other_sites(portal):
    resp = portal.test_client().get('/auth/fabric/start?next=https://evil.example/')
    callback = urlparse(parse_qs(urlparse(resp.headers['Location']).query)['url'][0])
    assert callback.query == ''
    client = portal.test_client()
    resp = fabric_sign_in(client, CONSUMER, next_url='//evil.example/')
    assert resp.headers['Location'] == '/available_services'


def test_sign_in_with_fabric_cookie(portal, fabric_uis):
    client = portal.test_client()
    resp = fabric_sign_in(client, AUTHOR)
    assert resp.status_code == 302 and resp.headers['Location'] == '/available_services'
    with client.session_transaction() as s:
        user = s['portal_user']
    assert user['uuid'] == AUTHOR and user['signed_in_with'] == 'fabric'
    assert user['can_register'] is True
    assert set(user['project_ids']) == {AUTHOR_RESEARCH_PROJECT, CONSUMER_PROJECT}
    # Only the service project counts for using services; the research project is not one
    assert user['service_projects'] == [{'uuid': CONSUMER_PROJECT, 'name': 'Service - Echo', 'owner': True}]

    # Already signed in with FABRIC elsewhere: the Sign in button logs straight in
    client.post('/auth/logout')
    client.set_cookie(COOKIE_NAME, login_cookie(CONSUMER))
    resp = client.get('/auth/fabric/start?next=/available_services/echo-svc')
    assert resp.headers['Location'] == '/available_services/echo-svc'


@pytest.mark.parametrize('names', [
    ['{n}_1of3', '{n}_2of3', '{n}_3of3'],   # how vouch-proxy names the pieces
    ['{n}', '{n}_1', '{n}_2'],
])
def test_sign_in_joins_a_cookie_split_in_pieces(portal, fabric_uis, service, names):
    """A large login cookie arrives in pieces. FABRIC only reads one whole cookie
    (so does the stand-in), so the portal joins the pieces before passing it on."""
    client = portal.test_client()
    value = login_cookie(CONSUMER)
    for name, piece in zip(names, (value[:40], value[40:80], value[80:])):
        client.set_cookie(name.format(n=COOKIE_NAME), piece)
    assert client.get('/auth/fabric/callback').headers['Location'] == '/available_services'
    # ... also when asking the Credential Manager for the service token
    client.get('/available_services/echo-svc')
    resp = client.get('/available_services/echo-svc/proxy/w1')
    assert resp.status_code == 200, resp.data
    assert _claims(resp.json['authorization'][len('Bearer '):])['uuid'] == CONSUMER


@pytest.mark.parametrize('name', ['{n}_1of999999999999', '{n}_1of99', '{n}_5of17', '{n}_1of0'])
def test_made_up_piece_counts_are_ignored(portal, name):
    """Cookie names come from the browser; a huge piece count must not make the portal work."""
    from fabric_auth import vouch_cookies
    with portal.test_request_context():
        start = time.time()
        assert vouch_cookies({name.format(n=COOKIE_NAME): 'x'}) == {}
        # Pieces that disagree on the count are not joined either
        assert vouch_cookies({f'{COOKIE_NAME}_1of2': 'a', f'{COOKIE_NAME}_2of3': 'b'}) == {}
        assert time.time() - start < 0.5


def test_sign_in_refuses_a_cookie_with_a_piece_missing(portal, fabric_uis):
    client = portal.test_client()
    value = login_cookie(CONSUMER)
    client.set_cookie(f'{COOKIE_NAME}_1of3', value[:40])
    client.set_cookie(f'{COOKIE_NAME}_3of3', value[80:])
    assert client.get('/auth/fabric/callback').headers['Location'].startswith('/login?error=')


@pytest.mark.parametrize('cookie', [None, 'garbage', 'expired'])
def test_sign_in_fails_without_a_valid_cookie(portal, fabric_uis, cookie):
    client = portal.test_client()
    if cookie:
        client.set_cookie(COOKIE_NAME, login_cookie(CONSUMER, lifetime=-10) if cookie == 'expired' else cookie)
    resp = client.get('/auth/fabric/callback')
    assert resp.status_code == 302 and resp.headers['Location'].startswith('/login?error=')
    with client.session_transaction() as s:
        assert 'portal_user' not in s
    # A cookie FABRIC refuses does not log in from the start page either: go to vouch
    assert urlparse(client.get('/auth/fabric/start').headers['Location']).path == '/vouch/login'


def test_user_sees_all_their_service_projects(portal, fabric_uis):
    """The stand-in returns projects 5 at a time; inactive and non-service ones are left out."""
    client = portal.test_client()
    fabric_sign_in(client, TWO_PROJECTS)
    page = client.get('/available_services').data
    assert b'Service - Echo' in page and b'Service - Second' in page
    fabric_sign_in(client, RESEARCHER)
    page = client.get('/available_services').data
    assert b'not a member of any FABRIC service project yet' in page
    assert b'Service - Retired' not in page and b'Some Research' not in page


def _set_service_project(portal, name, project):
    """Put a service under a project its author is not a member of (the form only
    offers the author's own service projects), as if it had been registered by a member."""
    import json as _json
    from models import Service, db
    with portal.app_context():
        svc = Service.query.filter_by(name=name).first()
        svc.access_project_id = project
        svc.access_project_ids_json = _json.dumps([project])
        db.session.commit()


def test_service_list_greys_out_services_the_user_cannot_use(portal, service):
    client = portal.test_client()
    # A service open to a research project, and one open to another service project
    login(client, 'TestAuthor')
    for name, project in (('research-only', RESEARCH_PROJECT), ('second-only', SECOND_SERVICE_PROJECT)):
        resp = client.post('/api/register_service', json={
            'service_name': name, 'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]})
        assert resp.status_code == 201, resp.json
        approve(portal, name)
        _set_service_project(portal, name, project)

    import re

    def locked(page, name):
        """True if the service's card is greyed out, False if usable. It must be listed."""
        card = re.search(rb'<div class="col service-col"(?:(?!service-col).)*?href="/available_services/'
                         + name.encode() + rb'"', page, re.S)
        assert card, f'{name} is not listed'
        return b'service-card-locked' in card.group(0)

    # Every service is listed for everyone; the author cannot use research-only either
    page = client.get('/available_services').data
    assert not locked(page, 'echo-svc')
    assert locked(page, 'research-only') and locked(page, 'second-only')
    assert b'Request access' in page

    fabric_sign_in(client, CONSUMER)
    page = client.get('/available_services').data
    assert not locked(page, 'echo-svc')
    assert locked(page, 'research-only') and locked(page, 'second-only')

    fabric_sign_in(client, TWO_PROJECTS)
    page = client.get('/available_services').data
    assert not locked(page, 'echo-svc') and not locked(page, 'second-only')
    assert locked(page, 'research-only')

    # A research project gives no access, even when the service lists it
    fabric_sign_in(client, RESEARCHER)
    page = client.get('/available_services').data
    assert locked(page, 'echo-svc') and locked(page, 'research-only')
    assert client.get('/available_services/research-only/proxy/w1').status_code == 401
    # The service's page says how to get access: the allowed project on the FABRIC portal
    page = client.get('/available_services/echo-svc').data
    assert b'Request access' in page and b'Echo GET' not in page
    assert f'href="https://portal.fabric-testbed.net/projects/{CONSUMER_PROJECT}"'.encode() in page

    # Not logged in: listed, greyed out, asked to log in rather than to request access
    anonymous = portal.test_client().get('/available_services').data
    assert locked(anonymous, 'echo-svc')
    assert b'Log in to use' in anonymous and b'Request access' not in anonymous


def test_approved_website_links_are_listed_for_everyone(portal):
    add_web_service(portal, 'link-for-all', 'https://example.org', title='Link for all')
    assert b'href="/available_services/link-for-all"' in portal.test_client().get('/available_services').data


def test_node_gets_a_service_token_for_the_service_project(portal, service):
    """Signed in with FABRIC: the Credential Manager issues the token, once per project."""
    client = portal.test_client()
    fabric_sign_in(client, TWO_PROJECTS)
    del ISSUED[:]
    assert b'Echo GET' in client.get('/available_services/echo-svc').data

    resp = client.get('/available_services/echo-svc/proxy/w1?host=example.org')
    assert resp.status_code == 200, resp.data
    assert resp.json['user_uuid'] == TWO_PROJECTS and resp.json['cookie'] is None
    token = resp.json['authorization'][len('Bearer '):]
    claims = _claims(token)
    assert claims['uuid'] == TWO_PROJECTS and claims['scope'] == 'service'
    # echo-svc allows CONSUMER_PROJECT, not the user's first service project
    assert [(p['uuid'], p['project_type']) for p in claims['projects']] == [(CONSUMER_PROJECT, 'service')]
    assert ISSUED == [(TWO_PROJECTS, CONSUMER_PROJECT, 'FABRIC Service Marketplace: echo-svc')]

    # The token is kept for the session: not issued again
    again = client.post('/available_services/echo-svc/proxy/w2', json={'title': 'hi'})
    assert again.json['authorization'] == f'Bearer {token}' and len(ISSUED) == 1

    # A service open to the user's other project gets a token for that project.
    # (Its node is not running, so the call fails after the token was issued.)
    login_as_author = portal.test_client()
    login(login_as_author, 'TestAuthor')
    login_as_author.post('/api/register_service', json={
        'service_name': 'second-project-svc', 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': _free_port(socket.AF_INET6, '::1')}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]})
    approve(portal, 'second-project-svc')
    _set_service_project(portal, 'second-project-svc', SECOND_SERVICE_PROJECT)
    client.get('/available_services/second-project-svc')
    client.get('/available_services/second-project-svc/proxy/w1')
    assert ISSUED[1:] == [(TWO_PROJECTS, SECOND_SERVICE_PROJECT,
                           'FABRIC Service Marketplace: second-project-svc')]

    # Logging out forgets the tokens
    from models import ServiceToken, User
    with portal.app_context():
        user_id = User.query.filter_by(fabric_uuid=TWO_PROJECTS).first().id
        assert ServiceToken.query.filter_by(user_id=user_id).count() == 2
    client.post('/auth/logout')
    with portal.app_context():
        assert ServiceToken.query.filter_by(user_id=user_id).count() == 0


def test_no_token_for_another_user(portal, service):
    """The login cookie changed to another user after signing in: nothing is passed on."""
    client = portal.test_client()
    fabric_sign_in(client, CONSUMER)
    client.get('/available_services/echo-svc')
    client.set_cookie(COOKIE_NAME, login_cookie(TWO_PROJECTS))
    resp = client.get('/available_services/echo-svc/proxy/w1')
    assert resp.status_code == 401 and 'sign-in changed' in resp.json['error']


def test_widget_needs_the_login_cookie_to_get_a_token(portal, service):
    client = portal.test_client()
    fabric_sign_in(client, CONSUMER)
    client.get('/available_services/echo-svc')
    client.delete_cookie(COOKIE_NAME)
    resp = client.get('/available_services/echo-svc/proxy/w1')
    assert resp.status_code == 401 and 'sign in again' in resp.json['error']


def test_logout_also_ends_the_fabric_sign_in(portal, fabric_uis):
    client = portal.test_client()
    fabric_sign_in(client, CONSUMER)
    target = urlparse(client.post('/auth/logout').json['redirect'])
    assert target.path == '/vouch/logout' and parse_qs(target.query)['url'][0].endswith('/')
    # Logged in with a pasted token: there is no FABRIC sign-in to end
    login(client, 'TestConsumer')
    assert 'redirect' not in client.post('/auth/logout').json


def test_token_test_page_shows_service_projects(portal, fabric_uis):
    info = portal.test_client().post('/api/token_test', json={'id_token': make_token(AUTHOR)}).json
    assert info['service_projects'] == [{'uuid': CONSUMER_PROJECT, 'name': 'Service - Echo', 'owner': True}]


def test_old_session_without_service_projects_is_denied(portal, service):
    """A session from before this version has no service projects: log in again, no error page."""
    client = portal.test_client()
    login(client, 'TestConsumer')
    with client.session_transaction() as s:
        user = dict(s['portal_user'])
        user.pop('service_projects'); user.pop('signed_in_with')
        s['portal_user'] = user
        s.pop('auth_echo-svc', None)
    assert client.get('/available_services').status_code == 200
    assert b'Echo GET' not in client.get('/available_services/echo-svc').data


def test_a_service_has_one_project_which_must_be_the_authors_own(portal, service):
    client = portal.test_client()
    login(client, 'TestAuthor')

    def register(name, projects):
        return client.post('/api/register_service', json={
            'service_name': name, 'access_project_ids': projects,
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]})

    # Not a member of that service project
    assert register('not-mine', [SECOND_SERVICE_PROJECT]).status_code == 400
    # A project of theirs that is not a service project
    assert register('not-service', [AUTHOR_RESEARCH_PROJECT]).status_code == 400
    # More than one, or none
    assert register('two-projects', [CONSUMER_PROJECT, SECOND_SERVICE_PROJECT]).status_code == 400
    assert register('no-project', []).status_code == 400
    assert register('one-own-project', [CONSUMER_PROJECT]).status_code == 201

    # The form offers the service projects the author owns, by name
    page = client.get('/register_service').get_data(as_text=True)
    assert 'id="svc-project"' in page and 'Service - Echo' in page
    # Links out of the form open a new tab, so leaving never asks about unsaved changes
    links = re.findall(r'<a [^>]*>', page[page.index('<main'):page.index('</main>')])
    assert links and all('target="_blank"' in link for link in links), links

    # A member who is not an owner of the project cannot register under it,
    # and the form does not offer it
    member = portal.test_client()
    login(member, 'TestMemberAuthor')
    resp = member.post('/api/register_service', json={
        'service_name': 'member-not-owner', 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]})
    assert resp.status_code == 403 and 'service project' in resp.json['error']
    # and is sent to request a service project of their own
    resp = member.get('/register_service')
    assert resp.status_code == 403 and b'You do not own any service project' in resp.data


def test_editing_an_older_service_keeps_its_other_projects(portal, service):
    import json as _json
    from models import Service, db
    client = portal.test_client()
    login(client, 'TestAuthor')
    body = {'service_name': 'older-svc', 'access_project_ids': [CONSUMER_PROJECT], 'description': 'a',
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]}
    assert client.post('/api/register_service', json=body).status_code == 201
    # As registered before the one-project rule: two projects
    with portal.app_context():
        svc = Service.query.filter_by(name='older-svc').first()
        svc.access_project_ids_json = _json.dumps([CONSUMER_PROJECT, SECOND_SERVICE_PROJECT])
        db.session.commit()

    # Editing the description, project left as it is: both projects stay
    resp = client.post('/api/update_service', json=dict(body, description='b'))
    assert resp.status_code == 200, resp.json
    with portal.app_context():
        svc = Service.query.filter_by(name='older-svc').first()
        assert svc.description == 'b'
        assert _json.loads(svc.access_project_ids_json) == [CONSUMER_PROJECT, SECOND_SERVICE_PROJECT]


def test_old_session_reads_projects_again_once_only(portal, service):
    """A session from before ownership was recorded is sent to read the projects
    again, once: if that fails, the next visit does not redirect again."""
    client = portal.test_client()
    login(client, 'TestAuthor')
    with client.session_transaction() as sess:
        user = sess['portal_user']
        user['signed_in_with'] = 'fabric'
        for p in user['service_projects']:
            del p['owner']
        sess['portal_user'] = user

    first = client.get('/register_service')
    assert first.status_code == 302 and '/auth/fabric/start' in first.headers['Location']
    # The refresh did not happen (say FABRIC was unreachable): no second redirect
    second = client.get('/register_service')
    # Not known to be owned, so they are asked to request a service project
    assert second.status_code == 403 and b'You do not own any service project' in second.data


def test_service_has_a_friendly_name_and_an_address(portal, service):
    client = portal.test_client()
    login(client, 'TestAuthor')
    body = {'service_name': 'friendly-svc', 'title': 'My Friendly Service',
            'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]}
    assert client.post('/api/register_service', json=body).status_code == 201
    approve(portal, 'friendly-svc')

    # People see the name; the address keeps the short form
    listing = client.get('/available_services').get_data(as_text=True)
    assert 'My Friendly Service' in listing and '/available_services/friendly-svc' in listing
    assert 'My Friendly Service' in client.get('/available_services/friendly-svc').get_data(as_text=True)
    assert 'My Friendly Service' in client.get('/edit_service/friendly-svc').get_data(as_text=True)

    # A name typed where the address goes is refused, and the answer says which field
    resp = client.post('/api/register_service', json=dict(body, service_name='My Friendly Service 2'))
    assert resp.status_code == 400 and resp.json['field'] == 'service_name'
    # Too long a name
    resp = client.post('/api/register_service', json=dict(body, service_name='long-title', title='x' * 81))
    assert resp.status_code == 400

    # Without a name (older clients), the short name is shown
    assert client.post('/api/register_service', json={
        k: v for k, v in dict(body, service_name='no-title-svc').items() if k != 'title'}).status_code == 201
    approve(portal, 'no-title-svc')
    assert 'no-title-svc' in client.get('/available_services').get_data(as_text=True)


def test_nodes_may_be_on_fabnetv6_or_fabnetv4(portal, service):
    client = portal.test_client()
    login(client, 'TestAuthor')
    before = portal.config['SERVICE_NODE_NETWORK']
    portal.config['SERVICE_NODE_NETWORK'] = '2602:fcfb::/40, 10.128.0.0/10'

    def register(name, address):
        return client.post('/api/register_service', json={
            'service_name': name, 'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'n', 'ipv6': address, 'port': 8080}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]})
    try:
        assert register('v4-node', '10.141.1.2').status_code == 201
        assert register('v6-node', '2602:fcfb:9:18::2').status_code == 201
        # Outside both networks, and not an address at all
        for name, address in (('public-v4', '8.8.8.8'), ('private-v4', '192.168.1.5'),
                              ('local-v6', '::1'), ('not-ip', 'my-node.example.org')):
            resp = register(name, address)
            assert resp.status_code == 400, (address, resp.json)
    finally:
        portal.config['SERVICE_NODE_NETWORK'] = before


def test_approve_rejects_a_stale_public_address(portal, service):
    """An approval applies only to the public address the admin was shown."""
    from models import Service, db
    owner = add_web_service(portal, 'older-link', 'https://example.org/first')
    with portal.app_context():
        svc = Service.query.filter_by(name='older-link').one()
        svc.status, svc.review_ticket = 'pending', 'SR-1'
        db.session.commit()
    resp = owner.post('/api/update_service', json={
        'service_name': 'older-link', 'hosting': 'public', 'web_interface': True,
        'link_url': 'https://example.org/second',
        'access_project_ids': [CONSUMER_PROJECT]})
    assert resp.status_code == 200 and resp.json['review_needed']
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        stale = _review_payload(portal, 'older-link')
        stale['link_url'] = 'https://example.org/first'
        resp = admin.post('/admin/services/older-link/review', json=stale)
        assert resp.status_code == 409
        approve_as(portal, admin, 'older-link')


def test_request_access_names_the_project(portal, service):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = {
        'service_name': 'named-project-svc', 'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
        'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}],
    }
    assert owner.post('/api/register_service', json=body).status_code == 201
    approve(portal, 'named-project-svc')
    outsider = portal.test_client()
    login(outsider, 'TestOutsider')
    # The email button is the owner's choice, and off unless they switch it on
    assert 'mailto:' not in outsider.get('/available_services/named-project-svc').get_data(as_text=True)
    assert owner.post('/api/update_service', json=dict(body, allow_owner_email=True)).status_code == 200
    assert '"allow_owner_email": true' in owner.get('/edit_service/named-project-svc').get_data(as_text=True)
    page = outsider.get('/available_services/named-project-svc').get_data(as_text=True)
    assert 'Request to join Service - Echo' in page
    assert f'/projects/{CONSUMER_PROJECT}' in page
    # The owner's address, in a link for the user's own mail program (the portal sends nothing)
    assert 'href="mailto:author%40example.org?subject=Access%20to%20named-project-svc' in page
    assert 'Service%20-%20Echo' in page
    assert 'TestOutsider%20%28outsider%40example.org%29' in page
    # Not for visitors, and not for people who can use the service
    assert 'mailto:' not in portal.test_client().get('/available_services/named-project-svc').get_data(as_text=True)
    member = portal.test_client()
    login(member, 'TestConsumer')
    assert 'mailto:' not in member.get('/available_services/named-project-svc').get_data(as_text=True)
    # A second way to ask: the forum (PORTAL_ACCESS_HELP_URL)
    assert 'Ask on the FABRIC forum' in page and portal.config['ACCESS_HELP_URL'] in page
    before = portal.config['ACCESS_HELP_URL']
    portal.config['ACCESS_HELP_URL'] = ''
    try:
        assert 'Ask on the FABRIC forum' not in outsider.get('/available_services/named-project-svc').get_data(as_text=True)
    finally:
        portal.config['ACCESS_HELP_URL'] = before


# ── Pages around the edges: landing, menu, error pages, "can't register yet" ──

def test_landing_get_started_goes_to_registration(portal):
    client = portal.test_client()
    assert b'href="/register_service"' in client.get('/').data
    # Not logged in: registration asks for login and comes back
    resp = client.get('/register_service')
    assert resp.status_code == 302 and resp.headers['Location'] == '/login?next=/register_service'


def test_menu_marks_current_page(portal):
    page = portal.test_client().get('/available_services').get_data(as_text=True)
    assert 'class="icon-rail-item icon-rail-item--active" href="/available_services" aria-current="page"' in page
    assert 'class="icon-rail-item" href="/"' in page   # the other pages are not marked
    assert 'class="nav-link topbar-login" href="/login"' in page
    assert 'navbar-toggler' in page   # the menu button on small screens


def test_error_pages_use_portal_layout(portal):
    client = portal.test_client()
    resp = client.get('/no-such-page')
    assert resp.status_code == 404
    assert b'Page not found' in resp.data and b'fabric-navbar' in resp.data
    # Calls made by scripts get JSON
    resp = client.get('/api/no-such-call')
    assert resp.status_code == 404 and resp.json == {'error': 'Page not found'}
    login(client, 'TestConsumer')
    resp = client.get('/admin')
    assert resp.status_code == 403 and b'Not allowed' in resp.data and b'fabric-navbar' in resp.data


def test_cannot_register_without_owning_a_service_project(portal):
    """Owning a service project is what lets a user register: without one (even as a
    member of one) they are sent to request one. Owners register, whatever other projects they are in."""
    for name in ('TestConsumer', 'TestMemberAuthor', 'TestOutsider'):
        client = portal.test_client()
        login(client, name)
        resp = client.get('/register_service')
        assert resp.status_code == 403
        page = resp.get_data(as_text=True)
        assert 'You do not own any service project' in page
        assert f'href="{portal.config["SERVICE_PROJECT_REQUEST_URL"]}"' in page
        assert f'data-copy="{USER_IDS[name]}"' in page and 'Project Lead UUID' in page
        assert 'href="/register_service"' in page        # the menu still offers Register
        assert 'href="/my_services"' not in page
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    assert owner.get('/register_service').status_code == 200


def test_services_list_search_and_usable_first(portal, service):
    """Usable services come first; the search box and the "can use" filter are there."""
    import re
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    page = owner.get('/available_services').get_data(as_text=True)
    assert 'id="service-search"' in page
    flags = re.findall(r'class="col service-col"[^>]*?data-usable="(yes|no)"', page)
    assert flags and flags == sorted(flags, reverse=True)   # every "yes" before any "no"
    assert ('id="only-usable"' in page) == ('no' in flags)
    # Visitors are not offered the filter: they can use nothing until they log in
    assert 'id="only-usable"' not in portal.test_client().get('/available_services').get_data(as_text=True)


# ── The longer "About" text, the user menu, My Services actions ──

def test_about_text_is_saved_and_shown(portal, service):
    """An optional longer text: shown on the service's page, searchable in the list, limited in length."""
    client = portal.test_client()
    login(client, 'TestAuthor')
    body = {
        'service_name': 'echo-svc', 'title': 'Echo', 'description': 'test',
        'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n1', 'ipv6': '::1', 'port': service_port(portal)}],
        # Its widgets as they are: a changed endpoint would send it for review again
        'widgets': _saved_widgets(portal, 'echo-svc'),
    }
    resp = client.post('/api/update_service', json=dict(body, details='x' * 4001))
    assert resp.status_code == 400 and '4000' in resp.json['error']

    resp = client.post('/api/update_service', json=dict(body, details='First line\nAsk <b>Zed</b> for help'))
    assert resp.status_code == 200, resp.json
    page = client.get('/available_services/echo-svc').get_data(as_text=True)
    assert 'class="service-details' in page and 'First line\nAsk &lt;b&gt;Zed&lt;/b&gt; for help' in page
    assert 'ask &lt;b&gt;zed&lt;/b&gt; for help' in client.get('/available_services').get_data(as_text=True)
    assert 'Zed' in client.get('/edit_service/echo-svc').get_data(as_text=True)   # the form is filled in again

    # Left out when saving again: the text is cleared, and the page shows none
    assert client.post('/api/update_service', json=body).status_code == 200
    assert 'class="service-details' not in client.get('/available_services/echo-svc').get_data(as_text=True)


def test_user_menu_and_my_services_actions(portal, service):
    client = portal.test_client()
    assert b'>Log in</a>' in client.get('/').data
    login(client, 'TestAuthor')
    page = client.get('/my_services').get_data(as_text=True)
    assert 'id="user-menu"' in page and 'Your service projects' in page and '>Log out</a>' in page
    assert '>FABnet<' in page
    assert 'href="/available_services/echo-svc">View</a>' in page
    assert 'href="/edit_service/echo-svc">Edit</a>' in page
    assert 'id="delete-modal"' in page and 'confirm(' not in page and 'alert(' not in page
    # Owners of a service project can still request more: from My Services and the user menu
    assert 'id="request-service-project-btn"' in page and 'Request another service project' in page
    assert 'id="request-service-project-link"' in page
    # The service page no longer repeats who is logged in
    assert 'Logged in as' not in client.get('/available_services/echo-svc').get_data(as_text=True)


def test_registration_steps_and_review_ticket(portal):
    """Registration asks location and interface questions and explains review."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    page = owner.get('/register_service').get_data(as_text=True)
    assert 'Register a FABRIC Service' in page
    assert '3. Where does it run?' in page
    assert 'name="hosting"' in page and 'name="fabric-auth"' in page
    assert 'id="review-note"' in page and 'Submit for review' in page
    assert 'id="svc-review-ticket"' not in page
    assert 'Need another one?' in page
    # An admin who owns no service project gets no form either: only how to request one
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        resp = admin.get('/register_service')
        page = resp.get_data(as_text=True)
        assert resp.status_code == 403 and 'You do not own any service project' in page
        assert portal.config['SERVICE_PROJECT_REQUEST_URL'] in page and 'id="svc-project"' not in page


# ── One service per service project ──

NODE_SERVICE = {'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 8080}],
                'widgets': [{'id': 'w1', 'type': 'button', 'label': 'x', 'endpoint': '/api/x', 'method': 'GET'}]}


@contextlib.contextmanager
def portal_config(portal, **values):
    original = {k: portal.config[k] for k in values}
    portal.config.update(values)
    try:
        yield
    finally:
        portal.config.update(original)


def test_several_services_per_project_by_default(portal, service):
    assert portal.config['ONE_SERVICE_PER_PROJECT'] is False
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    for name in ('second-in-project', 'third-in-project'):
        resp = owner.post('/api/register_service',
                          json=dict(NODE_SERVICE, service_name=name, access_project_ids=[CONSUMER_PROJECT]))
        assert resp.status_code == 201, resp.json
    # The form offers the project for a new service, not for updating the existing one
    page = owner.get('/register_service').get_data(as_text=True)
    assert 'window.USED_PROJECTS = {}' in page and 'a project can have several services' in page


def test_one_service_per_project(portal, service):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    # Registered before the rule: shares the project with echo-svc
    shared = dict(NODE_SERVICE, service_name='shared-before', access_project_ids=[CONSUMER_PROJECT])
    assert owner.post('/api/register_service', json=shared).status_code == 201

    with portal_config(portal, ONE_SERVICE_PER_PROJECT=True):
        # A new service under a project that has one is refused, for both locations
        resp = owner.post('/api/register_service',
                          json=dict(NODE_SERVICE, service_name='second-node', access_project_ids=[CONSUMER_PROJECT]))
        assert resp.status_code == 400 and 'already has a service' in resp.json['error'], resp.json
        resp = owner.post('/api/register_service', json={
            'service_name': 'second-public', 'hosting': 'public', 'web_interface': True,
            'link_url': 'https://example.org', 'access_project_ids': [CONSUMER_PROJECT]})
        assert resp.status_code == 400 and 'already has a service' in resp.json['error'], resp.json
        # Their only project has a service: the form still lists it, to update that
        # service (its edit page) instead of registering a new one
        resp = owner.get('/register_service')
        page = resp.get_data(as_text=True)
        assert resp.status_code == 200 and 'id="svc-project"' in page and 'id="update-instead"' in page
        used = json.loads(page.split('window.USED_PROJECTS = ', 1)[1].split(';', 1)[0])
        assert used[CONSUMER_PROJECT]['mine'] is True
        assert used[CONSUMER_PROJECT]['name'] in ('echo-svc', 'shared-before')
        assert portal.config['SERVICE_PROJECT_REQUEST_URL'] in page
        # Another owner of the project can update the service too, so is offered the same
        other = portal.test_client()
        with owning('TestTwoProjects', CONSUMER_PROJECT):
            login(other, 'TestTwoProjects')
            page = other.get('/register_service').get_data(as_text=True)
            used = json.loads(page.split('window.USED_PROJECTS = ', 1)[1].split(';', 1)[0])
            assert used[CONSUMER_PROJECT]['mine'] is True
        # A service that already shares its project keeps it when edited
        resp = owner.post('/api/update_service', json=dict(shared, description='still here'))
        assert resp.status_code == 200, resp.json
        assert f'window.USED_PROJECTS = {{"{CONSUMER_PROJECT}": ' in owner.get('/edit_service/shared-before').get_data(as_text=True)


# ── Security reviews filed on the FABRIC help desk ──

def test_public_web_review_is_filed_on_the_help_desk(portal, fabric_uis):
    """With a help desk account the portal files a public service review itself."""
    from models import Service
    jira = dict(JIRA_URL=fabric_uis, JIRA_USER=fabric_uis_standin.JIRA_USER,
                JIRA_API_TOKEN=fabric_uis_standin.JIRA_TOKEN)
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    filed = fabric_uis_standin.JIRA_REQUESTS
    with portal_config(portal, **jira):
        page = owner.get('/register_service').get_data(as_text=True)
        assert 'Submitting files the review on the FABRIC help desk for you' in page

        before = len(filed)
        resp = owner.post('/api/register_service', json={
            'service_name': 'filed-link', 'title': 'Filed Link', 'hosting': 'public',
            'web_interface': True, 'link_url': 'https://example.org/filed',
            'access_project_ids': [CONSUMER_PROJECT]})
        assert resp.status_code == 201, resp.json
        filed_service = resp.json
        assert filed_service['review_form_url'] is None
        assert filed_service['review_ticket'] == f'FSR-{100 + before + 1}'
        body = filed[-1]
        assert body['serviceDeskId'] == '2' and body['requestTypeId'] == '134'
        assert body['raiseOnBehalfOf'] == 'author@example.org'
        assert body['requestFieldValues']['summary'] == 'Security review: Filed Link'
        assert 'https://example.org/filed' in body['requestFieldValues']['description']
        assert filed_service['review_ticket'].encode() in owner.get(filed_service['url']).data

        admin = portal.test_client()
        with as_admin(portal, admin, 'TestOutsider'):
            assert filed_service['review_ticket'] in admin.get('/admin').get_data(as_text=True)
            approve_as(portal, admin, 'filed-link')
        with portal.app_context():
            assert Service.query.filter_by(name='filed-link').one().review_ticket == filed_service['review_ticket']

        # Not a help desk customer: filed by the portal's account instead
        fabric_uis_standin.JIRA_CUSTOMERS.discard('author@example.org')
        try:
            resp = owner.post('/api/register_service', json={
                'service_name': 'filed-without-customer', 'hosting': 'public', 'web_interface': True,
                'link_url': 'https://example.org/other', 'access_project_ids': [CONSUMER_PROJECT]})
            assert resp.status_code == 201
            assert 'raiseOnBehalfOf' not in filed[-1]
        finally:
            fabric_uis_standin.JIRA_CUSTOMERS.add('author@example.org')

    # Help desk unreachable: nothing is saved
    with portal_config(portal, **dict(jira, JIRA_URL=f'http://127.0.0.1:{_free_port()}')):
        with portal.app_context():
            count = Service.query.count()
        resp = owner.post('/api/register_service', json={
            'service_name': 'jira-down', 'hosting': 'public', 'web_interface': True,
            'link_url': 'https://example.org/down', 'access_project_ids': [CONSUMER_PROJECT]})
        assert resp.status_code == 502 and 'help desk' in resp.json['error']
        with portal.app_context():
            assert Service.query.count() == count


def test_fabnet_review_is_filed_with_node_and_endpoint(portal, fabric_uis):
    jira = dict(JIRA_URL=fabric_uis, JIRA_USER=fabric_uis_standin.JIRA_USER,
                JIRA_API_TOKEN=fabric_uis_standin.JIRA_TOKEN)
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    filed = fabric_uis_standin.JIRA_REQUESTS
    before = len(filed)
    with portal_config(portal, **jira):
        resp = owner.post('/api/register_service', json={
            'service_name': 'filed-fabnet', 'hosting': 'fabnet',
            'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'compute-1', 'ipv6': '::1', 'port': 8765}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'Measure',
                         'endpoint': '/api/measure', 'method': 'POST'}],
        })
    assert resp.status_code == 201 and len(filed) == before + 1
    description = filed[-1]['requestFieldValues']['description']
    assert 'Node compute-1: ::1 port 8765' in description
    assert 'Endpoint: POST /api/measure' in description
    assert 'Where it runs: On FABRIC nodes over FABnet' in description
    assert 'Own web interface' not in description and 'Address:' not in description


def test_one_service_per_project_holds_under_concurrent_registrations(portal, monkeypatch):
    """Two registrations at the same moment both pass the check; the database still
    lets only one of them have the project. Deleting the service frees it again."""
    from models import Service, ServiceProjectClaim, db
    import routes.registration as registration
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    with portal_config(portal, ONE_SERVICE_PER_PROJECT=True):
        with portal.app_context():
            ServiceProjectClaim.query.filter_by(project_id=CONSUMER_PROJECT).delete()
            db.session.commit()
        # The check sees no other service, as when both requests read before either saved
        monkeypatch.setattr(registration, '_service_using_project', lambda project, service=None: None)
        first = dict(NODE_SERVICE, service_name='race-first', access_project_ids=[CONSUMER_PROJECT])
        assert owner.post('/api/register_service', json=first).status_code == 201
        resp = owner.post('/api/register_service', json=dict(first, service_name='race-second'))
        assert resp.status_code == 409 and 'already has a service' in resp.json['error'], resp.json
        assert owner.get('/available_services/race-second').status_code == 404

        # Deleting the service hands the project back
        assert owner.delete('/api/services/race-first').status_code == 200
        with portal.app_context():
            assert ServiceProjectClaim.query.filter_by(project_id=CONSUMER_PROJECT).first() is None
            assert Service.query.filter_by(name='race-first').first() is None


def test_startup_gives_each_project_with_services_one_holder(portal):
    """Projects that already had services are held by the oldest one, at every start."""
    from app import _upgrade_database
    from models import Service, ServiceProjectClaim, db
    with portal.app_context():
        ServiceProjectClaim.query.delete()
        db.session.commit()
        _upgrade_database()
        oldest = (Service.query.filter_by(access_project_id=CONSUMER_PROJECT)
                  .order_by(Service.id).first())
        assert ServiceProjectClaim.query.filter_by(project_id=CONSUMER_PROJECT).one().service_id == oldest.id
        _upgrade_database()   # again: no change, no error
        assert ServiceProjectClaim.query.count() >= 1


def test_project_changes_at_the_same_moment_leave_one_claim(portal, monkeypatch):
    """Two edits moving the same service to different projects, both read before either
    saves (two database sessions): the service ends up holding one project, the last
    one saved, and the project it left is free again."""
    from sqlalchemy.orm import Session
    from models import Service, ServiceProjectClaim, db
    import routes.registration as registration
    from fabric_uis_standin import SECOND_SERVICE_PROJECT, RESEARCH_PROJECT
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    with portal_config(portal, ONE_SERVICE_PER_PROJECT=True):
        with portal.app_context():
            ServiceProjectClaim.query.delete()
            db.session.commit()
        monkeypatch.setattr(registration, '_service_using_project', lambda project, service=None: None)
        moving = dict(NODE_SERVICE, service_name='moving-svc', access_project_ids=[CONSUMER_PROJECT])
        assert owner.post('/api/register_service', json=moving).status_code == 201

        with portal.app_context():
            first, second = Session(db.engine), Session(db.engine)
            try:
                svc_a = first.query(Service).filter_by(name='moving-svc').one()
                svc_b = second.query(Service).filter_by(name='moving-svc').one()
                # What _set_project does in each request, both from the same starting point
                for svc, project in ((svc_a, SECOND_SERVICE_PROJECT), (svc_b, RESEARCH_PROJECT)):
                    svc.project_claim.project_id = project
                    svc.access_project_id = project
                first.commit()
                second.commit()
            finally:
                first.close()
                second.close()
            svc = Service.query.filter_by(name='moving-svc').one()
            claims = ServiceProjectClaim.query.filter_by(service_id=svc.id).all()
            assert [c.project_id for c in claims] == [svc.access_project_id] == [RESEARCH_PROJECT]
            for freed in (CONSUMER_PROJECT, SECOND_SERVICE_PROJECT):
                assert ServiceProjectClaim.query.filter_by(project_id=freed).first() is None


def test_stale_edit_saved_last_keeps_service_and_claim_together(portal, monkeypatch):
    """A request reads the service (project A); another moves it to B; the first loads
    the claim (now B) and also chooses B; a third moves it to C; the first saves last.
    Service and claim must end on the same project (B), leaving C free."""
    from flask import session as flask_session
    from sqlalchemy.orm import Session
    from models import Service, ServiceProjectClaim, db
    import routes.registration as registration
    from fabric_uis_standin import SECOND_SERVICE_PROJECT as B, RESEARCH_PROJECT as C
    A = CONSUMER_PROJECT
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    with portal_config(portal, ONE_SERVICE_PER_PROJECT=True):
        with portal.app_context():
            ServiceProjectClaim.query.delete()
            db.session.commit()
        monkeypatch.setattr(registration, '_service_using_project', lambda project, service=None: None)
        body = dict(NODE_SERVICE, service_name='stale-edit-svc', access_project_ids=[A])
        assert owner.post('/api/register_service', json=body).status_code == 201

        with portal.test_request_context():
            flask_session['portal_user'] = {'service_projects': []}
            sessions = []

            def load():
                sessions.append(Session(db.engine))
                return sessions[-1].query(Service).filter_by(name='stale-edit-svc').one()
            try:
                stale = load()                       # reads project A; claim not loaded yet
                other = load()
                registration._set_project(other, [B])
                sessions[1].commit()
                registration._set_project(stale, [B])   # loads the claim: already B
                third = load()
                registration._set_project(third, [C])
                sessions[2].commit()
                sessions[0].commit()                 # the stale request saves last
            finally:
                for s in sessions:
                    s.close()
            svc = Service.query.filter_by(name='stale-edit-svc').one()
            claims = ServiceProjectClaim.query.filter_by(service_id=svc.id).all()
            assert [c.project_id for c in claims] == [svc.access_project_id] == [B]
            assert ServiceProjectClaim.query.filter_by(project_id=C).first() is None


def test_stale_rejection_does_not_delete_a_service_added_meanwhile(portal, monkeypatch):
    """One admin rejects a request; another adds it between the rejection reading the
    request and deleting it. The service that is now listed must stay."""
    from models import Service, ServiceProjectClaim, db
    import routes.admin as admin_routes
    asked = 'stale-request'
    _legacy_web_request(portal, asked)
    with portal.app_context():
        request_id = Service.query.filter_by(name=asked).one().id
        db.session.add(ServiceProjectClaim(service_id=request_id, project_id='stale-claim-project'))
        db.session.commit()

    read_request = admin_routes._request_or_404

    def read_then_other_admin_adds_it(name):
        service = read_request(name)          # the rejection's read: still a request
        with db.engine.begin() as conn:       # the other admin, on another connection
            conn.execute(db.text("UPDATE services SET status = 'active', name = 'kept-link', "
                                 "link_url = 'https://example.org/kept' WHERE id = :id"), {'id': request_id})
        return service

    monkeypatch.setattr(admin_routes, '_request_or_404', read_then_other_admin_adds_it)
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        resp = admin.post(f'/admin/web_requests/{asked}/reject')
    assert resp.status_code == 409, resp.json
    with portal.app_context():
        assert Service.query.get(request_id).status == 'active'
        assert ServiceProjectClaim.query.filter_by(service_id=request_id).count() == 1


def test_a_rejected_web_service_can_be_approved_later(portal, service):
    """A rejection (say, a misclick) is not final: the admin page lists it with Approve."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    resp = owner.post('/api/register_service', json={
        'service_name': 'second-chance', 'hosting': 'public', 'web_interface': True,
        'link_url': 'https://example.org/second-chance',
        'access_project_ids': [CONSUMER_PROJECT]})
    assert resp.status_code == 201
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        rejected = admin.post('/admin/services/second-chance/review', json={'decision': 'reject'})
        assert rejected.status_code == 200 and rejected.json['status'] == 'rejected'
        page = admin.get('/admin').get_data(as_text=True)
        assert 'data-name="second-chance"' in page
        assert 'data-url="https://example.org/second-chance"' in page
        approve_as(portal, admin, 'second-chance')
    assert b'second-chance' in portal.test_client().get('/available_services').data


def test_admin_changes_a_web_address_after_review(portal, service):
    """Owners ask on the help desk; an admin then changes the address on the Admin page."""
    from models import Service
    owner = add_web_service(portal, 'readdressed', 'https://example.org/before')
    change = lambda client, **body: client.post('/admin/services/readdressed/link_url', json=dict(
        {'link_url': 'https://example.org/after', 'current_link_url': 'https://example.org/before'}, **body))
    assert change(owner).status_code == 403
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        assert 'data-bs-target="#change-url-' in admin.get('/admin').get_data(as_text=True)
        for bad in ('javascript:alert(1)', 'ftp://x', '', 'https://example.org/before'):
            assert change(admin, link_url=bad).status_code == 400, bad
        # The address shown was stale (someone changed it meanwhile): refused
        assert change(admin, current_link_url='https://example.org/old').status_code == 409
        assert change(admin, review_ticket='SR-9').json == {'ok': True}
        assert admin.post('/admin/services/echo-svc/link_url', json={
            'link_url': 'https://x.org', 'current_link_url': ''}).status_code == 404
    with portal.app_context():
        svc = Service.query.filter_by(name='readdressed').one()
        assert (svc.link_url, svc.review_ticket, svc.status) == ('https://example.org/after', 'SR-9', 'active')
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    assert b'href="https://example.org/after"' in consumer.get('/available_services/readdressed').data


# ── Security review fixes ──

def test_old_unchecked_service_update_is_gone(portal, service):
    """PUT /api/services/<name> wrote the project and node address without any checks."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    resp = owner.put('/api/services/echo-svc', json={'access_project_id': 'someone-elses-project',
                                                      'node_ipv6': '2001:db8::1', 'node_port': 1})
    assert resp.status_code == 405
    from models import Service
    with portal.app_context():
        svc = Service.query.filter_by(name='echo-svc').one()
        assert svc.access_project_id == CONSUMER_PROJECT and svc.node_ipv6 != '2001:db8::1'


def test_pasted_token_only_reaches_services_of_its_project(portal, service):
    """A token pasted on /token_test is made for one project: it must not be passed to a
    service of another project the user is also in."""
    from fabric_uis_standin import SECOND_SERVICE_PROJECT
    client = portal.test_client()
    login(client, 'TestTwoProjects', project=SECOND_SERVICE_PROJECT)
    assert b'Echo GET' in client.get('/available_services/echo-svc').data   # a member of its project
    resp = client.get('/available_services/echo-svc/proxy/w1')
    assert resp.status_code == 401 and 'another project' in resp.json['error']
    login(client, 'TestTwoProjects', project=CONSUMER_PROJECT)
    client.get('/available_services/echo-svc')
    # Passed on (whether the echo node answers depends on earlier tests)
    assert client.get('/available_services/echo-svc/proxy/w1').status_code != 401


def test_removed_member_loses_access_without_logging_out(portal, service, monkeypatch):
    """Memberships are read again before a token is passed on (here on every call):
    someone removed from the service project cannot keep calling its service."""
    client = portal.test_client()
    login(client, 'TestConsumer')
    client.get('/available_services/echo-svc')
    with portal_config(portal, MEMBERSHIP_REFRESH_SECONDS=0):
        assert client.get('/available_services/echo-svc/proxy/w1').status_code != 401   # passed on
        consumer = next(u for u in fabric_uis_standin.USERS if u['name'] == 'TestConsumer')
        monkeypatch.setitem(consumer, 'project_ids', [])
        resp = client.get('/available_services/echo-svc/proxy/w1')
        assert resp.status_code == 401 and 'not a member' in resp.json['error']
        with client.session_transaction() as s:
            assert s['portal_user']['service_projects'] == []


def test_pasted_token_for_any_allowed_project_of_an_older_service(portal, service):
    """A service from before the one-project rule may allow several projects: a pasted
    token for any of them that the user is in is passed on."""
    from fabric_uis_standin import SECOND_SERVICE_PROJECT
    from models import Service, db
    _register(portal, 'two-project-svc', 'GET', 8080)
    with portal.app_context():
        svc = Service.query.filter_by(name='two-project-svc').one()
        svc.access_project_id = CONSUMER_PROJECT
        svc.access_project_ids_json = json.dumps([CONSUMER_PROJECT, SECOND_SERVICE_PROJECT])
        db.session.commit()
    client = portal.test_client()
    login(client, 'TestTwoProjects', project=SECOND_SERVICE_PROJECT)
    client.get('/available_services/two-project-svc')
    assert client.get('/available_services/two-project-svc/proxy/w1').status_code != 401
    # A project the service does not allow is still refused
    from fabric_uis_standin import RESEARCH_PROJECT
    login(client, 'TestTwoProjects', project=RESEARCH_PROJECT)
    client.get('/available_services/two-project-svc')
    resp = client.get('/available_services/two-project-svc/proxy/w1')
    assert resp.status_code == 401 and 'another project' in resp.json['error']


# ── Admins from FABRIC roles ──

def test_facility_operator_is_admin(portal, fabric_uis):
    from models import User
    operator = next(u for u in fabric_uis_standin.USERS if u['name'] == 'TestOperator')
    client = portal.test_client()
    login(client, 'TestOperator')
    assert client.get('/admin').status_code == 200
    with portal.app_context():
        row = User.query.filter_by(fabric_uuid=operator['uuid']).first()
        assert (row.role, row.admin_from_fabric) == ('admin', True)

    # No longer a facility operator: no longer an admin at the next login
    operator['fabric_roles'] = []
    try:
        login(client, 'TestOperator')
        assert client.get('/admin').status_code == 403
        with portal.app_context():
            row = User.query.filter_by(fabric_uuid=operator['uuid']).first()
            assert (row.role, row.admin_from_fabric) == ('user', False)
    finally:
        operator['fabric_roles'] = ['facility-operators']


def test_seed_admin_keeps_admin_after_fabric_role_is_gone(portal):
    from models import User
    operator = next(u for u in fabric_uis_standin.USERS if u['name'] == 'TestOperator')
    client = portal.test_client()
    login(client, 'TestOperator')   # admin from FABRIC
    result = portal.test_cli_runner().invoke(args=['seed-admin', operator['uuid']])
    assert result.exit_code == 0, result.output
    operator['fabric_roles'] = []
    try:
        login(client, 'TestOperator')
        assert client.get('/admin').status_code == 200
    finally:
        operator['fabric_roles'] = ['facility-operators']
        with portal.app_context():
            from models import db
            row = User.query.filter_by(fabric_uuid=operator['uuid']).first()
            row.role, row.admin_from_fabric = 'user', False
            db.session.commit()


def test_hand_made_admin_stays_admin_without_fabric_role(portal):
    client = portal.test_client()
    with as_admin(portal, client, 'TestOutsider'):
        login(client, 'TestOutsider')   # logs in again: not a facility operator
        assert client.get('/admin').status_code == 200


def test_operator_role_can_be_turned_off(portal, monkeypatch):
    monkeypatch.setitem(portal.config, 'ADMIN_FABRIC_ROLES', set())
    client = portal.test_client()
    login(client, 'TestOperator')
    assert client.get('/admin').status_code == 403


# ── Retiring a service (admins only) ──

def _retire_payload(port):
    return {
        'service_name': 'retire-svc', 'description': 'to be retired',
        'access_project_ids': [CONSUMER_PROJECT],
        'nodes': [{'name': 'n1', 'ipv6': '::1', 'port': port}],
        'widgets': [{'id': 'w1', 'type': 'form', 'label': 'Echo GET', 'endpoint': '/api/echo',
                     'method': 'GET', 'input_fields': []}],
    }


def test_admin_retires_and_restores_a_service(portal, service, node):
    from models import Service, UsageLog
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    assert owner.post('/api/register_service', json=_retire_payload(node['port'])).status_code == 201
    approve(portal, 'retire-svc')

    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    assert b'Echo GET' in consumer.get('/available_services/retire-svc').data
    assert consumer.get('/available_services/retire-svc/proxy/w1').status_code == 200

    # Owners cannot retire their own service, nor can other users
    assert owner.post('/admin/services/retire-svc/retire').status_code == 403
    assert consumer.post('/admin/services/retire-svc/retire').status_code == 403

    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        resp = admin.post('/admin/services/retire-svc/retire')
        assert resp.status_code == 200 and resp.json['status'] == 'retired'
        assert admin.post('/admin/services/retire-svc/retire').status_code == 409
        assert b'Restore' in admin.get('/admin').data

        # Not listed, not open to users, widgets cannot be called (even with access granted before)
        assert b'retire-svc' not in consumer.get('/available_services').data
        assert consumer.get('/available_services/retire-svc').status_code == 404
        assert consumer.get('/available_services/retire-svc/proxy/w1').status_code == 403

        # The owner sees it as retired, cannot delete it, and editing it keeps it retired
        assert b'Retired' in owner.get('/my_services').data
        assert b'retired by an admin' in owner.get('/available_services/retire-svc').data
        assert owner.delete('/api/services/retire-svc').status_code == 403
        # ...and cannot change it: moving it to another project would free its project
        assert owner.get('/edit_service/retire-svc').status_code == 302
        edit = dict(_retire_payload(node['port']), description='edited', auth_mode='fabric_token',
                    access_project_ids=[])
        resp = owner.post('/api/update_service', json=edit)
        assert resp.status_code == 403 and 'retired' in resp.json['error']
        with portal.app_context():
            svc = Service.query.filter_by(name='retire-svc').first()
            assert (svc.status, svc.description) == ('retired', 'to be retired')
            assert svc.project_claim is None or svc.project_claim.project_id == CONSUMER_PROJECT
            assert UsageLog.query.filter_by(service_id=svc.id).count() >= 1   # kept

        resp = admin.post('/admin/services/retire-svc/restore')
        assert resp.status_code == 200 and resp.json['status'] == 'active'
        assert admin.post('/admin/services/retire-svc/restore').status_code == 409

    assert b'retire-svc' in consumer.get('/available_services').data
    assert consumer.get('/available_services/retire-svc/proxy/w1').status_code == 200
    assert owner.delete('/api/services/retire-svc').status_code == 200


def test_old_users_table_is_upgraded(tmp_path):
    import sqlite3
    db_file = tmp_path / 'old_users.db'
    conn = sqlite3.connect(db_file)
    conn.execute("""CREATE TABLE users (id INTEGER PRIMARY KEY, fabric_uuid VARCHAR NOT NULL UNIQUE,
        username VARCHAR NOT NULL, email VARCHAR, role VARCHAR NOT NULL, is_active BOOLEAN NOT NULL,
        created_at DATETIME, last_login_at DATETIME)""")
    conn.execute("INSERT INTO users (fabric_uuid, username, role, is_active) VALUES ('u', 'Old', 'admin', 1)")
    conn.commit()
    conn.close()
    env = dict(os.environ, PORTAL_ENV_FILE='/nonexistent', PORTAL_SECRET_KEY='k',
               PORTAL_DATABASE_URI=f'sqlite:///{db_file}')
    subprocess.run([sys.executable, '-c', 'import app'], cwd=os.path.join(ROOT, 'portal'),
                   env=env, check=True, capture_output=True)
    conn = sqlite3.connect(db_file)
    # A hand-made admin from before stays one, and is not taken for a facility operator
    assert conn.execute("SELECT role, admin_from_fabric FROM users").fetchone() == ('admin', 0)


def test_retirement_during_an_edit_is_not_undone(portal, node, monkeypatch):
    """An owner edits a web service read while it was still waiting for approval; meanwhile
    an admin approves and retires it. Switching it to a node service must not list it again."""
    import routes.registration as registration
    from datetime import datetime as real_datetime
    from models import Service, User, db
    owner = portal.test_client()
    login(owner, 'TestAuthor')   # creates the author's user row
    with portal.app_context():
        author_id = User.query.filter_by(fabric_uuid=USER_IDS['TestAuthor']).first().id
        db.session.add(Service(name='stale-edit', owner_id=author_id, auth_mode='link',
                               link_url='https://example.org/', status='pending', canvas_json='[]'))
        db.session.commit()

    class RetiredMeanwhile:
        """The admin's retirement lands just after the edit read the service."""
        @staticmethod
        def utcnow():
            with db.engine.begin() as conn:
                conn.execute(db.text("UPDATE services SET status = 'retired' WHERE name = 'stale-edit'"))
            return real_datetime.utcnow()

    monkeypatch.setattr(registration, 'datetime', RetiredMeanwhile)
    edit = dict(_retire_payload(node['port']), service_name='stale-edit', auth_mode='fabric_token')
    resp = owner.post('/api/update_service', json=edit)
    assert resp.status_code == 403 and 'retired' in resp.json['error']
    with portal.app_context():
        svc = Service.query.filter_by(name='stale-edit').first()
        assert (svc.status, svc.auth_mode) == ('retired', 'link')
        db.session.delete(svc)
        db.session.commit()


def test_changing_an_endpoint_needs_review_again(portal, service, node):
    """The review covers the endpoints the portal calls: a new endpoint or method on an
    approved service sends it back to review; a new label does not."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    widget = {'id': 'w1', 'type': 'button', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET'}
    body = {'service_name': 'endpoint-review', 'hosting': 'fabnet',
            'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}], 'widgets': [widget]}
    assert owner.post('/api/register_service', json=body).status_code == 201
    approve(portal, 'endpoint-review')
    resp = owner.post('/api/update_service', json=dict(body, widgets=[dict(widget, label='Echo it')]))
    assert resp.json['status'] == 'active' and resp.json['review_needed'] is False
    for change in ({'endpoint': '/api/other'}, {'method': 'POST'}):
        approve(portal, 'endpoint-review') if resp.json['status'] == 'pending' else None
        resp = owner.post('/api/update_service', json=dict(body, widgets=[dict(widget, **change)]))
        assert resp.status_code == 409 and resp.json['confirm_review'] is True, change
        resp = owner.post('/api/update_service', json=dict(body, widgets=[dict(widget, **change)],
                                                           confirm_review=True))
        assert resp.json['status'] == 'pending' and resp.json['review_needed'] is True, change


def test_approve_rejects_stale_widgets(portal, service, node):
    """An admin's approval names the widgets they were shown: an endpoint changed while
    the service waits is not approved with it."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    widget = {'id': 'w1', 'type': 'button', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET'}
    body = {'service_name': 'stale-widgets', 'hosting': 'fabnet',
            'access_project_ids': [CONSUMER_PROJECT],
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}], 'widgets': [widget]}
    assert owner.post('/api/register_service', json=body).status_code == 201
    shown = _review_payload(portal, 'stale-widgets')
    resp = owner.post('/api/update_service', json=dict(body, widgets=[dict(widget, endpoint='/api/other')]))
    assert resp.status_code == 200 and resp.json['status'] == 'pending'
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        assert admin.post('/admin/services/stale-widgets/review', json=shown).status_code == 409
        approve_as(portal, admin, 'stale-widgets')


def test_service_project_requests_use_form_135_with_the_users_uuid(portal, service):
    """Every "Request a service project" link opens help desk request type 135, and
    shows the user's FABRIC UUID with a Copy button for its Project Lead UUID question
    (a JSM Form question, which a link cannot fill in). Form 41 is not linked."""
    form = portal.config['SERVICE_PROJECT_REQUEST_URL']
    assert form.endswith('/create/135')
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    uuid = USER_IDS['TestAuthor']
    for path in ('/register_service', '/my_services', '/available_services'):
        page = owner.get(path).get_data(as_text=True)
        assert 'id="request-service-project-link"' in page and f'href="{form}"' in page, path
        assert 'id="request-service-project-uuid"' in page, path
        assert f'<code class="user-select-all">{uuid}</code>' in page and f'data-copy="{uuid}"' in page, path
        assert '/create/41' not in page, path
    page = owner.get('/register_service').get_data(as_text=True)
    assert 'Need another one?' in page
    page = owner.get('/my_services').get_data(as_text=True)
    assert 'id="request-service-project-btn"' in page
    # Someone who owns no service project gets the same link and their own UUID
    outsider = portal.test_client()
    login(outsider, 'TestOutsider')
    page = outsider.get('/register_service').get_data(as_text=True)
    assert 'You do not own any service project' in page and f'href="{form}"' in page
    assert f'data-copy="{USER_IDS["TestOutsider"]}"' in page and f'data-copy="{uuid}"' not in page


def test_review_link_field_id_comes_from_settings(portal, service):
    from urllib.parse import parse_qs, urlparse
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    with portal_config(portal, JIRA_PROJECT_UUID_FIELD='customfield_99999',
                       JIRA_PROJECT_NAME_FIELD='customfield_99998'):
        resp = owner.post('/api/register_service', json={
            'service_name': 'field-from-settings', 'hosting': 'public', 'web_interface': True,
            'link_url': 'https://example.org/settings', 'access_project_ids': [CONSUMER_PROJECT]})
        assert resp.status_code == 201, resp.json
        assert parse_qs(urlparse(resp.json['review_form_url']).query) == {
            'customfield_99999': [CONSUMER_PROJECT], 'customfield_99998': ['Service - Echo']}
    with portal_config(portal, JIRA_PROJECT_NAME_FIELD=''):
        page = owner.get('/register_service/success/field-from-settings').get_data(as_text=True)
        assert '?customfield_10058=' in page and 'customfield_10059' not in page
    with portal_config(portal, JIRA_PROJECT_UUID_FIELD='', JIRA_PROJECT_NAME_FIELD=''):
        page = owner.get('/register_service/success/field-from-settings').get_data(as_text=True)
        # No field ID: the plain form, and the UUID still shown to copy
        assert f'href="{portal.config["WEB_SERVICE_REVIEW_URL"]}"' in page
        assert f'data-copy="{CONSUMER_PROJECT}"' in page


def test_review_text_says_whether_the_service_is_new_or_updated(portal, service):
    """Form 134 asks whether a review is of a new service or an update of one: the
    review text answers it. An edit that sends a service back to review is an update."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    reg = {'service_name': 'new-or-update', 'hosting': 'public', 'web_interface': True,
           'link_url': 'https://example.org/first', 'access_project_ids': [CONSUMER_PROJECT]}
    assert owner.post('/api/register_service', json=reg).status_code == 201
    page = owner.get('/register_service/success/new-or-update').get_data(as_text=True)
    assert 'Security review: ' in page and 'This request is for: Review of a new service' in page
    assert 'Choose "Review of a new service"' in page and 'id="open-review-form"' not in page
    resp = owner.post('/api/update_service', json=dict(reg, link_url='https://example.org/moved'))
    assert resp.status_code == 200, resp.json
    page = owner.get('/my_services').get_data(as_text=True)
    assert 'This request is for: Update of an existing service' in page
    assert 'Security review (update): ' in page and 'https://example.org/moved' in page
    # No tab was opened for an edit: its page offers the form and the choice to make
    page = owner.get('/register_service/success/new-or-update').get_data(as_text=True)
    assert 'id="open-review-form"' in page and 'choose "Update of an existing' in page


# ── Hardening of the registration form ──

@contextlib.contextmanager
def owning(user_name, project):
    """`user_name` owns `project` on FABRIC for the duration (read at their next login)."""
    user = next(u for u in fabric_uis_standin.USERS if u['name'] == user_name)
    before = {k: list(user.get(k, [])) for k in ('owns', 'project_ids')}
    user['owns'] = before['owns'] + [project]
    user['project_ids'] = list(dict.fromkeys(before['project_ids'] + [project]))
    try:
        yield
    finally:
        user['owns'], user['project_ids'] = before['owns'], before['project_ids']


def _fabnet_body(name, node, **extra):
    return dict({'service_name': name, 'hosting': 'fabnet', 'access_project_ids': [CONSUMER_PROJECT],
                 'nodes': [{'name': 'n', 'ipv6': '::1', 'port': node['port']}],
                 'widgets': [{'id': 'w1', 'type': 'form', 'label': 'Echo', 'endpoint': '/api/echo',
                              'method': 'GET'}]}, **extra)


def test_every_owner_of_the_project_manages_its_service(portal, service, node):
    """A service is run by the owners of its service project, not only by the one who
    registered it: each of them sees it under My Services and can edit and delete it.
    An owner of another project cannot, and does not see its review page either."""
    from models import Service, db
    author = portal.test_client()
    login(author, 'TestAuthor')
    body = _fabnet_body('shared-svc', node, description='first')
    assert author.post('/api/register_service', json=body).status_code == 201

    other = portal.test_client()
    with owning('TestTwoProjects', fabric_uis_standin.SECOND_SERVICE_PROJECT):
        login(other, 'TestTwoProjects')    # owns another service project, is a member of this one
        assert other.get('/register_service/success/shared-svc').status_code == 404
        assert other.get('/available_services/shared-svc').status_code == 404
        assert other.get('/edit_service/shared-svc').status_code == 302
        assert other.post('/api/update_service', json=dict(body, description='x')).status_code == 403
        assert other.delete('/api/services/shared-svc').status_code == 403
        assert b'shared-svc' not in other.get('/my_services').data

    with owning('TestTwoProjects', CONSUMER_PROJECT):
        login(other, 'TestTwoProjects')    # now a co-owner of the service's project
        assert b'shared-svc' in other.get('/my_services').data
        assert other.get('/register_service/success/shared-svc').status_code == 200
        assert other.get('/available_services/shared-svc').status_code == 200
        assert other.get('/edit_service/shared-svc').status_code == 200
        resp = other.post('/api/update_service', json=dict(body, description='second'))
        assert resp.status_code == 200, resp.json
        with portal.app_context():
            assert Service.query.filter_by(name='shared-svc').one().description == 'second'
        assert other.delete('/api/services/shared-svc').status_code == 200
    with portal.app_context():
        assert Service.query.filter_by(name='shared-svc').first() is None


def test_unreviewed_nodes_are_not_health_checked(portal, service, node):
    """The gateway is not sent to an address nobody reviewed: a service waiting for its
    review has no Active/Inactive status, and its nodes are not called."""
    from models import Service, db
    import health
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    assert owner.post('/api/register_service', json=_fabnet_body('unreviewed', node)).status_code == 201
    with portal.app_context():
        pending = Service.query.filter_by(name='unreviewed').one()
        assert health.service_nodes(pending) == []
        assert health.statuses(portal, [pending]) == {pending.id: None}
    approve(portal, 'unreviewed')
    with portal.app_context():
        listed = Service.query.filter_by(name='unreviewed').one()
        assert health.service_nodes(listed) == [('::1', node['port'])]
        db.session.delete(listed)
        db.session.commit()


@pytest.mark.parametrize('change, field', [
    ({'icon_color': 'red; background: url(https://example.org/x)'}, None),
    ({'description': 'x' * 601}, 'description'),
    ({'description': 'two\nlines'}, 'description'),
    ({'description': {'a': 1}}, 'description'),
    ({'widgets': ['w1']}, 'widget'),
    ({'widgets': 'w1'}, 'widget'),
    ({'widgets': [{'id': 'w1', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET',
                   'input_fields': [{'name': 'start-time'}]}]}, 'widget'),
    ({'widgets': [{'id': 'w1', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET',
                   'input_fields': [{'name': 'x = __import__("os")'}]}]}, 'widget'),
    ({'widgets': [{'id': 'w1', 'label': 'Echo', 'endpoint': '/api/echo', 'method': 'GET',
                   'output_fields': [{'key': 'a"b'}]}]}, 'widget'),
    ({'widgets': [{'id': 'w1', 'label': '', 'endpoint': '/api/echo', 'method': 'GET'}]}, 'label'),
    ({'widgets': [{'id': 'w1', 'label': 'Echo', 'endpoint': 'api/echo', 'method': 'GET'}]}, 'endpoint'),
    ({'nodes': ['::1']}, 'nodes'),
    ({'nodes': [{'name': f'n{i}', 'ipv6': '::1', 'port': 8000 + i} for i in range(11)]}, 'nodes'),
    ({'nodes': [{'name': 'n', 'ipv6': '8.8.8.8', 'port': 80}]}, 'node:0:address'),
    ({'nodes': [{'name': 'n', 'ipv6': '::1', 'port': 70000}]}, 'node:0:port'),
])
def test_registration_refuses_malformed_input(portal, node, change, field):
    """What the form sends is checked again by the portal, and a problem names its field."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    resp = owner.post('/api/register_service', json=_fabnet_body('malformed', node, **change))
    assert resp.status_code == 400, resp.json
    assert resp.json['field'] == field and resp.json['error']


def test_website_address_must_be_https(portal):
    """Users sign in with FABRIC on a service's website: it is not listed over plain HTTP."""
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    portal.config['PUBLIC_SERVICE_ALLOW_PRIVATE'], before = False, portal.config['PUBLIC_SERVICE_ALLOW_PRIVATE']
    try:
        resp = owner.post('/api/register_service', json={
            'service_name': 'plain-http', 'title': 'Plain', 'hosting': 'public', 'web_interface': True,
            'link_url': 'http://example.org', 'access_project_ids': [CONSUMER_PROJECT]})
    finally:
        portal.config['PUBLIC_SERVICE_ALLOW_PRIVATE'] = before
    assert resp.status_code == 400 and resp.json['field'] == 'link_url' and 'https://' in resp.json['error']


def test_page_address_availability(portal, service):
    owner = portal.test_client()
    assert owner.get('/api/service_name_available?name=echo-svc').status_code == 401
    login(owner, 'TestAuthor')
    for name, free in (('echo-svc', False), ('admin', False), ('No Good', False), ('brand-new-name', True)):
        assert owner.get('/api/service_name_available', query_string={'name': name}).json == {'available': free}


def test_generated_code_compiles_with_odd_labels(portal):
    """Text the owner typed cannot end a docstring or comment of the generated app, and
    the token check on its own shares the app's token functions."""
    from template_generator import generate_flask_template, generate_auth_snippet
    widgets = [{'id': 'w1', 'label': 'Say """hi""" \\', 'endpoint': '/api/x', 'method': 'POST',
                'input_fields': [{'name': 'start_time'}],
                'output_fields': [{'key': 'latency_ms', 'label': 'a\nb = 1'}]}]
    app = generate_flask_template(widgets, 8080, allowed_projects=[CONSUMER_PROJECT])
    check = generate_auth_snippet([CONSUMER_PROJECT, "x'}; import os  #"])
    compile(app, 'app.py', 'exec')
    compile(check, 'fabric_auth.py', 'exec')
    assert 'slice VM' in app and 'anyone on FABnet' in app
    assert 'b = 1' not in [line.strip() for line in app.splitlines()]
    for code in (app, check):
        assert 'def check_fabric_token(' in code and 'def fabric_user(' in code and 'import requests' not in code and '__' not in code.replace(
            '__name__', '').replace('__main__', '').replace('__import__', '')
    assert 'public address' in check and repr("x'}; import os  #") in check   # a project is only ever a string


def test_generated_app_survives_any_field_name():
    """A field may be named like a Python keyword or like something the app uses
    (class, from, request, user, print), and services saved before names were checked
    may hold anything: the generated file compiles and reads the parameter by its name."""
    from template_generator import generate_flask_template
    names = ['class', 'from', 'match', 'request', 'user', 'print', 'jsonify', 'start-time',
             '9lives', 'x"); import os  #', 'start_time', 'start time', '__import__', '_']
    for method in ('GET', 'POST'):
        code = generate_flask_template(
            [{'id': 'w1', 'label': 'L', 'endpoint': '/api/x', 'method': method,
              'input_fields': [{'name': n} for n in names],
              'output_fields': [{'key': 'a"b\\'}, {'key': 'class'}]}], 8080)
        compile(code, 'app.py', 'exec')
        body = code[code.index("@app.route('/api/x'"):]
        assigned = re.findall(r'^    (\w+) = ', body, re.M)
        assert len(set(assigned)) == len(assigned) == len(names) + 1   # the fields, and user = caller()
        assert not {'class', 'request', 'jsonify', 'print', '__import__'} & set(assigned[:-1])
        assert '.get("class")' in body and '.get("start-time")' in body and 'import os' not in assigned
        assert body.count('import os') == 1   # only inside a string literal


def test_node_stops_accepting_a_withdrawn_signing_key(fabric_uis, monkeypatch):
    """The Credential Manager's keys are read again when the kept set is an hour old:
    a token signed with a key it no longer publishes is then refused."""
    import importlib.util, jwt as pyjwt
    monkeypatch.setenv('FABRIC_CREDMGR_URL', fabric_uis)
    monkeypatch.setenv('ALLOWED_PROJECTS', CONSUMER_PROJECT)
    spec = importlib.util.spec_from_file_location('example_app_keys', EXAMPLE_APP)
    node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node)
    token = make_token(CONSUMER, project=CONSUMER_PROJECT)
    assert node.fabric_user(token)['uuid'] == CONSUMER
    from cryptography.hazmat.primitives.asymmetric import rsa
    monkeypatch.setattr(fabric_uis_standin, '_KEY', rsa.generate_private_key(public_exponent=65537, key_size=2048))
    assert node.fabric_user(token)['uuid'] == CONSUMER       # within the hour: the kept keys
    node._keys.jwk_set_cache.jwk_set_with_timestamp.timestamp -= 3601
    assert node.fabric_user(token) is None                    # read again: the key is gone
    assert node.fabric_user(make_token(CONSUMER, project=CONSUMER_PROJECT))['uuid'] == CONSUMER


@pytest.mark.parametrize('pinned, accepted', [
    ({}, True),
    ({'FABRIC_TOKEN_ISSUER': fabric_uis_standin.ISSUER, 'FABRIC_TOKEN_AUDIENCE': fabric_uis_standin.AUDIENCE}, True),
    ({'FABRIC_TOKEN_ISSUER': 'https://elsewhere.example'}, False),
    ({'FABRIC_TOKEN_AUDIENCE': 'cilogon:/client_id/another'}, False),
])
def test_node_can_also_require_the_tokens_issuer_and_audience(fabric_uis, monkeypatch, pinned, accepted):
    """The signature proves a token is FABRIC's. A node can also be told the issuer and
    audience its deployment's tokens carry, and then refuses any other."""
    import importlib.util
    monkeypatch.setenv('FABRIC_CREDMGR_URL', fabric_uis)
    monkeypatch.setenv('ALLOWED_PROJECTS', CONSUMER_PROJECT)
    for name in ('FABRIC_TOKEN_ISSUER', 'FABRIC_TOKEN_AUDIENCE'):
        monkeypatch.delenv(name, raising=False)
    for name, value in pinned.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location('example_app_pinned', EXAMPLE_APP)
    node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node)
    user, refused = node.check_fabric_token(f'Bearer {make_token(CONSUMER, project=CONSUMER_PROJECT)}')
    assert (user is not None) is accepted and (refused is None) is accepted
    if not accepted:
        assert refused[0] == 401


# ── Catalog: tags and the FABRIC badge ──

def _tagged_payload(name, port, tags):
    return {'service_name': name, 'hosting': 'fabnet', 'access_project_ids': [CONSUMER_PROJECT],
            'description': f'{name} service', 'tags': tags,
            'nodes': [{'name': 'n', 'ipv6': '::1', 'port': port}],
            'widgets': [{'id': 'w1', 'type': 'button', 'label': 'Echo',
                         'endpoint': '/api/echo', 'method': 'GET'}]}


def test_owner_tags_a_service_without_a_new_review(portal, service, node):
    from models import Service
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = _tagged_payload('tagged-svc', node['port'], ['LLM', ' Data  Science ', 'llm'])
    assert owner.post('/api/register_service', json=body).status_code == 201
    with portal.app_context():
        assert Service.query.filter_by(name='tagged-svc').one().tags == ['llm', 'data science']
    approve(portal, 'tagged-svc')

    # Changing tags is not a change of what was reviewed
    resp = owner.post('/api/update_service', json=dict(body, tags=['monitoring']))
    assert resp.status_code == 200 and resp.json['review_needed'] is False, resp.json
    # An older client that sends no tags keeps them
    resp = owner.post('/api/update_service', json={k: v for k, v in body.items() if k != 'tags'})
    assert resp.status_code == 200
    with portal.app_context():
        assert Service.query.filter_by(name='tagged-svc').one().tags == ['monitoring']
    # The edit form shows them, and suggests tags of listed services
    page = owner.get('/edit_service/tagged-svc').get_data(as_text=True)
    assert '"tags": ["monitoring"]' in page and 'window.KNOWN_TAGS = [' in page


@pytest.mark.parametrize('tags, error', [
    (['ok'] * 1 + [f't{i}' for i in range(6)], 'at most 6 tags'),
    (['x' * 25], 'is not a tag'),
    (['<script>'], 'is not a tag'),
    (['Official'], 'cannot be used as a tag'),
    (['fabric-hosted'], 'cannot be used as a tag'),
    ('llm', 'list of words'),
])
def test_bad_tags_are_refused(portal, node, tags, error):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    resp = owner.post('/api/register_service', json=_tagged_payload('bad-tags', node['port'], tags))
    assert resp.status_code == 400 and error in resp.json['error'] and resp.json.get('field') == 'tags', resp.json


def test_catalog_filters_by_tag_and_lists_fabric_services_first(portal, service, node):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    for name, tags in (('catalog-a', ['catalog-x', 'shared-tag']), ('catalog-b', ['shared-tag'])):
        assert owner.post('/api/register_service', json=_tagged_payload(name, node['port'], tags)).status_code == 201
        approve(portal, name)

    # Only admins mark a service as hosted by FABRIC
    assert owner.post('/admin/services/catalog-a/fabric_hosted', json={'fabric_hosted': True}).status_code == 403
    admin = portal.test_client()
    with as_admin(portal, admin, 'TestOutsider'):
        assert admin.post('/admin/services/catalog-a/fabric_hosted', json={'fabric_hosted': 'yes'}).status_code == 400
        resp = admin.post('/admin/services/catalog-a/fabric_hosted', json={'fabric_hosted': True})
        assert resp.status_code == 200 and resp.json['fabric_hosted'] is True
        assert 'Unmark FABRIC-hosted' in admin.get('/admin').get_data(as_text=True)

    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    page = consumer.get('/available_services').get_data(as_text=True)
    # The FABRIC switch, the FABRIC ribbon, and catalog-a (FABRIC's) before newer catalog-b
    assert 'id="f-fabric"' in page and 'service-card-ribbon' in page
    assert page.index('href="/available_services/catalog-a"') < page.index('href="/available_services/catalog-b"')
    assert 'data-fabric="yes"' in page and 'data-tag="catalog-x"' in page

    with as_admin(portal, admin, 'TestOutsider'):
        assert admin.post('/admin/services/catalog-a/fabric_hosted', json={'fabric_hosted': False}).status_code == 200
    page = consumer.get('/available_services').get_data(as_text=True)
    assert page.index('href="/available_services/catalog-b"') < page.index('href="/available_services/catalog-a"')


def _png_data_url(size=(1600, 900), mode='RGB', color=(30, 120, 200)):
    import base64, io
    from PIL import Image
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, 'PNG')
    return 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()


def test_card_picture_is_checked_resized_and_served(portal, service, node):
    import io
    from PIL import Image
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = _tagged_payload('picture-svc', node['port'], [])
    body['image'] = _png_data_url()
    assert owner.post('/api/register_service', json=body).status_code == 201

    # Waiting for review: only its owners (and admins) see the picture
    consumer = portal.test_client()
    login(consumer, 'TestConsumer')
    assert consumer.get('/available_services/picture-svc/image').status_code == 404
    resp = owner.get('/available_services/picture-svc/image')
    assert resp.status_code == 200 and resp.mimetype == 'image/webp'
    assert resp.headers['Cache-Control'].startswith('private')
    with Image.open(io.BytesIO(resp.data)) as img:
        assert img.format == 'WEBP' and img.size == (1280, 720)
    approve(portal, 'picture-svc')

    # Listed: on its card, under an address that names this picture
    page = consumer.get('/available_services').get_data(as_text=True)
    url = re.search(r'<img src="(/available_services/picture-svc/image\?v=[0-9a-f]{12})"', page).group(1)
    resp = consumer.get(url)
    assert resp.status_code == 200 and 'immutable' in resp.headers['Cache-Control']
    assert consumer.get(url, headers={'If-None-Match': resp.headers['ETag']}).status_code == 304

    # Edits without "image" keep it and need no review; null removes it
    rest = {k: v for k, v in body.items() if k != 'image'}
    resp = owner.post('/api/update_service', json=dict(rest, description='new text'))
    assert resp.status_code == 200 and resp.json['review_needed'] is False
    assert consumer.get(url).status_code == 200
    assert f'"image_url": "{url}"' in owner.get('/edit_service/picture-svc').get_data(as_text=True)
    resp = owner.post('/api/update_service', json=dict(rest, image=None))
    assert resp.status_code == 200 and resp.json['review_needed'] is False
    assert consumer.get('/available_services/picture-svc/image').status_code == 404
    assert 'picture-svc/image' not in consumer.get('/available_services').get_data(as_text=True)


@pytest.mark.parametrize('image, error', [
    ('data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=', 'PNG, JPEG, WebP or GIF'),
    ('data:image/png;base64,bm90IGFuIGltYWdl', 'could not be read'),
    ('https://example.org/logo.png', 'PNG, JPEG, WebP or GIF'),
    ('data:image/png;base64,' + 'A' * 900_000, 'too large'),
])
def test_bad_card_pictures_are_refused(portal, node, image, error):
    owner = portal.test_client()
    login(owner, 'TestAuthor')
    body = dict(_tagged_payload('bad-picture', node['port'], []), image=image)
    resp = owner.post('/api/register_service', json=body)
    assert resp.status_code == 400 and error in resp.json['error'] and resp.json.get('field') == 'image', resp.json


def test_transparent_card_picture_keeps_its_transparency():
    import io, sys
    sys.path.insert(0, PORTAL_DIR)
    import service_images
    from PIL import Image
    data, digest = service_images.from_data_url(_png_data_url((200, 100), 'RGBA', (0, 0, 0, 0)))
    with Image.open(io.BytesIO(data)) as img:
        assert img.mode == 'RGBA' and img.getpixel((0, 0))[3] == 0 and len(digest) == 12
