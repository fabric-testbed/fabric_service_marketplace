# FABRIC Service Marketplace — Design Document

## 1. Overview

The **FABRIC Service Marketplace** is a self-service web application for FABRIC testbed researchers. It lets authenticated authors register services, generates working Flask code automatically, and gives consumers a shareable web page per service. There are no service types to choose from (§6.1): the author says **where the service runs** (on their FABRIC nodes over FABnetv6/FABNetv4, `hosting = 'fabnet'`, or at a public IP/DNS address, `'public'`) and **whether it has its own web interface**. A public service with a web interface is only linked to (`auth_mode = 'link'`). Every other service is used through its page's widget, which calls a Flask app the author runs and passes on the user's FABRIC service token (`fabric_token`): over FABnet through the gateway, or directly at a public HTTPS address. **Every service gets a security review** (a FABRIC help desk ticket) and is listed once an admin approves it. Every service belongs to one FABRIC service project and is registered by an owner of that project.

The system has three parts: the **portal** (central infrastructure, public IP), the **gateway** (a FABRIC VM with FABNetv4Ext + FABnetv6) and the authors' **service nodes**. The portal handles everything users see and relays widget calls through the gateway, which reaches service nodes over FABnetv6. It provides:

1. A **landing page** (no auth) with two entry points: register a service, or browse available services.
2. A **login** for authors and consumers: a "Sign in with FABRIC" button (vouch-proxy + CILogon, the same login as the Credential Manager), plus a token test page for testing.
3. A **registration form** with an access-mode choice, a widget builder with live Flask code preview, and an edit mode for existing services.
4. An **available services gallery** listing all registered services.
5. **Individual service pages** where members of a service's project use its widget, or follow its link (public websites).
6. An **admin dashboard** for user/service management, approving services after their security review, and audit logs.

A **SQLite database** stores persistent user identity, service ownership, and audit logs. Authentication is delegated to FABRIC UIS; the DB tracks *who* users are across token changes, *who owns what*, and *who used what*.

---

## 2. Infrastructure Layout

```
   Browser
      │ HTTPS
      ▼
 ┌──────────────────────┐   Central infrastructure (public IP)
 │ portal/              │   Nginx + Gunicorn + Flask + SQLite
 │ UI, login, registry, │   Decides who may use what. Logs usage.
 │ admin, audit logs    │
 └──────────┬───────────┘
            │ HTTPS → gateway FABNetv4Ext public IP
            │ X-Gateway-Secret, from portal IP only
            ▼
 ┌──────────────────────┐   FABRIC VM: FABNetv4Ext + FABnetv6 + FABNetv4
 │ gateway/             │   Nginx + Gunicorn + Flask, no database
 │ stateless relay      │   Forwards only to GATEWAY_ALLOWED_TARGETS
 └──────────┬───────────┘
            │ HTTP over FABnetv6 (2602:fcfb::/40) or FABNetv4 (10.128.0.0/10)
            │ Authorization: Bearer <user's FABRIC service token>
      ┌─────┴─────┐
      ▼           ▼
  [node 1]    [node 2]       service authors' slices
```

**Why the split:** central infrastructure cannot reach FABnetv6 or FABNetv4, while a FABRIC VM can.
The VM part is kept as small as possible: it holds no user data, and if it is
compromised or its slice expires, only the relay is affected.

**Trust between portal and gateway:** the gateway accepts a request only if
(1) the caller's IP is in `GATEWAY_ALLOWED_SOURCES` and (2) it carries the shared
secret. The IP rule is enforced by both Nginx (generated from `gateway.env`, so
other callers never reach Python) and `gateway.py`. TLS is pinned to the gateway's self-signed cert (`GATEWAY_TLS_VERIFY`).
The gateway refuses any target outside `GATEWAY_ALLOWED_TARGETS`, so it cannot
be used as an open proxy.

**Node addresses: FABnetv6 or FABNetv4.** A service node may be registered with a
FABnetv6 address (`2602:fcfb::/40`) or a FABNetv4 address (`10.128.0.0/10`). The
portal's `PORTAL_SERVICE_NODE_NETWORK` and the gateway's `GATEWAY_ALLOWED_TARGETS`
each list the allowed networks, separated by commas, and must agree. The gateway
VM needs an interface on every network it lists: its public FABNetv4Ext address
cannot be used to reach FABNetv4 nodes (they do not answer it), so FABNetv4 needs
its own interface and a route for `10.128.0.0/10`. The gateway always calls the
node with plain HTTP.

