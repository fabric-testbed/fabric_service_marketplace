"""
Example FABRIC service app. Run it on your slice VM (with FABnetv6 attached):

    pip install flask "pyjwt[crypto]"
    ALLOWED_PROJECTS=<project-uuid>[,<project-uuid>...] python example_app.py

The file has four parts:

  1. Setup                              keep
  2. Health check (GET /health)         keep: lets anyone check that your app is running
  3. FABRIC token check                 OPTIONAL: turn off with CHECK_FABRIC_TOKEN=false
  4. Your endpoints                     FILL IN: your service's logic

Who is calling? caller() returns the user who made the request; the endpoint in
part 4 shows how to use it. The test endpoint GET /whoami (part 3) shows whether
a FABRIC token reached the app and whose it is.

How requests reach the app:
  - Through the portal: the portal logs the user in, checks they are in one of
    the service's allowed projects, and forwards their request through the
    gateway, adding their FABRIC token and X-Fabric-User-* headers.
  - Directly, from a user's own slice VM on FABnetv6:
      curl -H "Authorization: Bearer $FABRIC_TOKEN" \\
           "http://[<node ipv6>]:8080/api/service_config?target=x"
"""
import os
import platform
from functools import wraps

import jwt
from flask import Flask, g, jsonify, request


# ═══ 1. Setup (keep) ═════════════════════════════════════════════════════════

app = Flask(__name__)
PORT = int(os.environ.get("SERVICE_PORT", "8080"))


# ═══ 2. Health check (keep) ══════════════════════════════════════════════════
# Answers without a token, so the portal, the author or a monitoring tool can
# check that the app is running. Keep it fast and don't return private data.

@app.route("/health")
def health():
    return jsonify({"status": "ok"})


# ═══ 3. FABRIC token check (OPTIONAL) ════════════════════════════════════════
# Your node's FABnetv6 address can be reached from any FABRIC slice, not only
# through the portal. The portal already checks users before forwarding their
# requests, but direct callers skip the portal.
#
# With the check ON (default), only FABRIC users in your allowed projects can
# call your endpoints, from the portal or directly, and caller() tells you
# reliably who they are (e.g. to record who used what).
#
# With the check OFF, anyone on FABnetv6 can call your endpoints. caller() then
# reads the X-Fabric-User-* headers the portal adds: fine for display, but a
# direct caller can send any values. Turn it off only if that is acceptable.

CHECK_FABRIC_TOKEN = os.environ.get("CHECK_FABRIC_TOKEN", "true").lower() != "false"
# Users must belong to at least one of these FABRIC projects (empty = any FABRIC user)
ALLOWED_PROJECTS = {p.strip() for p in os.environ.get("ALLOWED_PROJECTS", "").split(",") if p.strip()}
# FABRIC's Credential Manager issues the tokens and signs them. Its public keys
# check a token here, without sending it anywhere. They are fetched again every
# hour, so a key the Credential Manager withdraws stops being accepted.
FABRIC_CREDMGR_URL = os.environ.get("FABRIC_CREDMGR_URL", "https://cm.fabric-testbed.net").rstrip("/")
# Only "service" tokens are accepted: a "resource" token can create and delete
# slices as the user, so users should never send one to a service.
REQUIRED_SCOPE = "service"
# The signature is what proves a token is FABRIC's: only the Credential Manager has the
# key. To also require the issuer and audience the Credential Manager puts in its tokens,
# set these to the "iss" and "aud" of a token from your FABRIC deployment.
FABRIC_TOKEN_ISSUER = os.environ.get("FABRIC_TOKEN_ISSUER", "")
FABRIC_TOKEN_AUDIENCE = os.environ.get("FABRIC_TOKEN_AUDIENCE", "")
_keys = jwt.PyJWKClient(f"{FABRIC_CREDMGR_URL}/credmgr/certs", cache_keys=False,
                        cache_jwk_set=True, lifespan=3600)


def fabric_user(token):
    """Whose token is this? Checks its signature and that it has not expired, and
    returns the user with the token's scope and service projects. None if the token
    is not a valid FABRIC token. (A token says what was true when it was issued: a
    user removed from a project since keeps access until the token expires.)"""
    try:
        key = _keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"],
                            issuer=FABRIC_TOKEN_ISSUER or None,
                            audience=FABRIC_TOKEN_AUDIENCE or None,
                            options={"require": ["exp"], "verify_iss": bool(FABRIC_TOKEN_ISSUER),
                                     "verify_aud": bool(FABRIC_TOKEN_AUDIENCE)})
    except jwt.PyJWKClientConnectionError:
        raise   # the keys could not be fetched: not the token's fault
    except jwt.PyJWTError:
        return None
    if not claims.get("uuid"):
        return None
    # A service token is issued for a service project: only those count
    projects = {p.get("uuid") for p in claims.get("projects") or []
                if isinstance(p, dict) and p.get("project_type") == "service"}
    return {"uuid": claims["uuid"], "name": claims.get("name"), "scope": claims.get("scope"),
            "projects": projects}


