# FABRIC Service Marketplace — Design Document

## 1. Overview

The **FABRIC Service Marketplace** is a self-service web application for FABRIC testbed researchers. It lets authenticated authors register services, generates working Flask code automatically, and gives consumers a shareable web page per service. There are no service types to choose from (§6.1): the author says **where the service runs** (on their FABRIC nodes over FABnetv6/FABNetv4, `hosting = 'fabnet'`, or at a public IP/DNS address, `'public'`) and **whether it authenticates users with their FABRIC token** (`fabric_auth`; if not, the portal gives the owner the code to add). A public service is reached by its users directly, so the portal only links to it (`auth_mode = 'link'`). A FABnet service is used through the form on its page, which calls an endpoint on the author's nodes through the gateway and passes on the user's FABRIC service token (`fabric_token`). **Every service gets a security review** (a FABRIC help desk ticket) and is listed once an admin approves it. Every service belongs to one FABRIC service project; an owner of that project registers it, and every owner of the project can edit or delete it.

The system has three parts: the **portal** (central infrastructure, public IP), the **gateway** (a FABRIC VM with FABNetv4Ext, FABnetv6 and FABNetv4) and the authors' **service nodes**. The portal handles everything users see and relays widget calls through the gateway, which reaches service nodes over FABnetv6 or FABNetv4. It provides:

1. A **landing page** (no auth) with two entry points: register a service, or browse available services.
2. A **login** for authors and consumers: a "Sign in with FABRIC" button (vouch-proxy + CILogon, the same login as the Credential Manager), plus a token test page for testing.
3. A **registration form** that asks where the service runs, with a builder for the form users fill in, a live Flask code preview, and an edit mode for existing services.
4. An **available services gallery** listing all approved services.
5. **Individual service pages** where members of a service's project use its form, or follow its link (public services).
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
                    │ Where it runs│          │ After auth: the form     │
                    │ Form builder │          │ users fill in            │
                    │ Live preview │          │ Node dropdown            │
                    └──────┬───────┘          └──────────────────────────┘
                           │
                           ▼
                    ┌──────────────────────────────┐
                    │ Success page                  │
                    │ Sent for security review      │
                    │ Review text + Flask app       │
                    └──────────────┬───────────────┘
                                   ▼
                    /admin: an admin approves it; then it is listed

       /my_services ── the services of the projects you own (AUTH REQUIRED)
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
- **Success** → session set. Everyone lands on `/available_services`, or on the page that sent them to log in. Owners of a service project reach Register from the navigation; for others Register shows how to request a service project.

### 4.3 Registration Form (`/register_service`)
Author required. Five steps (`register_service.html`, `canvas.js`):

1. **Service project.** One, chosen by name from the service projects the author owns.
   - A project may have several services. Optionally one service per project (`ONE_SERVICE_PER_PROJECT`, default off; services that already share a project keep it). Registering, projects that already have a service are listed in a second group, *Already has a service: update it*; choosing one replaces the form with a link to that service's edit page (`showUpdateInstead`; `USED_PROJECTS` from `_used_projects`: title, name, and `mine`, whether this user can update it). Editing, they are greyed out.
   - With the rule on, the database enforces it: table `service_project_claims` has at most one row per service (its key) and per project (unique). Of two registrations at the same moment the second is refused (409). A project change updates the service's row in place. The table is filled in at startup from existing services (the oldest holds a shared project), and a deleted service frees its project.
   - An author who owns no service project (admins too) gets no form: only a *Request a service project* button (help desk request type 135, `SERVICE_PROJECT_REQUEST_URL`), with the user's FABRIC UUID shown to copy into its *Project Lead UUID* question (`_copy.html`), and *Refresh my projects* (`/auth/fabric/start`, which reads their projects again).