The gateway VM's IPv4 policy routing and its FABnetv6 and FABNetv4 routes are
**not persistent** across reboots or slice reconfiguration unless saved in
netplan (see SETUP.md).

---

## 3. Page Flow

```
                    ┌──────────────────────────────────┐
                    │         /  (Landing Page)        │
                    │         NO AUTH                  │
                    │                                  │
                    │  [Register a Service]            │
                    │  [Available Services]            │
                    └──────┬────────────────┬──────────┘
                           │                │
                           ▼                ▼
                    ┌──────────────┐  ┌──────────────────────┐
                    │  /login       │  │  /available_services  │
                    │  Sign in      │  │  Gallery (no auth)    │
                    │  Reads their  │  │  Click card ────┐     │
                    │  projects     │  └─────────────────│─────┘
                    └──────┬────────┘                    │
                           │ OK                          ▼
                           ▼                 ┌──────────────────────────┐
                    ┌──────────────┐          │ /available_services/<svc> │
                    │ /register_   │          │ Log in if needed         │
                    │ service      │          │ Checks access_project    │
                    │ Widget builder│         │ After auth: widgets       │
                    │ Live preview │          │ (Input Form widget)      │
                    │ Examples     │          │ Target node dropdown     │
                    └──────┬───────┘          └──────────────────────────┘
                           │
                           ▼
                    ┌──────────────────────────────┐
                    │ Success page                  │
                    │ Shows URL + Flask template    │
                    └──────────────────────────────┘

       /my_services ── edit/delete your own services (AUTH REQUIRED)
       /edit_service/<name> ── same form, pre-filled
       /admin ── admin dashboard (admin role only)
```

---

## 4. Page Details

### 4.1 Landing Page (`/`)
- **No auth required.**
- Title: **FABRIC Service Marketplace**
- Two cards: *Register a FABRIC Service* → `/login`, *Available FABRIC Services* → `/available_services`.

### 4.2 Login Page (`/login`)
- **Sign in with FABRIC** button → `PORTAL_LOGIN_URL` (`/auth/fabric/start`: vouch-proxy + CILogon, the same login as the Credential Manager, see §6); disabled while unset.
- No link to `/token_test` (for testing; opened by its address), where a FABRIC service token can be pasted to log in.
- Accepts either the full JSON blob from the FABRIC portal (containing `id_token`, `refresh_token`, etc.) or just the `id_token` string.
- `POST /auth/login` (used by `/token_test`) validates the token against FABRIC UIS (see §6).
- **Success** → session set. Owners of a service project go to `/register_service`; others go to `/available_services` (they can use services; Register shows them how to request a service project).

