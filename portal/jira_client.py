"""
FABRIC help desk (Jira Service Management): files the security review request
for a service when it is registered (or where it runs changes), so the owner does
not have to.

Off until PORTAL_JIRA_USER and PORTAL_JIRA_API_TOKEN are set; the registration
form then asks the owner for the ticket number instead.

API: POST <JIRA_URL>/rest/servicedeskapi/request with the service desk and
request type of the "security review" form. The request is raised on behalf of
the registrant (their FABRIC email) so it shows up in their help desk requests;
if Jira does not know them as a customer it is raised by the portal's account,
with the registrant named in the description.
"""
import requests
from flask import current_app


def enabled():
    c = current_app.config
    return bool(c['JIRA_URL'] and c['JIRA_USER'] and c['JIRA_API_TOKEN']
                and c['JIRA_SERVICE_DESK_ID'] and c['JIRA_REVIEW_REQUEST_TYPE_ID'])


def create_review_request(summary, description, on_behalf_of=None):
    """File the request. Returns (ticket key, None) or (None, error message for the user)."""
    c = current_app.config
    body = {
        "serviceDeskId": str(c['JIRA_SERVICE_DESK_ID']),
        "requestTypeId": str(c['JIRA_REVIEW_REQUEST_TYPE_ID']),
        "requestFieldValues": {"summary": summary[:250], "description": description},
    }
    attempts = [dict(body, raiseOnBehalfOf=on_behalf_of), body] if on_behalf_of else [body]
    resp = None
    for attempt in attempts:
        try:
            resp = requests.post(f"{c['JIRA_URL']}/rest/servicedeskapi/request", json=attempt,
                                 auth=(c['JIRA_USER'], c['JIRA_API_TOKEN']),
                                 headers={"Accept": "application/json"}, timeout=20)
        except requests.RequestException as e:
            current_app.logger.warning("FABRIC help desk not reachable: %s", e)
            return None, "Could not reach the FABRIC help desk to file the security review. Please try again later."
        if resp.status_code == 201:
            key = (resp.json() or {}).get('issueKey')
            if key:
                return key, None
            break
        # 400: e.g. the registrant is not a help desk customer; try as the portal's account
        current_app.logger.warning("Help desk refused the review request (%s): %s",
                                   resp.status_code, resp.text[:500])
        if resp.status_code != 400:
            break
    return None, "The FABRIC help desk did not accept the security review request. Please try again later or contact the FABRIC team."