2. **Service details.** Service name (`services.title`, up to 80 characters); the address of its page (`services.name`: lowercase letters, numbers and hyphens, filled in from the name, checked for availability while typing with `GET /api/service_name_available`, fixed after registration); description (one line, up to 600 characters, shown on the card); an optional **About this service** text (`services.details`, plain text up to 4000 characters, shown on the service's page); icon color; and whether people who cannot use the service may email its owner.
3. **Where does it run?** On FABRIC nodes over FABnet, or at a public address.
   - FABnet: the nodes (name, FABnetv6 or FABNetv4 address, port; at most 10). A note explains that browsers cannot reach FABnet, so users call the service from its page here.
   - Public: the address users open (HTTPS). The portal links to it and never calls it.
   - **Does it authenticate users with their FABRIC token?** Asked of every service and saved as `services.fabric_auth`. *Yes*: nothing to add. *No, not yet*: the owner gets the code to add, in step 5 and again on the success page: on FABnet the generated Flask app, which has the check; for a public service the token check on its own (`generate_auth_snippet`). The reviewer sees the answer. Changing a reviewed *Yes* to *No* sends the service for review again; *No* to *Yes* does not.
   - Where it runs sets `hosting` and `auth_mode` (`_input_mode`): public → `link` (an address, nothing else); FABnet → `fabric_token` (nodes and the form).
4. **What users fill in** (FABnet only). The one form on the service's page: title, endpoint (defaults to `/api/service_config`, the generated app's path; an existing API's own path can be entered), GET or POST, instructions, the fields users fill in and the results shown to them (§7).
5. **The code to add** (only when the service does not check tokens yet). A live preview with a Copy button: *Your Flask app* on FABnet, *The FABRIC token check to add* for a public service (where it is step 4).

**Validation.** The form checks what it can; the portal checks everything again (`_apply_service_input`) and names the field a problem is about (`"field"` in the answer: `service_name`, `project`, `title`, `description`, `details`, `link_url`, `endpoint`, `label`, `widget`, `nodes`, `node:<row>:<name|address|port>`), which the form marks and scrolls to. Names of fields and results must be identifiers (letters, digits, `_`; §7); the icon color a hex value; public addresses `https://`. The browser warns before leaving a form with unsaved changes.

**Submitting** (`POST /api/register_service`) saves the service with `status = 'pending'` and files its security review (`_send_for_review`):

- With `JIRA_USER`/`JIRA_API_TOKEN` set, `jira_client.py` files it (ticket in `services.review_ticket`).
- Otherwise the answer's `review_form_url` is the help desk form (`WEB_SERVICE_REVIEW_URL`, request type 134), opened in a new tab, with only `?<JIRA_PROJECT_UUID_FIELD>=<access_project_id>&<JIRA_PROJECT_NAME_FIELD>=<access_project_name>` (defaults `customfield_10058`, `customfield_10059`). The customer portal fills request-type fields from a link by field ID only, never the questions of the attached JSM Form. So the success page shows `review_text` (the form's questions and answers in its order, from new service or update to the Marketplace page, then project and requester) and the project UUID, each with a Copy button.

Services listed before every service was reviewed stay listed. Rows with `status = 'requested'` (one-click web service requests from before) are still completed (`POST /admin/web_requests/<name>/complete`) or rejected by an admin.

### 4.4 Edit Mode (`/edit_service/<name>`)
For the user who registered the service and every owner of its service project (`access.manages_service`). The same page, pre-filled, submitting to `POST /api/update_service`. The name can be changed; the address of its page is read-only.

An edit sends the service back to `pending`, with a new review (`services.review_is_update` set), when it was rejected, its location changed (`_location`: hosting, auth mode, `link_url`, node addresses and ports, widget methods and endpoints), or its owner says it no longer checks FABRIC tokens (`fabric_auth` from true to false). Other edits keep its status. For a listed service such a change is not saved at once: the portal answers 409 with `confirm_review`, the form asks the owner, and sends the edit again with `confirm_review: true`.

