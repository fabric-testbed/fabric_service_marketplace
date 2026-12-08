"""
Widget calls to a public service: one at a public address (IP or DNS name) that has
no web interface of its own, so users call it from its page here through the Flask
app its owner runs. The portal calls it directly (no gateway: it is not on FABnet),
at the base address an admin approved in its security review.

The user's FABRIC service token goes with every call, so only HTTPS addresses are
accepted, and only addresses on the public internet: the portal must never be made
to call its own network. Each call resolves the name again, refuses it if any of
its addresses is not public, and then connects to one of the addresses it checked
(not to the name, which could resolve differently a moment later); the certificate
is still checked against the name. Redirects are not followed.
"""
import ipaddress
import socket
from urllib.parse import urlparse

import requests as http_requests
from flask import current_app
from requests.adapters import HTTPAdapter


class PublicServiceError(Exception):
    pass


def _fabnet_networks():
    return [ipaddress.ip_network(v.strip(), strict=False)
            for v in current_app.config['SERVICE_NODE_NETWORK'].split(',') if v.strip()]


def address_problem(ip):
    """Why the portal must not call this address, or None. `ip` is an ip_address."""
    if any(ip.version == net.version and ip in net for net in _fabnet_networks()):
        return f"{ip} is a FABnet address: choose \"On FABRIC nodes\" for a service on FABnet."
    if current_app.config['PUBLIC_SERVICE_ALLOW_PRIVATE']:
        return None   # development and tests only
    if not ip.is_global:
        return f"{ip} is not a public address."
    return None


def _checked_address(host, port):
    """One of the host's addresses, after checking that all of them are public."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as e:
        raise PublicServiceError(f'Cannot resolve {host}: {e}') from e
    addresses = [ipaddress.ip_address(info[4][0].split('%')[0]) for info in infos]
    if not addresses:
        raise PublicServiceError(f'Cannot resolve {host}')
    for address in addresses:
        problem = address_problem(address)
        if problem:
            raise PublicServiceError(problem)
    return addresses[0]


class _NamedHostAdapter(HTTPAdapter):
    """HTTPS to an IP address, with the certificate checked against the service's name."""

    def __init__(self, host):
        self._host = host
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        kwargs['server_hostname'] = self._host   # SNI
        kwargs['assert_hostname'] = self._host
        super().init_poolmanager(*args, **kwargs)


def call(base_url, method, endpoint, params=None, json_body=None, bearer_token=None,
         user=None, timeout=None):
    """Send one widget request to `base_url` + `endpoint`. Returns a requests.Response."""
    c = current_app.config
    parsed = urlparse(base_url)
    host = parsed.hostname
    if parsed.scheme not in ('http', 'https') or not host:
        raise PublicServiceError('The service has no valid address.')
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    address = _checked_address(host, port)
    literal = f'[{address}]' if address.version == 6 else str(address)
    url = f'{parsed.scheme}://{literal}:{port}{parsed.path.rstrip("/")}{endpoint}'
    # The service sees its own name, as if the portal had connected to it by name
    headers = {'Accept': 'application/json', 'Host': parsed.netloc.rsplit('@', 1)[-1]}
    if bearer_token:
        headers['Authorization'] = f'Bearer {bearer_token}'
    if user:
        # Who is calling (set by the portal, not the browser), as the gateway passes on
        headers['X-Fabric-User-Uuid'] = user.get('uuid', '')
        headers['X-Fabric-User-Name'] = user.get('name', '')
    try:
        with http_requests.Session() as http:
            http.trust_env = False   # no proxy from the environment: it would resolve the name itself
            if parsed.scheme == 'https':
                http.mount('https://', _NamedHostAdapter(host))
            return http.request(
                method=method, url=url, headers=headers,
                params=params, json=json_body, allow_redirects=False,
                timeout=timeout or c['GATEWAY_TIMEOUT'], verify=c['PUBLIC_SERVICE_TLS_VERIFY'])
    except http_requests.exceptions.RequestException as e:
        raise PublicServiceError(f'Service unreachable: {e}') from e
