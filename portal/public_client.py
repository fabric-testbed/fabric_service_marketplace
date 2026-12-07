"""
Widget calls to a public service: one at a public address (IP or DNS name) that has
no web interface of its own, so users call it from its page here through the Flask
app its owner runs. The portal calls it directly (no gateway: it is not on FABnet),
at the base address an admin approved in its security review.

The user's FABRIC service token goes with every call, so only HTTPS addresses are
accepted, and only addresses on the public internet: the portal must never be made
to call its own network. Each call resolves the name again and refuses it if any of
its addresses is not public; redirects are not followed.
"""
import ipaddress
import socket
from urllib.parse import urlparse

import requests as http_requests
from flask import current_app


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


def _check_host(host, port):
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise PublicServiceError(f'Cannot resolve {host}: {e}') from e
    for info in infos:
        problem = address_problem(ipaddress.ip_address(info[4][0].split('%')[0]))
        if problem:
            raise PublicServiceError(problem)


def call(base_url, method, endpoint, params=None, json_body=None, bearer_token=None,
         user=None, timeout=None):
    """Send one widget request to `base_url` + `endpoint`. Returns a requests.Response."""
    c = current_app.config
    parsed = urlparse(base_url)
    _check_host(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
    headers = {'Accept': 'application/json'}
    if bearer_token:
        headers['Authorization'] = f'Bearer {bearer_token}'
    if user:
        # Who is calling (set by the portal, not the browser), as the gateway passes on
        headers['X-Fabric-User-Uuid'] = user.get('uuid', '')
        headers['X-Fabric-User-Name'] = user.get('name', '')
    try:
        return http_requests.request(
            method=method, url=base_url.rstrip('/') + endpoint, headers=headers,
            params=params, json=json_body, allow_redirects=False,
            timeout=timeout or c['GATEWAY_TIMEOUT'], verify=c['PUBLIC_SERVICE_TLS_VERIFY'])
    except http_requests.exceptions.RequestException as e:
        raise PublicServiceError(f'Service unreachable: {e}') from e