### 4.5 Registration Success Page (`/register_service/success/<service_name>`)
For the service's owners and admins (404 for everyone else: it shows the nodes and the review text). Shows the service URL, "Sent for security review" with the ticket or the review form and the text to copy into it, and what to do next, by where it runs and `fabric_auth`: on FABnet, the steps to set up the generated Flask app, or "nothing to install" (the endpoint the gateway calls, and `GET /health`) for a service that checks tokens itself; for a public service, the token check to add, or "nothing to install".

### 4.6 Available Services Gallery (`/available_services`)
Grid of service cards with icon, name, description, owner, status, and a "Public" badge for public services. Click → service page. Every active service is listed, for everyone; services waiting for security review or rejected are not. A service the user cannot use (they are not a member of its service project) has its icon greyed and a **Request access** badge, or **Log in to use** for visitors, and is listed after the usable ones; its service page then links to the project's page on the FABRIC portal (`FABRIC_PORTAL_URL/projects/<uuid>`), where the user can ask to join. Logged-in users see their service projects above the grid.

Cards like an app store's: the service's picture on top (16:9, cropped), then its name, description, tags and owner; a service without a picture shows its initial on its icon color. FABRIC-hosted services carry a FABRIC badge on the picture's corner. Above the cards, one row: a search box (name, description, details, owner, tags), *Hosted by FABRIC*, *Only services I can use* (logged-in users) and sort (*Recommended*: usable first, FABRIC-hosted first within that, then newest; *Newest*; *Name A–Z*). Clicking a tag on a card filters by it; the tags filtered by are shown under the search box, each removable. The choices are kept in the address (`?q=&tag=&fabric=1&usable=1&sort=`), so a filtered view can be shared. Filtering happens in the browser.

- **Card picture** (`services.image`, `services.image_hash`): picked by the owner in the form. The browser makes it at most 1280 x 720 and sends it with the form as a `data:` URL (`image`: set; `null`: remove; left out: keep). The portal (`service_images.py`, Pillow) accepts PNG, JPEG, WebP or GIF, re-encodes it as WebP and stores it in the database; served at `/available_services/<name>/image?v=<hash>` to whoever may see the service (cached for good: a new picture gets a new hash). Changing it does not send the service for review again.
- **Tags** (`services.tags_json`): set by the owner in the form, up to 6, lowercased, at most 24 characters each; the form suggests tags other listed services use. Changing them does not send the service for review again.
- **Hosted by FABRIC** (`services.fabric_hosted`): an admin's mark (*Mark FABRIC-hosted* in the admin services table, `POST /admin/services/<name>/fabric_hosted`), shown as a FABRIC badge. It is not a tag, so owners cannot give it to their own services; tags such as *official* or *fabric-hosted* are refused.

### 4.7 Individual Service Page (`/available_services/<service_name>`)
- **Public service**: shows name/description and, for members of its service project, an "Open" link to the service's URL; others get Request access or Log in, as for widget services. Nothing is proxied. (A link from before the project rule, with no project, is open to everyone.)
- **Any service** waiting for security review, rejected or retired: only its owners and admins can open the page (404 for everyone else), with a banner saying so. Its form cannot be used, and it has no Active / Inactive status, until it is approved.
- **Widget service, logged in and in an allowed service project**: access is granted automatically; the widget is interactive. If the service has multiple nodes, a *Node to use* dropdown appears.
- **Widget service, logged in but not in an allowed service project**: explanation, no widget.
- **Widget service, not logged in**: a Log in button (returns to the service page after login).

### 4.8 My Services Page (`/my_services`)
Auth required. Lists the services the user registered and those of the service projects they own, with node-name badges, status (Active / Inactive; Waiting for security review / Rejected; Retired), and View, Edit and Delete buttons. Delete asks first, in a dialog on the page.

