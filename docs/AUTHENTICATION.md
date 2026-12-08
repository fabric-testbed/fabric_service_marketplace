# Authenticating users with FABRIC tokens

A guide for **service owners** on the FABRIC Service Marketplace: what your
service must check, the code to do it, how to test it, and what to do when it
does not work.

| I want to… | Go to |
|---|---|
| Know what my service has to do | [The short version](#the-short-version) |
| Add the check to my service | [Add the check](#add-the-check) |
| Do it in a language other than Python | [Other languages](#other-languages) |
| Try it | [Test it](#test-it) |
| Fix a 401, 403 or 503 | [Problems](#problems) |
| Ask for help | [Asking for help](#asking-for-help) |
| Look something up | [Reference](#reference) |

Portal operators: how the portal itself identifies users is in
[the last section](#how-the-portal-identifies-users) and in
[DESIGN.md, section 6](DESIGN.md#6-authentication-and-access).

---

## The short version

Every request to your service carries the user's FABRIC token:

```
Authorization: Bearer <FABRIC service token>
```

Your service must refuse the request unless all three are true:

1. **The token is genuine and not expired.** Its signature verifies with the
   public keys of FABRIC's Credential Manager.
2. **It is a service token.** Its `scope` is `service`.
3. **It is for your project.** Its `projects` contain your service project's
   UUID, with `project_type` `service`.

The marketplace gives you Python code that does exactly this, with your project
filled in. Nothing is sent to FABRIC per request: your service fetches the
public keys and checks the token itself.

**Why your service must check, even though the portal already does:** a FABnet
node can be reached from any FABRIC slice, and a public address from anywhere,
without going through the portal.

---

## Add the check

Find your case:

| Your service | It already checks FABRIC tokens | It does not yet |
|---|---|---|
| **On FABnet** (users call it from its page on the portal) | Nothing to add. Make sure it answers `GET /health` without a token | [Run the generated Flask app](#fabnet-run-the-generated-flask-app) |
| **At a public address** (the portal links to it) | Nothing to add | [Add the generated token check](#public-address-add-the-generated-token-check) |

The code is shown on the page you land on after registering, and again whenever
you open that page: `https://<portal>/register_service/success/<your service>`.

### FABnet: run the generated Flask app

On each node you registered:

```bash
python3 -m venv venv && source venv/bin/activate
pip install flask "pyjwt[crypto]"
python app.py          # the code from the portal, saved as app.py
```

1. Fill in the parts marked `>>> FILL IN <<<`: that is where the app calls your
   service (a program, a local API).
2. Let the gateway reach the app's port on FABnet (open it in the node's
   firewall). The gateway calls nodes with plain HTTP.
3. Keep `CHECK_FABRIC_TOKEN = True`.

The app listens on `::` (IPv6 and IPv4) and answers `GET /health` without a
token; the portal calls that every minute, once your service is approved, to
show whether it is running.

### Public address: add the generated token check

```bash
pip install "pyjwt[crypto]"
```

Add the generated file to your service and call it at the start of every
request:

```python
user, refused = check_fabric_token(request.headers.get("Authorization"))
if refused:
    status, message = refused
    return jsonify({"error": message}), status

# user["uuid"]   the user's FABRIC UUID: never changes, use it in your records
# user["name"]   the user's name: can change
```

The file ends with a complete Flask example (a `@require_fabric_user`
decorator). `check_fabric_token` itself needs no framework: pass it the value
of the `Authorization` header.

Serve your service over HTTPS: users send their token to it.

### What `check_fabric_token` answers

| Answer | Meaning |
|---|---|
| `(user, None)` | A FABRIC user in your project |
| 401 `Missing FABRIC token` | No `Authorization: Bearer` header |
| 401 `Invalid or expired FABRIC token` | Bad signature, expired, or not a FABRIC token |
| 401 `Please use a FABRIC service token` | A valid token of another scope, e.g. `resource` |
| 403 `Not a member of an allowed project` | A valid service token, but for another project |
| 503 `Cannot reach FABRIC to check the token` | The public keys could not be fetched |

A complete, runnable example is `service_node/example_app.py` in this
repository. Its `GET /whoami` shows whether a token arrived and whose it is.

---

## Other languages

Use any JWT library that supports RS256 and JWKS.

1. **Keys.** Fetch `https://cm.fabric-testbed.net/credmgr/certs` (a JWKS) and
   choose the key whose `kid` matches the token's header. Keep the keys, and
   fetch them again about once an hour, so a key FABRIC withdraws stops being
   accepted.
2. **Signature and expiry.** Verify the signature and require `exp`. Allow
   **only** `RS256`: name the algorithm yourself and never take it from the
   token's header, or a token "signed" with `none`, or with the public key as
   an HMAC secret, may pass.
3. **Issuer and audience.** Verify `iss` and `aud` if you know the values your
   FABRIC deployment's tokens carry ([details](#issuer-and-audience)). Many
   libraries refuse a token that has an `aud` unless you give the expected one
   or switch that check off: never switch it off without the signature check
   in place.
4. **Scope and project.** `scope` must be `service`; `projects` must contain
   your project's UUID with `project_type` `service`. Read them only from a
   token whose signature you verified, never from one you merely decoded.

Answer 401 for a missing, invalid, expired or non-service token and 403 for a
user outside your project, as the generated code does: the portal shows users
these answers.

---

## Test it

You need a service token for your service project. Create one on the FABRIC
portal's token page (the Credential Manager, `https://cm.fabric-testbed.net`),
choosing your service project, and put its `id_token` in a variable:

```bash
export FABRIC_TOKEN='eyJ…'
```

FABnet node (from a slice VM with FABnet attached):

```bash
curl "http://[<node ipv6>]:8080/health"                                              # 200, no token needed
curl "http://[<node ipv6>]:8080/api/service_config"                                  # 401 Missing FABRIC token
curl -H "Authorization: Bearer $FABRIC_TOKEN" "http://[<node ipv6>]:8080/api/service_config"   # 200
```

Public service:

```bash
curl -H "Authorization: Bearer $FABRIC_TOKEN" "https://<your address>/<your endpoint>"
```

Then check the refusals: a token for a different project must get 403, and a
`resource` token (for example from a JupyterHub notebook) must get 401.

To look inside a token without checking it (to see its scope, project and
expiry):

```bash
python3 - <<'PY'
import base64, json, os
claims = os.environ["FABRIC_TOKEN"].split(".")[1]
data = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
print(json.dumps({k: data.get(k) for k in ("uuid", "name", "scope", "exp", "iss", "aud", "projects")}, indent=2))
PY
```

---

## Problems

### 401 "Missing FABRIC token"

The request has no `Authorization: Bearer …` header. If it comes through a
proxy of your own (nginx, Apache), check that the proxy passes the
`Authorization` header on.

### 401 "Invalid or expired FABRIC token"

- The token has expired: [look inside it](#test-it) and compare `exp` with the
  current time. Tokens the portal gets for users last 4 hours.
- The token is not from this FABRIC deployment (for example a test deployment):
  its signature does not verify with the production keys.
- The token was cut off or changed when it was copied. It has three parts
  separated by two dots.
- You set `FABRIC_TOKEN_ISSUER` or `FABRIC_TOKEN_AUDIENCE` to a value the token
  does not have.

### 401 "Please use a FABRIC service token"

The token is valid, but its scope is not `service`. A token from a JupyterHub
notebook is a `resource` token. Create a token for a **service project**.

### 403 "Not a member of an allowed project"

The token is a valid service token, but not for your project.

- It was created for another project. A token is for one project.
- `ALLOWED_PROJECTS` in your code is not your service project's UUID. Compare it
  with the `uuid` in the token's `projects` ([look inside it](#test-it)).
- The project in the token is not of type `service`.

### 503 "Cannot reach FABRIC to check the token"

Your service could not fetch the public keys. Check from the machine it runs on:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://cm.fabric-testbed.net/credmgr/certs     # want: 200
```

If that fails, the machine has no route to the Credential Manager: check its
outbound network access and DNS.

### The service shows "Inactive" on the portal

The portal calls `GET /health` on each node through the gateway, once the
service is approved. Inactive means no node answered 200.

- Is the app running, and on the port you registered?
- Does `/health` answer **without** a token?
- Can the gateway reach the port on FABnet? Is the node's FABnet address the
  one you registered?

A service waiting for its security review has no Active / Inactive status yet.

### It works through the portal but not with my own token (or the other way round)

Through the portal, the token is one the portal obtained for the user, for your
service's project. Called directly, it is the token you created. Check that
yours is a service token for the same project.

### A user I removed from the project can still use the service

The check reads the token, and a token says what was true when it was issued.
The user keeps access until their token expires (4 hours for tokens the portal
obtains). See [Limits](#limits).

---

## Asking for help

Ask on the [FABRIC forum](https://learn.fabric-testbed.net/forums/forum/fabric-general-questions-and-discussion/)
or the FABRIC help desk, and include:

- the service's name and its page on the marketplace;
- where it runs (FABnet or a public address);
- the status code and the exact error text your service returned;
- whether the call went through the portal's page or directly (`curl`);
- the output of the ["look inside a token"](#test-it) snippet, which shows the
  scope, project and expiry but not the token itself;
- the time of the failed call.

**Never post a token**, a refresh token or the `Authorization` header: anyone
who has it can act as you until it expires. If one was shared by mistake,
revoke it on the Credential Manager's token page.

---

## Reference

### Token scopes

| Scope | What its holder can do | Send it to a service? |
|---|---|---|
| `service` | Prove who they are. Nothing else | Yes |
| `resource` | Create, change and delete slices as the user | **Never** |

FABRIC issues `service` tokens for **service projects** only. That is why every
marketplace service belongs to a service project.

### Claims

A FABRIC token is a JSON Web Token signed by the Credential Manager with RS256.
A token is issued for one project.

| Claim | Example | Use |
|---|---|---|
| `uuid` | `43b7…bc68` | The user's FABRIC UUID. Never changes: the key for your own records |
| `name` | `Ada Lovelace` | The user's name. Can change |
| `email` | `ada@example.edu` | The user's email address |
| `scope` | `service` | Must be `service` |
| `projects` | below | The project the token was issued for |
| `exp` | `1796758115` | When the token stops being valid (seconds since 1970) |
| `iss`, `aud` | `https://cilogon.org`, `cilogon:/client_id/…` | CILogon's issuer and the Credential Manager's client there |

```json
"projects": [{
  "uuid": "a2a9…aad6",
  "name": "Service - Example",
  "project_type": "service",
  "memberships": {"is_owner": true, "is_lead": true, "is_creator": true,
                  "is_member": false, "is_token_holder": false}
}]
```

### What a FABnet node receives from the portal

```
Authorization: Bearer <the user's FABRIC service token>
X-Fabric-User-Uuid: <uuid>
X-Fabric-User-Name: <name>
```

Browser cookies and headers never reach the node. The `X-Fabric-User-*`
headers are **not proof**: the gateway sets them, but a direct caller can send
any values. Read the user from the checked token.

### Settings of the generated code

Environment variables, read when the app starts:

| Setting | Default | What |
|---|---|---|
| `FABRIC_CREDMGR_URL` | `https://cm.fabric-testbed.net` | Where the public keys are fetched |
| `FABRIC_TOKEN_ISSUER`, `FABRIC_TOKEN_AUDIENCE` | unset | Also require this `iss` and `aud` ([below](#issuer-and-audience)) |

In the code itself: `ALLOWED_PROJECTS` (your project, filled in; empty accepts
any FABRIC user with a service token) and, in the Flask app,
`CHECK_FABRIC_TOKEN`. The example app reads both from the environment.

### Issuer and audience

What proves a token is FABRIC's is its signature: only the Credential Manager
holds the signing key, and the keys you fetch are that deployment's. A token of
another FABRIC deployment, or anyone's own token, fails the signature check.

`iss` and `aud` in a FABRIC token are CILogon's: the issuer
(`https://cilogon.org` in the token inspected for this document) and the
Credential Manager's client ID there. The generated code does not require them
by default, because they are values of a deployment's configuration that the
marketplace cannot know, and a wrong guess would refuse every token. Pin them
for a stricter check: [look inside](#test-it) one of your own tokens, then set
`FABRIC_TOKEN_ISSUER` and `FABRIC_TOKEN_AUDIENCE` to its `iss` and `aud`. The
app then refuses a token with any other value (401). If FABRIC ever changes
them, update the settings.

### Limits

- **A token says what was true when it was issued.** A user removed from your
  project keeps access until their token expires. So does a revoked token: the
  check does not consult the Credential Manager's revocation list.
- **Your service needs outbound HTTPS to the Credential Manager** for the keys.
  Without it, every request with a token is answered 503.
- **Never log or store tokens.** Record `uuid`.
- **`GET /health` must answer without a token** (FABnet services).

### Turning the check off (FABnet only)

The generated app has a switch, `CHECK_FABRIC_TOKEN`. With it off, anyone on
FABnet can call your endpoints. The portal still checks users before forwarding
their requests, but direct callers skip the portal. Keep it on unless the
service is harmless to call anonymously.

---

## How the portal identifies users

For portal operators and developers. Setting up the sign-in (vouch-proxy,
CILogon) is in [SETUP.md, section 4](SETUP.md#4-sign-in-with-fabric); the
detail is in [DESIGN.md, section 6](DESIGN.md#6-authentication-and-access).

| System | What it does | Default address |
|---|---|---|
| FABRIC sign-in (vouch-proxy + CILogon) | Logs the user in and sets the FABRIC login cookie | part of the portal's deployment |
| User service (UIS) | Says who a login cookie or token belongs to, and which projects they are in | `https://uis.fabric-testbed.net` |
| Credential Manager | Issues FABRIC tokens and signs them; publishes the keys that check them | `https://cm.fabric-testbed.net` |

The portal and a service check users in different ways, on purpose:

| | Portal | Service |
|---|---|---|
| Question | Who is this, and what are all their projects right now? | Is this a valid service token for my project? |
| Asks | the user service, at login and again every 5 minutes of use | nobody: it checks the token's signature itself |
| Needs | the login cookie (or a pasted token) | the Credential Manager's public keys |

- **Login.** *Sign in with FABRIC* sets the FABRIC login cookie; the portal
  passes it to the user service (`/whoami`, `/people/<uuid>`,
  `/projects?person_uuid=<uuid>`). The portal never checks the cookie itself
  and holds no signing secret. `/token_test` does the same with a pasted
  service token, for testing.
- **Decisions.** Owners (or leads, or creators) of a service project may
  register a service under it and manage its service; members of the project
  may use the service; holders of a role in `PORTAL_ADMIN_FABRIC_ROLES` are
  portal admins.
- **Tokens for FABnet services.** On a call, the portal asks the Credential
  Manager for a service token for the service's project
  (`POST /credmgr/tokens/create`, with the login cookie), keeps it for the
  session (`PORTAL_SERVICE_TOKEN_HOURS`, default 4), and passes it to the node
  through the gateway. It uses a token only if it belongs to the session's
  user and its scope is `service`. Tokens are stored on the server, never in
  the session cookie, and deleted at logout.
- **Freshness.** Memberships are read again once they are older than
  `PORTAL_MEMBERSHIP_REFRESH_SECONDS` (default 300).
- **Public services.** The portal is not in between: it only decides who sees
  the link.
