import json
from datetime import datetime

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()

# There are no service types to choose from. The registration form asks where the
# service runs (the two columns below follow from it) and whether it checks its
# users' FABRIC tokens itself (Service.fabric_auth; if not, its owner gets the code).
#
# Where it runs (Service.hosting):
#   fabnet  on the author's FABRIC nodes, reached over FABnetv4/FABnetv6 through the gateway
#   public  at a public address (public IP or DNS name), reached directly
SERVICE_HOSTINGS = ('fabnet', 'public')
#
# How users reach it (Service.auth_mode):
#   fabric_token  through its page here: its form calls an endpoint on the author's nodes
#                 (the generated Flask app, or their own API); the portal passes the
#                 user's FABRIC token (Authorization: Bearer). Every FABnet service
#                 works like this: browsers cannot reach FABnet.
#   link          every public service: users reach it themselves, the portal only
#                 links to it and never calls it
# Every service gets a security review: it is listed once an admin approved it.
SERVICE_AUTH_MODES = ('fabric_token', 'link')


class User(db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    fabric_uuid = db.Column(db.String, unique=True, nullable=False)
    username = db.Column(db.String, nullable=False)
    email = db.Column(db.String)
    role = db.Column(db.String, nullable=False, default='user')  # 'admin' | 'user'
    # True while `role` is 'admin' only because FABRIC gives the user one of
    # PORTAL_ADMIN_FABRIC_ROLES (facility operators): checked again at every login, and
    # taken away with that role. Admins made by hand (seed-admin, Promote) are not touched.
    admin_from_fabric = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime)

    services = db.relationship('Service', backref='owner', lazy=True,
                               cascade='all, delete-orphan')