### 4.9 Admin Dashboard (`/admin`)
Admin role only. View all users, all services, and audit logs (auth + usage). **Services waiting for security review or rejected** shows, for each, where it runs, its nodes and its endpoints, and its owner's answer to "does it check FABRIC tokens itself?" (in red when not yet), with Approve and Reject; *Change web address*, on every public service (whatever its status, except a legacy request), sets a new address after its change was reviewed on the help desk: the status is left as it is, so a listed service stays listed, where an owner's own change of address sends it for review again. It applies only if the address is still the one the admin was shown (409 otherwise), checks the new address like registration does, and can record the review's ticket.

Who is an admin: users made one with `flask seed-admin` or *Promote*, and FABRIC facility operators. At every login the portal reads the user's FABRIC roles (`/people/<uuid>`); holders of a role in `PORTAL_ADMIN_FABRIC_ROLES` (default `facility-operators`, empty turns it off) get `role = 'admin'` with `admin_from_fabric = 1`, and lose it again at the first login after FABRIC takes the role away. Admins made by hand are never demoted by a login; *Promote*/*Demote* and `seed-admin` clear `admin_from_fabric`.

**Retiring a service** (admins only): *Retire* on a listed service (`POST /admin/services/<name>/retire`) sets `status = 'retired'`: it is no longer listed, its page is shown only to its owner and admins (with a *Retired* note and no widgets), widget calls are refused (403), and its nodes are no longer health-checked. It keeps its service project, settings and usage log, and *Restore* (`.../restore`) lists it again as it was. Its owners see *Retired* on My Services but cannot edit, restore or delete it (changing its project or deleting it would free the project for a new service); `update_service` first locks the service with a statement that matches only a service that is not retired (so a retirement either came first and the edit is refused, or waits for the edit), then reads it again and only then applies the edit. Admins can delete it.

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
    link_url                TEXT,           -- public services: the address users open
    fabric_auth             BOOLEAN,        -- owner's answer: it checks its users' FABRIC tokens itself (NULL: not asked)
    review_ticket           TEXT,           -- help desk ticket of its latest security review
    review_is_update        BOOLEAN NOT NULL DEFAULT 0,  -- its latest review is of a change, not of a new service
    access_project_id       TEXT,           -- the service's project (first of the list below)
    access_project_name     TEXT,           -- the project's name, saved when its owner registers or edits the service; shown on Request access
    allow_owner_email       BOOLEAN NOT NULL DEFAULT 0,  -- owner's choice: show "Email the service owner" on Request access
    access_project_ids_json TEXT,           -- JSON array of allowed project UUIDs (one since the one-project rule; older rows may hold several)
    node_ipv6               TEXT,           -- legacy single node (first of the list)
    node_port               INTEGER,        -- legacy single port
    nodes_json              TEXT,           -- JSON array of {name, ipv6, port}; "ipv6" holds a FABnetv6 or FABNetv4 address
    icon_color              TEXT DEFAULT '#3B82F6',
    tags_json               TEXT,                   -- JSON array of the owner's tags
    fabric_hosted           BOOLEAN NOT NULL DEFAULT 0,  -- run by the FABRIC team (set by admins)
    image                   BLOB,                   -- card picture (WebP, made by the portal)
    image_hash              TEXT,                   -- in the picture's address, so browsers can keep it
    canvas_json             TEXT NOT NULL,  -- JSON array of widget configs
    status                  TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'pending' (security review) | 'rejected' | 'requested' (legacy web requests) | 'retired' (by an admin)
    created_at              TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at              TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- One service per service project (only when ONE_SERVICE_PER_PROJECT is on):