def check_fabric_token(authorization):
    """Check a request's Authorization header. Returns (user, None), or
    (None, (status, message)) when the request must be refused."""
    if not (authorization or "").startswith("Bearer "):
        return None, (401, "Missing FABRIC token")
    try:
        user = fabric_user(authorization[len("Bearer "):].strip())
    except jwt.PyJWKClientConnectionError:
        return None, (503, "Cannot reach FABRIC to check the token; try again")
    if not user:
        return None, (401, "Invalid or expired FABRIC token")
    if user["scope"] != REQUIRED_SCOPE:
        return None, (401, "Please use a FABRIC service token")
    if ALLOWED_PROJECTS and not (user["projects"] & ALLOWED_PROJECTS):
        return None, (403, "Not a member of an allowed project")
    return user, None


def require_auth(f):
    """With the check on: refuse requests without a valid FABRIC service token
    from an allowed project. With it off: let every request through."""
    @wraps(f)
    def decorated(*args, **kwargs):
        g.user = None
        if not CHECK_FABRIC_TOKEN:
            return f(*args, **kwargs)
        g.user, refused = check_fabric_token(request.headers.get("Authorization"))
        if refused:
            return jsonify({"error": refused[1]}), refused[0]
        return f(*args, **kwargs)
    return decorated


def caller():
    """Who made this request.
    Check on: from their FABRIC token, whose signature was checked. Check off: from the portal's X-Fabric-User-*
    headers (None for direct calls, and a direct caller can fake them)."""
    if g.get("user"):
        return {"uuid": g.user["uuid"], "name": g.user["name"], "verified": True}
    return {"uuid": request.headers.get("X-Fabric-User-Uuid"),
            "name": request.headers.get("X-Fabric-User-Name"), "verified": False}


@app.route("/whoami")
def whoami():
    """Test endpoint: did a FABRIC token reach this app, and whose is it?
    Answers with or without the token check, and never shows the token itself.
    Try it through the portal (register a widget with endpoint /whoami) or directly:
        curl -H "Authorization: Bearer $FABRIC_TOKEN" http://[<node ipv6>]:<port>/whoami"""
    auth = request.headers.get("Authorization", "")
    token = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
    try:
        user = fabric_user(token) if token else None
    except jwt.PyJWKClientConnectionError:
        return jsonify({"error": "Cannot reach FABRIC to check the token; try again"}), 503
    return jsonify({
        "token_received": bool(token),
        "token_scope": user["scope"] if user else None,         # want: "service"
        "token_valid": bool(user),                              # signed by FABRIC, not expired
        "user": {"uuid": user["uuid"], "name": user["name"]} if user else None,
        "in_allowed_project": bool(user and (not ALLOWED_PROJECTS or user["projects"] & ALLOWED_PROJECTS)),
        "portal_headers": {"uuid": request.headers.get("X-Fabric-User-Uuid"),
                           "name": request.headers.get("X-Fabric-User-Name")},
        "token_check": "on" if CHECK_FABRIC_TOKEN else "off",
    })


# ═══ 4. Your endpoints (FILL IN) ═════════════════════════════════════════════
# One route per portal widget. The path and method must match the widget's
# endpoint and method on the registration form.
#   GET:  the widget's form inputs arrive as query parameters
#   POST: they arrive as a JSON body
# Whatever JSON you return is shown to the user.
# @require_auth applies the token check from part 3 (it does nothing when the
# check is off).

@app.route("/api/service_config", methods=["GET", "POST"])
@require_auth
def service_config():
    # Read the user's form inputs
    if request.method == "POST":
        inputs = request.get_json(silent=True) or {}
    else:
        inputs = request.args.to_dict()

    # Who made this request: {"uuid": ..., "name": ..., "verified": True/False}.
    # verified=True means the token check is on and the user's FABRIC token was valid.
    # To keep your own records, use user["uuid"] as the key: it never changes,
    # while names can. For example, with SQLite:
    #
    #   import sqlite3
    #   with sqlite3.connect("usage.db") as db:
    #       db.execute("CREATE TABLE IF NOT EXISTS usage (uuid TEXT, name TEXT, "
    #                  "endpoint TEXT, inputs TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP)")
    #       db.execute("INSERT INTO usage (uuid, name, endpoint, inputs) VALUES (?, ?, ?, ?)",
    #                  (user["uuid"], user["name"], request.path, json.dumps(inputs)))
    #
    # With the token check off, verified is False and the uuid/name come from the
    # portal's headers, which a direct caller could fake: don't rely on them then.
    user = caller()
    print(f"{request.path} requested by {user['name']} ({user['uuid']}) "
          f"verified={user['verified']} inputs={inputs}", flush=True)

    # >>> FILL IN: your service's logic <<<
    # e.g. run a command with subprocess.run([...]) or call another local API.
    result = f"Hello {user['name']}, {platform.node()} received {inputs}"

    return jsonify({
        "node": platform.node(),
        "requested_by": user["name"],   # add an output field "requested_by" on the form to show it
        "caller": user,
        "inputs": inputs,
        "result": result,
    })


if __name__ == "__main__":
    app.run(host="::", port=PORT)