### 4.3 Widget Builder (`/register_service`)
Author required. Four areas:
1. **Service project** (step 1): one, chosen by name from the service projects the author owns; registering, projects that already have a service are listed in a second group, *Already has a service: update it*, and choosing one replaces the form with a link to that service's edit page (`showUpdateInstead` in `canvas.js`; `USED_PROJECTS` from `_used_projects`: title, name, and whether it is the user's own); editing, they are greyed out (one service per project, `ONE_SERVICE_PER_PROJECT`; services that already share a project keep it). The database enforces it: table `service_project_claims` has at most one row per service (its key) and per project (unique), so of two registrations at the same moment the second is refused (409), and a project change updates the service's row in place, so changes at the same moment leave only the last one; it is filled in at startup from existing services (the oldest holds a shared project) and a deleted service frees its project. An author who owns no service project (admins too) gets no form: `/register_service` shows only a *Request a service project* button (help desk request type 135, `SERVICE_PROJECT_REQUEST_URL`: project name, description, *Project Lead UUID*, summary of proposed use; with the user's FABRIC UUID shown to copy into its *Project Lead UUID* question; `_copy.html`) and *Refresh my projects* (`/auth/fabric/start`, which reads their projects again).
2. **Where does it run?** (step 2): on FABRIC nodes over FABnet, or at a public address, and does it have its own web interface? The answers set `hosting` and `auth_mode` (`_input_mode`): public + web interface → `link` (a web address, nothing else); otherwise `fabric_token` (widget and Flask app; FABnet: nodes; public: the app's HTTPS base address in `link_url`). For FABnet + web interface the form explains that browsers cannot reach FABnet and the Flask app goes in front of it. Submitting saves the service with `status = 'pending'` and files its security review (`_send_for_review`): with `JIRA_USER`/`JIRA_API_TOKEN` set, `jira_client.py` files it (ticket in `services.review_ticket`); otherwise the response's `review_form_url` is the help desk form (`WEB_SERVICE_REVIEW_URL`, request type 134) with only `?<JIRA_PROJECT_UUID_FIELD>=<access_project_id>&<JIRA_PROJECT_NAME_FIELD>=<access_project_name>` (defaults `customfield_10058`, `customfield_10059`), opened in a new tab: the customer portal fills request-type fields from a link by field ID only, never the attached JSM Form's questions, so the success page shows `review_text` (the form's questions and answers: new service or update, from `services.review_is_update`, set when an edit sends a service back to review; then project, requester) and the project UUID with Copy buttons. An edit sends the service back to `pending` (a new review) when it was rejected or its location (`_location`: hosting, auth mode, `link_url`, node addresses and ports, widget methods and endpoints) changed; other edits keep its status. Services listed before every service was reviewed stay listed. Rows with `status = 'requested'` (one-click web service requests from before) are still completed (`POST /admin/web_requests/<name>/complete`) or rejected by an admin.
3. **Service details**: service name (free text, `services.title`, up to 80 characters), the address of its page (`services.name`: lowercase letters, numbers and hyphens; filled in from the name as the author types, editable, fixed after registration), description (one line, shown on the card), an optional longer **About this service** text (`services.details`, plain text up to 4000 characters, shown on the service's page), icon color, and the service project (one, chosen by name from the service projects the author owns, leads or created; the portal refuses any other, for both kinds of service and for admins too. A service registered earlier with several projects keeps them until its project is changed). For FABnet services also slice nodes (multi; FABnetv6 or FABNetv4 address); for public services the address.
4. **Widget** (all but public websites): one Input Form widget, GET or POST, with configurable input and output fields. Its endpoint (the path on the node) defaults to `/api/service_config`, the generated app's path, and can be changed to an existing API's own path.
5. **Flask App Preview** (all but public websites): live-updating preview of the generated Flask code, with Copy button.

Problems are shown on the field they belong to (red outline, message underneath, scrolled into view); the server names the field for address problems (`"field": "service_name"`). Choosing a public address hides the nodes; a public web interface also hides the widget and preview.

Submits to `POST /api/register_service`.

### 4.4 Edit Mode (`/edit_service/<name>`)
Auth required + owner. Same page as the widget builder, but pre-filled with the existing service's data and submits to `POST /api/update_service`. The name can be changed; the address of its page is read-only.

### 4.5 Registration Success Page (`/register_service/success/<service_name>`)
Shows the service URL, "Sent for security review" with the ticket or a link to the review form, and: for services with a widget, the steps to set up the generated Flask app (where to run it; HTTPS for a public one, the FABnet port for nodes); for public websites, "nothing to install".

### 4.6 Available Services Gallery (`/available_services`)
Grid of service cards with icon, name, description, owner, status, and a "Website" badge for public websites. Click → service page. Every active service is listed, for everyone; services waiting for security review or rejected are not. A service the user cannot use (they are not a member of its service project) has its icon greyed and a **Request access** badge, or **Log in to use** for visitors, and is listed after the usable ones; its service page then links to the project's page on the FABRIC portal (`FABRIC_PORTAL_URL/projects/<uuid>`), where the user can ask to join. Logged-in users see their service projects above the grid. A search box filters the cards by name, description and owner, and logged-in users can tick **Only services I can use**.

### 4.7 Individual Service Page (`/available_services/<service_name>`)
- **Public website**: shows name/description and, for members of its service project, an "Open" link to the service's URL; others get Request access or Log in, as for widget services. Nothing is proxied. (A link from before the project rule, with no project, is open to everyone.)
- **Any service** waiting for security review, rejected or retired: only its owner and admins can open the page (404 for everyone else), with a banner saying so; its widget cannot be called until approved.
- **Widget service, logged in and in an allowed service project**: access is granted automatically; the widget is interactive. If the service has multiple nodes, a Target Node dropdown appears.
- **Widget service, logged in but not in an allowed service project**: explanation, no widget.
- **Widget service, not logged in**: a Log in button (returns to the service page after login).

### 4.8 My Services Page (`/my_services`)
Auth required. Lists the logged-in user's services with node-name badges, status (Active / Inactive; Waiting for security review / Rejected; Retired), and View, Edit and Delete buttons. Delete asks first, in a dialog on the page.

### 4.9 Admin Dashboard (`/admin`)
Admin role only. View all users, all services, and audit logs (auth + usage).

Who is an admin: users made one with `flask seed-admin` or *Promote*, and FABRIC facility operators. At every login the portal reads the user's FABRIC roles (`/people/<uuid>`); holders of a role in `PORTAL_ADMIN_FABRIC_ROLES` (default `facility-operators`, empty turns it off) get `role = 'admin'` with `admin_from_fabric = 1`, and lose it again at the first login after FABRIC takes the role away. Admins made by hand are never demoted by a login; *Promote*/*Demote* and `seed-admin` clear `admin_from_fabric`.

**Retiring a service** (admins only): *Retire* on a listed service (`POST /admin/services/<name>/retire`) sets `status = 'retired'`: it is no longer listed, its page is shown only to its owner and admins (with a *Retired* note and no widgets), widget calls are refused (403), and its nodes are no longer health-checked. It keeps its service project, settings and usage log, and *Restore* (`.../restore`) lists it again as it was. Its owner sees *Retired* on My Services but cannot edit, restore or delete it (changing its project or deleting it would free the project for a new service); `update_service` first locks the service with a statement that matches only a service that is not retired (so a retirement either came first and the edit is refused, or waits for the edit), then reads it again and only then applies the edit. Admins can delete it.

---

## 5. Database Schema

```sql
-- Users: one row per FABRIC identity, keyed by FABRIC UUID.
CREATE TABLE users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fabric_uuid     TEXT UNIQUE NOT NULL,
    username        TEXT NOT NULL,
    email           TEXT,
    role            TEXT NOT NULL DEFAULT 'user',   -- 'admin' | 'user'
    admin_from_fabric BOOLEAN NOT NULL DEFAULT 0,   -- admin only through a FABRIC role (facility operators)
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_login_at   TIMESTAMP
);

-- Services: one row per registered service.
CREATE TABLE services (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT UNIQUE NOT NULL,   -- short name: the address of the service's page
    title                   TEXT,           -- the name people see (falls back to name)
    description             TEXT,
    details                 TEXT,              -- optional longer text for the service's page
    owner_id                INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    auth_mode               TEXT NOT NULL DEFAULT 'fabric_token',  -- 'fabric_token' | 'link'
    hosting                 TEXT NOT NULL DEFAULT 'fabnet',        -- 'fabnet' | 'public'
    link_url                TEXT,           -- public services: web address (link) or the app's base address (fabric_token)
    review_ticket           TEXT,           -- help desk ticket of its latest security review
    access_project_id       TEXT,           -- legacy single project (first of the list)
    access_project_name     TEXT,           -- the project's name, saved when its owner registers or edits the service; shown on Request access
    allow_owner_email       BOOLEAN NOT NULL DEFAULT 0,  -- owner's choice: show "Email the service owner" on Request access
    access_project_ids_json TEXT,           -- JSON array of allowed project UUIDs (one since the one-project rule; older rows may hold several)
    node_ipv6               TEXT,           -- legacy single node (first of the list)
    node_port               INTEGER,        -- legacy single port
    nodes_json              TEXT,           -- JSON array of {name, ipv6, port}; "ipv6" holds a FABnetv6 or FABNetv4 address
    icon_color              TEXT DEFAULT '#3B82F6',
    canvas_json             TEXT NOT NULL,  -- JSON array of widget configs
    status                  TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'pending' (security review) | 'rejected' | 'requested' (legacy web requests) | 'retired' (by an admin)
    created_at              TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at              TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Usage log: every proxy request (widget interaction).
CREATE TABLE usage_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id      INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    user_id         INTEGER REFERENCES users(id),
    consumer_name   TEXT,
    widget_id       TEXT NOT NULL,
    endpoint        TEXT NOT NULL,
    method          TEXT NOT NULL,
    request_params  TEXT,
    response_status INTEGER,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Auth log: every login attempt (portal + per-service).
CREATE TABLE auth_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER REFERENCES users(id),
    fabric_uuid     TEXT,
    username        TEXT,
    auth_type       TEXT NOT NULL,   -- 'portal' | 'service'
    service_name    TEXT,
    success         BOOLEAN NOT NULL,
    error_message   TEXT,
    ip_address      TEXT,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Logged-in users' FABRIC tokens, passed to service nodes on their behalf.
-- The session cookie holds only `ref`. Deleted at logout; expired with the session.
CREATE TABLE user_tokens (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref             TEXT UNIQUE NOT NULL,
    user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
    token           TEXT NOT NULL,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

For public services `nodes_json` and `node_*` are NULL; for public websites
`canvas_json` is `'[]'`. Existing databases are upgraded at start-up
(`_upgrade_database` in `app.py`): `auth_mode` / `link_url` / `hosting` are
added (links become `hosting = 'public'`), and services from the removed
API-key mode become `fabric_token`. An old `api_key`
column is left in place, unused.

**Key design decisions:**

| Decision | Rationale |
|---|---|
| `fabric_uuid` as stable identity | The same user may present different tokens over time; UUID from FABRIC UIS `/whoami` is permanent. |
| `nodes_json` alongside legacy `node_ipv6`/`node_port` | Each service can run on multiple nodes; the legacy columns store the first node for backward compatibility. |
| `access_project_ids_json` alongside legacy `access_project_id` | Service authors can authorize multiple projects for consumer access. |
| `canvas_json` TEXT column | Widget config is variable-shape; JSON in a TEXT column keeps the relational schema simple while structured fields (owner, name) stay queryable. |
| `user_tokens` / `service_tokens` tables instead of the session cookie | FABRIC JWTs can exceed the 4 KB cookie limit, and tokens should not travel back and forth with every request. `user_tokens` holds a token pasted on `/token_test`; `service_tokens` holds the tokens the Credential Manager issued for a user who signed in with FABRIC, one per service project, until they expire. |
| `ondelete='CASCADE'` + SQLAlchemy `cascade='all, delete-orphan'` on Service→UsageLog | Deleting a service also deletes its usage logs (both at DB level and ORM level for SQLite compatibility). |

---

## 6. Authentication and Access

There is **one login** for everyone, reached in one of two ways (`portal/routes/auth.py`).
Both ask FABRIC UIS (`FABRIC_UIS_URL`) who the user is and build the same identity
`{uuid, name, email, project_ids, service_projects}`:

| Mode | Flow |
|---|---|
| Sign in with FABRIC | `/auth/fabric/start`. The same login as the Credential Manager: vouch-proxy (behind the portal's Nginx) sends the browser to CILogon and sets the FABRIC login cookie, then returns it to `/auth/fabric/callback`. `login_with_fabric_cookie` passes the cookie (joined into one if the browser holds it in pieces) to FABRIC UIS (`fetch_fabric_identity_from_cookies`). If the browser already has the cookie, the start page logs in directly. |
| token test (testing) | On `/token_test` the user pastes a FABRIC service token; `login_with_fabric_token` checks it with FABRIC UIS (`fetch_fabric_identity`). |

Access is decided from the identity:

| Action | Rule |
|---|---|
| Register / edit services | owner, lead or creator of a service project (others are sent to request one), or admin; the service goes under one service project they own |
| Use a service through its widget | member of the service's project, an active FABRIC **service project** |
| Register / edit any service | owner of its service project; listed only once approved, and a changed location needs approval again |
| Approve / reject a service | admin (may be the admin's own service) |
| Use a public website | member of the service's project (the website also checks FABRIC sign-in itself) |

`project_ids` comes from the user's FABRIC roles (`/people/<uuid>`) and is only
shown on `/token_test`. `service_projects` is the user's active projects
of type `service` (`/projects?person_uuid=<uuid>`), each as `{uuid, name, owner}`;
`owner` is true if FABRIC reports the user as the project's owner, lead or
creator (`memberships.is_owner / is_lead / is_creator`), and only then may they
register a service under it. A session saved before `owner` was recorded reads
the projects again, once, the next time the user opens a registration page.
Only service projects give access to
services, because FABRIC issues `service` tokens for service projects
only, and only a `service` token may be passed to a node: a `resource` token
can create and delete slices as the user.

**The token a node receives.** A FABRIC token belongs to one project, so the
portal uses one per service project (`portal/credmgr_client.py`):

1. On a widget call, the portal picks the service project that gives the user
   access to that service.
2. If the session has no unexpired token for it in `service_tokens`, the portal
   asks the Credential Manager for one (`POST /credmgr/tokens/create`,
   `FABRIC_CREDMGR_URL`), proving who the user is with their login cookie, as
   the Credential Manager's own web page does.
3. The token is used only if it belongs to the session's user and has scope
   `service`; it is kept until it expires (`PORTAL_SERVICE_TOKEN_HOURS`) or the
   user logs out.

After a token-test login there is no login cookie; the pasted token is passed
to nodes instead. Only tokens whose `scope` is `PORTAL_REQUIRED_TOKEN_SCOPE`
(default `service`) are accepted there and by the generated node apps.

The portal never checks the login cookie itself and holds no vouch secret:
FABRIC UIS and the Credential Manager check it. So the portal's vouch-proxy
must use the same cookie name, domain and signing secret as FABRIC's own
(`portal/vouch/config.example`).

A logged-in user who opens a service page is granted access automatically if
their service projects match, so there is no second login.

### 6.1 Where a service runs

No type is chosen: `services.hosting` and `services.auth_mode` follow from the form's answers.

| | FABnet (`fabnet`, `fabric_token`) | Public API (`public`, `fabric_token`) | Public website (`public`, `link`) |
|---|---|---|---|
| Portal checks project membership | yes | yes | yes (to show the link) |
| Reached by | the gateway, over FABnet | the portal, directly at `link_url` + endpoint (HTTPS, public addresses only, resolved on each call, no redirects; `public_client.py`) | the user's browser |
| App checks | optional, on by default (`CHECK_FABRIC_TOKEN`): `Authorization: Bearer` service token with FABRIC UIS + allowed projects | same | the website checks FABRIC sign-in |
| App receives | `Authorization`, `X-Fabric-User-*` | same | not proxied |
| Health check | `GET /health` on each node, through the gateway | `GET <link_url>/health` | — |
| Registration needs | service project, name, nodes, widget | service project, name, HTTPS address, widget | service project, name, web address |
| Security review | yes, before it is listed | yes | yes |

With the token check on, widget services are checked twice on purpose: the portal
gates the widget, and the node checks independently because it is also reachable
directly over FABnet. The author may turn the node's check off; the node then
relies on the portal's check and the `X-Fabric-User-*` headers, and anyone on
FABnet can call it directly.

An earlier API-key mode (the node trusted a per-service key that only the
gateway held) was removed once FABRIC service tokens made it safe to pass the
user's token to every node.

---

## 7. Widget Builder

### 7.1 Widget

Each service has **one Input Form widget** that calls one endpoint on the
service node. It defaults to `/api/service_config` (what the generated app and
the example serve); authors with an existing API enter its own path instead,
e.g. `/v1/measure`. Whatever serves it must check the user's FABRIC service
token, as the generated app does:

| Method | Inputs arrive as | Use for |
|---|---|---|
| GET | query parameters | reading / running something without side effects |
| POST | JSON body | changing state on the node |

Each input field has a name, display label, help text and required flag. All
values are strings. Optional output fields map keys in the JSON response to
labelled boxes on the service page; without them the raw JSON is shown.

### 7.2 Widget Config (stored in `services.canvas_json`)

```json
[
  {
    "id": "w1",
    "type": "form",
    "label": "Service Config",
    "endpoint": "/api/service_config",
    "method": "GET",
    "input_fields": [
      {"name": "target", "label": "Target", "type": "text", "required": true, "help_text": ""}
    ],
    "output_fields": [
      {"key": "result", "label": "Result", "description": ""}
    ]
  }
]
```

### 7.3 Reference example

`service_node/example_app.py` serves `/api/service_config` for GET (inputs as
query parameters) or POST (JSON body) and returns JSON. It refuses tokens that
aren't `service` scope, validates the `Authorization: Bearer` token with FABRIC
UIS (`FABRIC_UIS_URL`), requires one of `ALLOWED_PROJECTS`, caches results for
5 minutes, and reads the caller from the validated token.

The registration form hides nodes for public services, and the widget and preview for public websites.

### 7.4 Live Preview

The widget builder includes a live Flask code preview that updates automatically (400ms debounce) as the author edits. It calls `POST /api/preview_template` with the current widget config, which runs the same `generate_flask_template` function used at registration time. This guarantees WYSIWYG.

---

## 8. Template Generator

`portal/template_generator.py` produces the same shape as the reference example,
tailored to the widget config:

- Four marked parts: setup (keep), `GET /health` returning `{"status": "ok"}` without a token (keep), the FABRIC token check (optional), and the endpoints (fill in, marked `>>> FILL IN <<<`).
- `require_auth`: with `CHECK_FABRIC_TOKEN = True` (default) it refuses non-service tokens, validates the token with UIS, and
  requires one of the service's allowed projects (filled in as `ALLOWED_PROJECTS`); with `False` it lets requests through.
- `/health` can't be used as a widget endpoint (registration refuses it).
- A `caller()` helper (verified user with the check on; the portal's `X-Fabric-User-*` headers, marked `verified: false`, with it off); one route per widget with the configured method (`@app.route('/api/service_config', methods=['GET'])`); each input field read from `request.args` (GET) or the JSON body (POST); the configured output fields returned as `"TODO"` placeholders, or `{"status": "ok", "caller": ...}` if none; `app.run(host='::', port=<first node's port>)`.
- Public websites: no template.

`tests/test_end_to_end.py` runs the example and generated apps behind the
gateway, for GET and POST.

---

## 9. Proxy Route

```
Browser:  GET/POST /available_services/<service_name>/proxy/<widget_id>?node=<ipv6>:<port>&...
Portal → gateway:  <METHOD> https://<gateway>/relay<endpoint>?...
                   X-Gateway-Secret, X-Target-Host, X-Target-Port,
                   X-Fabric-User-Uuid, X-Fabric-User-Name, and
                   Authorization: Bearer <user's FABRIC service token>
Gateway → node:    <METHOD> http://[<ipv6>]:<port><endpoint>?...
```

Portal (`portal/routes/proxy.py`, `portal/gateway_client.py`):
1. The session must have `auth_<service_name>` set.
2. Look up the service and widget; refuse public websites, and services that are not active (pending review: 403). Find the service project that gives the user access (the first of the service's allowed projects that is one of theirs) and get the token for it: for a user who signed in with FABRIC, the one in `service_tokens` or a new one from the Credential Manager (§6); for a token-test login, the pasted token in `user_tokens`. 401 if there is none. Select the target node from `node` (validated against the service's registered nodes; defaults to the first). A public API is called directly at its `link_url` instead of through the gateway.
3. Send the request to the gateway with the target, the consumer's identity and the user's token. **Browser headers and cookies are not forwarded.**
4. Log the call to `usage_log`. Return the body with `Content-Type: application/json`.

Gateway (`gateway/gateway.py`):
1. Check the caller IP and shared secret.
2. Check the target is inside `GATEWAY_ALLOWED_TARGETS` and the port is valid.
3. Forward only `Content-Type`, `Accept`, `Authorization`, `X-Fabric-User-*`. No redirects are followed.

Timeouts: gateway → node `GATEWAY_REQUEST_TIMEOUT` (10s), portal → gateway `GATEWAY_TIMEOUT` (15s). Network errors return 502.

Widget endpoints are validated at registration: they must be plain paths starting with `/` (letters, digits, `-`, `_`, `.`, `/`), not `/` alone, with no `..` or `//`. The generated app turns the path into a valid Python function name (e.g. `/v1/2d-scan` → `v1_2d_scan`).

---

## 10. Route Map

| Route | Auth | Purpose |
|---|---|---|
| `GET /` | None | Landing page |
| `GET /login` | None | Login page (Sign in with FABRIC button) |
| `POST /auth/login` | None | Log in with a FABRIC service token (used by `/token_test`) |
| `GET /token_test` | None | For testing: paste a FABRIC service token, see what the portal gets from it, log in with it |
| `POST /api/token_test` | None | Check a token with FABRIC UIS without logging in |
| `GET /auth/fabric/start` | None | Sign in with FABRIC: log in from the FABRIC login cookie, or send the browser to vouch-proxy first |
| `GET /auth/fabric/callback` | FABRIC login cookie | Where vouch-proxy returns the browser; logs in |
| `GET /auth`, `GET /auth/<state>/`, `/vouch/login`, `/vouch/logout` | — | Not the portal: Nginx sends these to vouch-proxy (CILogon's return, the end of the login, its start and logout) |
| `POST /auth/logout` | Session | Clear session and stored tokens; after a FABRIC sign-in, returns the vouch-proxy logout address |
| `GET /register_service` | Author | Widget builder |
| `POST /api/register_service` | Author | Save new service |
| `POST /api/preview_template` | Author | Live template preview |
| `GET /edit_service/<name>` | Owner | Widget builder in edit mode |
| `POST /api/update_service` | Owner | Update existing service |
| `GET /register_service/success/<name>` | Author | Success page + template |
| `GET /my_services` | Author | Owner's services list |
| `PUT /api/services/<name>` | Owner or admin | (legacy) Update service |
| `DELETE /api/services/<name>` | Owner or admin | Delete service (a retired one: admins only) |
| `GET /available_services` | None | Gallery (usable services first; the others are marked Request access) |
| `GET /available_services/<name>` | None (token gate) | Service page (404 for a link that is not approved, except for its owner and admins) |
| `GET/POST /available_services/<name>/proxy/<widget_id>` | Service session | Proxy to backend |
| `GET /admin` | Admin | Admin dashboard, with the services waiting for security review |
| `POST /admin/services/<name>/review` | Admin | Approve or reject a service waiting for review (`decision`: `approve` / `reject`; an approval names the `hosting`, `auth_mode`, `link_url`, `nodes_json`, `canvas_json` and `review_ticket` the admin was shown and is refused with 409 if any has changed) |
| `POST /admin/services/<name>/retire` | Admin | Retire a listed service (409 if it is not listed) |
| `POST /admin/services/<name>/restore` | Admin | List a retired service again (409 if it is not retired) |
| `POST /admin/users/<id>/toggle_active` | Admin | Enable/disable user |
| `POST /admin/users/<id>/set_role` | Admin | Change user role |
| `GET /admin/auth_log` | Admin | Auth log viewer |
| `GET /admin/usage_log` | Admin | Usage log viewer |

Gateway routes (only reachable from the portal):

| Route | Purpose |
|---|---|
| `GET /health` | Used by `flask check-gateway` |
| `* /relay/<path>` | Forward to `X-Target-Host`:`X-Target-Port` |

---

## 11. Deployment

Each component has its own folder, config file and deploy script:

| Component | Config | Deploy | systemd unit | Gunicorn bind |
|---|---|---|---|---|
| `portal/` (Ubuntu or Rocky) | `portal.env` | `portal/deploy.sh` | `fabric-portal` | `127.0.0.1:5000` |
| `gateway/` (Ubuntu) | `gateway.env` | `gateway/deploy.sh` | `fabric-gateway` | `127.0.0.1:5001` |

Both put Nginx in front for TLS. `flask check-gateway` on the portal verifies
the connection end to end. See `SETUP.md` for full instructions.

### Service Node Requirements

Service authors need the following on their slice nodes:
- Python 3.9+ with Flask and requests (`pip install flask requests`)
- Any system tools their service invokes
- A FABnetv6 or FABNetv4 interface, with the Flask app's port (typically 8080) open on it
- Flask app binds to `::` (IPv6 and IPv4) and answers plain HTTP, so the gateway can reach it

---

## 12. Security Considerations

- **Token validation** — every pasted token, and every FABRIC login cookie, is checked with FABRIC UIS on login; the portal holds no signing secret. Only `service` tokens are accepted or passed on. The only stored tokens are in `user_tokens` and `service_tokens` (see below).
- **Login cookie** — the FABRIC login cookie is sent only to FABRIC UIS and the Credential Manager, never to the gateway or a node. A token the Credential Manager issues is passed on only if it belongs to the session's user and has scope `service`.
- **Gateway isolation** — the gateway accepts calls only from the portal's IP with the shared secret, and forwards only to FABnetv6 and FABNetv4 addresses (`GATEWAY_ALLOWED_TARGETS`). It holds no user data.
- **No header leakage** — browser cookies and headers are never forwarded to service nodes; they receive only the user's service token and identity.
- **User tokens** — kept server-side in `user_tokens` / `service_tokens`, never in the session cookie; deleted at logout and expired with the session (4 h). FABRIC tokens may expire sooner; nodes then return 401 and the user logs in again.
- **Security review** — every service is listed only after an admin approved it. Approval checks where it runs (hosting, mode, address, nodes) and the ticket and sets the status in one database statement, and an owner's change of location always writes `pending`, so an approval can never apply to a location the admin was not shown.
- **Public services** — web addresses must be `http(s)://`; pages open them with `rel="noopener"`. A public API must be `https://` (it receives users' tokens) and is called only at public addresses: FABnet, private, loopback and other non-global addresses are refused at registration (IP literals) and on every call (resolved names), and redirects are not followed, so the portal cannot be turned against its own network. A name that resolves differently between the check and the connection is the remaining risk; the address is security-reviewed.
- **Who may register** — a service can only be registered under a service project its author owns, leads or created (read from FABRIC at sign-in), one project per service.
- **Project membership** — consumers can only use services whose project is one of their FABRIC service projects.
- **Ownership checks** — edit/delete service endpoints verify `owner_id == session user_id` (or admin role).
- **Request logging** — every auth attempt and every widget invocation is logged with IP address, timestamp, user, and parameters for audit trail.
- **Self-signed certificate** — the public-facing HTTPS uses a self-signed cert (no domain). Browsers show a warning; this is expected for a testbed deployment.
- **Admin bootstrapping** — the first admin is seeded via the `flask seed-admin <uuid>` CLI command.