-- one row per service, and a project only once.
CREATE TABLE service_project_claims (
    service_id      INTEGER PRIMARY KEY REFERENCES services(id) ON DELETE CASCADE,
    project_id      TEXT UNIQUE NOT NULL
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

-- Service tokens the Credential Manager issued for a signed-in user, one per
-- service project. `ref` is the session's; deleted at logout or when expired.
CREATE TABLE service_tokens (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref             TEXT NOT NULL,
    user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
    project_id      TEXT NOT NULL,
    token           TEXT NOT NULL,
    expires_at      TIMESTAMP NOT NULL,
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

For public services `nodes_json` and `node_*` are NULL and `canvas_json` is
`'[]'`. Existing databases are upgraded at start-up (`_upgrade_database` in
`app.py`): missing columns are added (links become `hosting = 'public'`), a
public API the portal used to call (`public` with `fabric_token`) becomes a
link with `status = 'pending'`, and services from the removed API-key mode become
`fabric_token`. An old `api_key`
column is left in place, unused.

**Key design decisions:**

| Decision | Rationale |
|---|---|
| `fabric_uuid` as stable identity | The same user may present different tokens over time; UUID from FABRIC UIS `/whoami` is permanent. |
| `nodes_json` alongside legacy `node_ipv6`/`node_port` | Each service can run on multiple nodes; the legacy columns store the first node for backward compatibility. |
| `access_project_ids_json` alongside `access_project_id` | A service has one project. Services registered before that rule may list several, and keep them until their project is changed. |
| `canvas_json` TEXT column | Widget config is variable-shape; JSON in a TEXT column keeps the relational schema simple while structured fields (owner, name) stay queryable. |
| `user_tokens` / `service_tokens` tables instead of the session cookie | FABRIC JWTs can exceed the 4 KB cookie limit, and tokens should not travel back and forth with every request. `user_tokens` holds a token pasted on `/token_test`; `service_tokens` holds the tokens the Credential Manager issued for a user who signed in with FABRIC, one per service project, until they expire. |
| `ondelete='CASCADE'` + SQLAlchemy `cascade='all, delete-orphan'` on Service→UsageLog | Deleting a service also deletes its usage logs (both at DB level and ORM level for SQLite compatibility). |

---

## 6. Authentication and Access

For service owners, and for the token's claims and the check in other languages,
see [AUTHENTICATION.md](AUTHENTICATION.md).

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
| Register a service | owner, lead or creator of a service project (others are sent to request one); the service goes under one service project they own. Admins need a project of their own too |
| Edit / delete a service | the user who registered it, and every owner of its service project (`access.manages_service`); admins can delete. Listed only once approved, and a changed location needs approval again |
| Use a service through its page | member of the service's project, an active FABRIC **service project** |
| Approve / reject / retire a service | admin (may be the admin's own service) |
| See a public service's link | member of the service's project (the service checks its users itself) |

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

No type is chosen: `services.hosting` and `services.auth_mode` follow from where the service runs.

| | FABnet (`fabnet`, `fabric_token`) | Public (`public`, `link`) |
|---|---|---|
| Portal checks project membership | yes | yes (to show the link) |
| Reached by | the gateway, over FABnet | the user, directly; the portal never calls it |
| Service checks | the user's FABRIC service token (`Authorization: Bearer`): signature (Credential Manager's public keys), expiry, scope `service`, allowed project of type `service` | the user's FABRIC token or FABRIC sign-in |
| Service receives | `Authorization`, `X-Fabric-User-*` | not proxied |
| `fabric_auth` yes | the owner's own API; no generated app | nothing to install |
| `fabric_auth` no | the generated Flask app (`CHECK_FABRIC_TOKEN`, on) | the generated token check (`check_fabric_token`) |
| Health check | `GET /health` on each node, through the gateway | — |
| Registration needs | service project, name, nodes, the form | service project, name, HTTPS address |
| Security review | yes, before it is listed | yes |

FABnet services are checked twice on purpose: the portal gates the form, and the
node checks independently because it is also reachable directly over FABnet. If
the author turns the generated app's check off, the node relies on the portal's
check and the `X-Fabric-User-*` headers, and anyone on FABnet can call it
directly. A public service has only its own check: the portal decides who sees
the link, but anyone on the internet can reach the address.

The portal used to call public APIs itself (a form on the service's page, HTTPS
to public addresses only). That was removed: a public service's users can reach
it without the portal in between.

An earlier API-key mode (the node trusted a per-service key that only the
gateway held) was removed once FABRIC service tokens made it safe to pass the
user's token to every node.

---

## 7. The Form Users Fill In (Widget)

### 7.1 Widget

Each service has **one form** (stored as a widget) that calls one endpoint on
the service's app. (The API accepts up to five; the registration form makes one.) It defaults to `/api/service_config` (what the generated app and
the example serve); authors with an existing API enter its own path instead,
e.g. `/v1/measure`. Whatever serves it must check the user's FABRIC service
token, as the generated app does:

| Method | Inputs arrive as | Use for |
|---|---|---|
| GET | query parameters | reading / running something without side effects |
| POST | JSON body | changing state on the node |

Each input field has a name, display label, help text and required flag. All
values are strings. Optional output fields ("results") map keys in the JSON
response to labelled boxes on the service page; without them the raw JSON is
shown.

Limits, checked by the portal (`_validate_widgets`): field names and result keys
are identifiers (letters, digits, `_`, not starting with a digit, up to 50
characters) and unique within the form; labels and help texts are one line of
up to 200 characters; instructions up to 2000; at most 30 fields and 30 results.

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
query parameters) or POST (JSON body) and returns JSON. It checks the
`Authorization: Bearer` token itself (§8: signature, expiry, scope `service`,
one of `ALLOWED_PROJECTS`) and reads the caller from the checked token.