class Service(db.Model):
    __tablename__ = 'services'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String, unique=True, nullable=False)   # short name, used in the address
    title = db.Column(db.String, nullable=True)                 # the name people see
    description = db.Column(db.String)                           # one line, shown on the service's card
    details = db.Column(db.Text, nullable=True)                 # longer text, shown on the service's page
    owner_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'),
                         nullable=False)
    access_project_id = db.Column(db.String, nullable=True)   # legacy single project
    access_project_ids_json = db.Column(db.Text, nullable=True)  # JSON array of project UUIDs
    access_project_name = db.Column(db.String, nullable=True)   # the project's name, as its owner saw it when saving
    # The owner's choice: may people who cannot use the service email them from its page?
    allow_owner_email = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    node_ipv6 = db.Column(db.String, nullable=True)       # legacy single-node
    node_port = db.Column(db.Integer, nullable=True)       # legacy single-node
    nodes_json = db.Column(db.Text, nullable=True)         # JSON array of {name, ipv6, port}
    auth_mode = db.Column(db.String, nullable=False, default='fabric_token')  # see SERVICE_AUTH_MODES
    hosting = db.Column(db.String, nullable=False, default='fabnet')         # see SERVICE_HOSTINGS
    # Public services only: the web address users open
    link_url = db.Column(db.String, nullable=True)
    # Its owner's answer to "does it authenticate users with FABRIC tokens itself?".
    # No: they were given the code to add. None: registered before it was asked.
    fabric_auth = db.Column(db.Boolean, nullable=True)
    review_ticket = db.Column(db.String, nullable=True)  # help desk ticket of its latest security review
    # Its latest review is of a change to a listed or reviewed service, not a new one
    review_is_update = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    icon_color = db.Column(db.String, default='#3B82F6')
    # Its owner's tags (JSON array of lowercase words), for filtering the catalog
    tags_json = db.Column(db.Text, nullable=True)
    # Run by the FABRIC team: marked by an admin only, shown with a FABRIC badge and
    # listed first. Not a tag, so owners cannot give it to their own services.
    fabric_hosted = db.Column(db.Boolean, nullable=False, default=False, server_default='0')
    # The picture on its card (WebP made by service_images; loaded only when served)
    # and a hash of it, which goes in the picture's address so browsers can keep it
    image = db.deferred(db.Column(db.LargeBinary, nullable=True))
    image_hash = db.Column(db.String, nullable=True)
    canvas_json = db.Column(db.Text, nullable=False)  # JSON array of widgets
    # 'active' | 'pending' (waiting for its security review: registered, or where it runs
    # was changed) | 'rejected' (its owner can edit it to ask again) | 'requested' (a web
    # service asked for in one click, before the details were part of registering: an
    # admin completes it from the security review) | 'retired' (taken down by its owner or an admin: kept, with its project and usage log,
    # but not listed and not callable; can be restored)
    status = db.Column(db.String, nullable=False, default='active')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)

    # The service project this service holds (one service per project): see ServiceProjectClaim
    project_claim = db.relationship('ServiceProjectClaim', backref='service', uselist=False,
                                    cascade='all, delete-orphan')

    @property
    def display_name(self):
        return self.title or self.name

    @property
    def image_url(self):
        return f'/available_services/{self.name}/image?v={self.image_hash}' if self.image_hash else None

    @property
    def tags(self):
        try:
            tags = json.loads(self.tags_json) if self.tags_json else []
        except ValueError:
            return []
        return [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []

    @property
    def kind_label(self):
        """Where it runs, in a word (for badges)."""
        return 'Public' if self.hosting == 'public' else 'FABnet'


class ServiceProjectClaim(db.Model):
    """
    The service project a service holds: at most one row per service (its primary key)
    and per project (unique), so two services can never take the same project, even
    when they are registered at the same moment (the second commit fails). A project
    change updates the service's row in place, so changes made at the same moment
    leave the last one, never a second project. Services that already shared a
    project before the rule: only the oldest holds it (filled in at startup).
    """
    __tablename__ = 'service_project_claims'

    service_id = db.Column(db.Integer, db.ForeignKey('services.id', ondelete='CASCADE'), primary_key=True)
    project_id = db.Column(db.String, nullable=False, unique=True)


class UsageLog(db.Model):
    __tablename__ = 'usage_log'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    service_id = db.Column(db.Integer, db.ForeignKey('services.id', ondelete='CASCADE'),
                           nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    consumer_name = db.Column(db.String)
    widget_id = db.Column(db.String, nullable=False)
    endpoint = db.Column(db.String, nullable=False)
    method = db.Column(db.String, nullable=False)
    request_params = db.Column(db.Text)  # JSON
    response_status = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    service = db.relationship(
        'Service',
        backref=db.backref('usage_logs', cascade='all, delete-orphan')
    )
    user = db.relationship('User', backref='usage_logs')


class AuthLog(db.Model):
    __tablename__ = 'auth_log'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    fabric_uuid = db.Column(db.String)
    username = db.Column(db.String)
    auth_type = db.Column(db.String, nullable=False)  # 'portal' | 'service'
    service_name = db.Column(db.String)
    success = db.Column(db.Boolean, nullable=False)
    error_message = db.Column(db.String)
    ip_address = db.Column(db.String)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    user = db.relationship('User', backref='auth_logs')


class UserToken(db.Model):
    """
    A logged-in user's FABRIC token, kept server-side (JWTs are too large for the
    session cookie). Only used to call services on the author's nodes on the
    user's behalf. The session holds the random `ref`; rows are deleted on logout
    and expire with the session.
    """
    __tablename__ = 'user_tokens'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    ref = db.Column(db.String, unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'))
    token = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ServiceToken(db.Model):
    """
    A FABRIC service token issued by the Credential Manager for a user who signed
    in with FABRIC, one per service project, kept until it expires so it is not
    issued again on every widget call. Tied to the browser session by `ref`,
    like UserToken, and deleted at logout.
    """
    __tablename__ = 'service_tokens'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    ref = db.Column(db.String, nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'))
    project_id = db.Column(db.String, nullable=False)
    token = db.Column(db.Text, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