### 7.4 Live Preview

The registration form includes a live Flask code preview that updates automatically (400ms debounce) as the author edits. It calls `POST /api/preview_template` with the current widget config, which runs the same `generate_flask_template` function used at registration time. This guarantees WYSIWYG.

---

## 8. Template Generator

`portal/template_generator.py` produces the same shape as the reference example,
tailored to the widget config:

- Four marked parts: setup (keep), `GET /health` returning `{"status": "ok"}` without a token (keep), the FABRIC token check (a switch, on by default; keep it on), and the endpoints (fill in, marked `>>> FILL IN <<<`).
- `require_auth`: with `CHECK_FABRIC_TOKEN = True` (default) it calls `check_fabric_token`; with `False` it lets requests through.
- `check_fabric_token(authorization)` checks a token on the node, without sending it anywhere. `fabric_user` verifies its RS256 signature with the Credential Manager's public keys (`FABRIC_CREDMGR_URL/credmgr/certs`, fetched with PyJWT's `PyJWKClient` and read again every hour, so a withdrawn key stops being accepted) and its expiry; then the `scope` claim must be `service`, and the `projects` claim must name one of the service's allowed projects (filled in as `ALLOWED_PROJECTS`) as a project of type `service`. It returns the user (`uuid`, `name` from the claims), or the status and message to refuse with: 401 for a missing, invalid, expired or non-service token, 403 for a user outside the project, 503 when the keys cannot be fetched.
- `iss` and `aud` are not required by default (they are CILogon's values, set by the deployment's configuration); `FABRIC_TOKEN_ISSUER` and `FABRIC_TOKEN_AUDIENCE` pin them. The algorithm is fixed to RS256 and never read from the token.
- Why not ask FABRIC about each token, as the portal does at login? The node needs one answer, "is this a valid service token for my project", and the token carries it. Checking locally needs no call per request and verifies the signature on the node. The price: a token says what was true when it was issued, so a user removed from the project, or a revoked token, is accepted until the token expires. The portal keeps asking the user service, because it needs every project of a user, and whether they own it, as it is now.
- `/health` can't be used as a widget endpoint (registration refuses it).
- A `caller()` helper (verified user with the check on; the portal's `X-Fabric-User-*` headers, marked `verified: false`, with it off); one route per widget with the configured method (`@app.route('/api/service_config', methods=['GET'])`); each input field read from `request.args` (GET) or the JSON body (POST); the configured output fields returned as `"TODO"` placeholders, or `{"status": "ok", "caller": ...}` if none; `app.run(host='::', port=<first node's port>)`.
- Field names are read from the request under the name the author gave and stored in a safe variable: a name that is a Python keyword, or one the app uses itself, gets a suffix (`class` → `class_value`). Names and keys are written as string literals, and labels are stripped of characters that could end a comment or docstring, so the file compiles whatever was typed.
- `generate_auth_snippet(allowed_projects)` gives the token check on its own, for a public service that does not check tokens yet: the same `fabric_user` and `check_fabric_token` functions as the app (one shared text, `_TOKEN_CHECK`), and a Flask example in a comment.
- A FABnet service whose owner says it checks tokens itself gets no template; nor does a public service that does.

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
2. Look up the service and widget; refuse public services (they are only linked to), and services that are not active (pending review: 403). Find the service project that gives the user access (the first of the service's allowed projects that is one of theirs) and get the token for it: for a user who signed in with FABRIC, the one in `service_tokens` or a new one from the Credential Manager (§6); for a token-test login, the pasted token in `user_tokens`. 401 if there is none. Select the target node from `node` (validated against the service's registered nodes; defaults to the first).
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
| `GET /register_service` | Author | Registration form |
| `POST /api/register_service` | Author | Save a new service and send it for review |
| `GET /api/service_name_available?name=` | Author | Is this page address free? (asked by the form while typing) |
| `POST /api/preview_template` | Author | Live template preview |
| `GET /edit_service/<name>` | Owners | Registration form in edit mode |
| `POST /api/update_service` | Owners | Update a service (409 with `confirm_review` when the change takes a listed service off the list, until sent with `confirm_review: true`) |
| `GET /register_service/success/<name>` | Owners or admin | Success page: review text + template |
| `GET /my_services` | Author | The services the user registered or whose project they own |
| `DELETE /api/services/<name>` | Owners or admin | Delete service (a retired one: admins only) |
| `GET /available_services` | None | Catalog: picture cards, search, filters, sort (usable services first, FABRIC-hosted first among them; the others are marked Request access) |
| `GET /available_services/<name>/image` | None (same as its page) | The service's card picture (WebP) |
| `POST /admin/services/<name>/fabric_hosted` | Admin | Mark or unmark a service as hosted by FABRIC (`{"fabric_hosted": true}`) |
| `GET /available_services/<name>` | None (token gate) | Service page (404 for a service that is not listed, except for its owners and admins) |
| `GET/POST /available_services/<name>/proxy/<widget_id>` | Service session | Proxy to backend |
| `GET /admin` | Admin | Admin dashboard, with the services waiting for security review |
| `POST /admin/services/<name>/review` | Admin | Approve or reject a service waiting for review (`decision`: `approve` / `reject`; an approval names the `hosting`, `auth_mode`, `link_url`, `nodes_json`, `canvas_json` and `review_ticket` the admin was shown and is refused with 409 if any has changed) |
| `POST /admin/services/<name>/link_url` | Admin | Change a public service's address without changing its status (`link_url`, `current_link_url` as the admin was shown: 409 if it changed since; optional `review_ticket`) |
| `POST /admin/web_requests/<name>/complete`, `.../reject` | Admin | Complete or reject a web service request from before registration took the details |
| `POST /admin/services/<name>/retire` | Admin | Retire a listed service (409 if it is not listed) |
| `POST /admin/services/<name>/restore` | Admin | List a retired service again (409 if it is not retired) |
| `POST /admin/users/<id>/toggle_active` | Admin | Enable/disable user |
| `POST /admin/users/<id>/set_role` | Admin | Change user role |
| `GET /admin/auth_log` | Admin | Auth log viewer |
| `GET /admin/usage_log` | Admin | Usage log viewer |

"Owners": the user who registered the service and every owner of its service project.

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

Both put Nginx in front for TLS. The portal can also run as containers
(`portal/docker-compose.yml`: Nginx, the portal and vouch-proxy; see *Portal in
Docker* in `SETUP.md`). `flask check-gateway` on the portal verifies the
connection end to end. See `SETUP.md` for full instructions.

### Service Node Requirements

Service authors need the following on their slice nodes:
- Python 3.9+ with Flask and PyJWT (`pip install flask "pyjwt[crypto]"`), and outbound HTTPS to the Credential Manager for its public keys
- Any system tools their service invokes
- A FABnetv6 or FABNetv4 interface, with the Flask app's port (typically 8080) open on it
- Flask app binds to `::` (IPv6 and IPv4) and answers plain HTTP, so the gateway can reach it

---

## 12. Security Considerations

- **Token validation** — in the portal, every pasted token, and every FABRIC login cookie, is checked with FABRIC UIS on login; the portal holds no signing secret. On a node, the generated app checks each token's signature with the Credential Manager's public keys (§8). Only `service` tokens are accepted or passed on. The only stored tokens are in `user_tokens` and `service_tokens` (see below).
- **Login cookie** — the FABRIC login cookie is sent only to FABRIC UIS and the Credential Manager, never to the gateway or a node. A token the Credential Manager issues is passed on only if it belongs to the session's user and has scope `service`.
- **Gateway isolation** — the gateway accepts calls only from the portal's IP with the shared secret, and forwards only to FABnetv6 and FABNetv4 addresses (`GATEWAY_ALLOWED_TARGETS`). It holds no user data.
- **No header leakage** — browser cookies and headers are never forwarded to service nodes; they receive only the user's service token and identity.
- **User tokens** — kept server-side in `user_tokens` / `service_tokens`, never in the session cookie; deleted at logout and expired with the session (4 h). FABRIC tokens may expire sooner; nodes then return 401 and the user logs in again.
- **Security review** — every service is listed only after an admin approved it. Approval checks where it runs (hosting, mode, address, nodes, endpoints) and the ticket and sets the status in one database statement, and an owner's change of location always writes `pending`, so an approval can never apply to a location the admin was not shown.
- **Nothing unreviewed is called** — neither widget calls nor health checks go to a service that is not listed, so the gateway cannot be pointed at a FABnet address nobody reviewed. A service has at most 10 nodes.
- **Public services** — the portal never calls a public address, so it cannot be turned against its own network; it only links to it. The address must be `https://` (users send their FABRIC token to it, or sign in there) and, if it is an IP address, a public one; pages open it with `rel="noopener"`. Anyone on the internet can reach it, so the service must check its users itself: the owner states whether it does, gets the token check to add if not, and the reviewer sees the answer.
- **Input validation** — everything the registration form sends is checked again by the portal: types, lengths, the icon color, and the names that go into the generated app. Saved text is put into pages as text, never as HTML, and the generated app compiles whatever names were typed (§8).
- **Who may register** — a service can only be registered under a service project its author owns, leads or created (read from FABRIC at sign-in), one project per service.
- **Project membership** — consumers can only use services whose project is one of their FABRIC service projects.
- **Ownership checks** — a service can be edited or deleted by the user who registered it and by the owners of its service project (`access.manages_service`); admins can delete. The same people, and admins, are the only ones who see a service that is not listed, or its success page.
- **Request logging** — every auth attempt and every widget invocation is logged with IP address, timestamp, user, and parameters for audit trail.
- **TLS certificates** — `deploy.sh` makes a self-signed certificate for testing (browsers show a warning); a production portal uses a real one. The Sign in with FABRIC flow needs a hostname inside FABRIC's cookie domain in any case.
- **Admin bootstrapping** — the first admin is seeded via the `flask seed-admin <uuid>` CLI command.
