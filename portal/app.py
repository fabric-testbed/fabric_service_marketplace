import json
import re
from datetime import datetime

import click
from flask import Flask, jsonify, render_template, request, session
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from config import Config
import jira_client
from models import db, User

csrf = CSRFProtect()


def _upgrade_database():
    """Create the tables, then add the columns db.create_all() never adds to existing
    tables, and switch services from the removed API-key mode to the FABRIC token mode.

    gunicorn's workers all start at once and each runs this: one transaction that takes
    SQLite's write lock before looking at the tables, so the others wait for it and then
    find nothing left to add."""
    with db.engine.connect() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        try:
            _upgrade_tables(conn)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()


def _upgrade_tables(conn):
    db.metadata.create_all(conn)
    existing = {c['name'] for c in db.inspect(conn).get_columns('services')}
    new_columns = {
        'auth_mode': "VARCHAR NOT NULL DEFAULT 'fabric_token'",
        'link_url': 'VARCHAR',
        'title': 'VARCHAR',
        'details': 'TEXT',
        'access_project_name': 'VARCHAR',
        'allow_owner_email': 'BOOLEAN NOT NULL DEFAULT 0',
        'review_ticket': 'VARCHAR',
        'hosting': "VARCHAR NOT NULL DEFAULT 'fabnet'",
        'review_is_update': 'BOOLEAN NOT NULL DEFAULT 0',
        'fabric_auth': 'BOOLEAN',
        'tags_json': 'TEXT',
        'fabric_hosted': 'BOOLEAN NOT NULL DEFAULT 0',
        'image': 'BLOB',
        'image_hash': 'VARCHAR',
    }
    user_columns = {c['name'] for c in db.inspect(conn).get_columns('users')}
    for name, ddl in new_columns.items():
        if name not in existing:
            conn.execute(db.text(f'ALTER TABLE services ADD COLUMN {name} {ddl}'))
    if 'admin_from_fabric' not in user_columns:
        conn.execute(db.text('ALTER TABLE users ADD COLUMN admin_from_fabric BOOLEAN NOT NULL DEFAULT 0'))
    conn.execute(db.text("UPDATE services SET auth_mode = 'fabric_token' "
                         "WHERE auth_mode NOT IN ('fabric_token', 'link')"))
    # Website links (from before services were asked where they run) are public
    conn.execute(db.text("UPDATE services SET hosting = 'public' WHERE auth_mode = 'link'"))
    # A public service is only linked to: the portal no longer calls public APIs.
    # One registered as such becomes a link, and waits for an admin to look at it.
    conn.execute(db.text("UPDATE services SET auth_mode = 'link', canvas_json = '[]', status = 'pending' "
                         "WHERE hosting = 'public' AND auth_mode != 'link'"))
    # One service per project. A table from before it was keyed by the service is
    # rebuilt (its rows are filled in again just below).
    claims = db.metadata.tables['service_project_claims']
    pk = db.inspect(conn).get_pk_constraint('service_project_claims')['constrained_columns']
    if pk != ['service_id']:
        claims.drop(conn)
        claims.create(conn)
    # Every project with a service is held by one of them (the oldest, where
    # several already share it). Safe to run at every start.
    conn.execute(db.text(
        "INSERT OR IGNORE INTO service_project_claims (project_id, service_id) "
        "SELECT access_project_id, MIN(id) FROM services "
        "WHERE access_project_id IS NOT NULL AND access_project_id != '' "
        "GROUP BY access_project_id"))


def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    if app.config['BEHIND_PROXY']:
        # Nginx sets X-Forwarded-For / X-Forwarded-Proto (see nginx/portal.conf)
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    db.init_app(app)
    csrf.init_app(app)

    # Register blueprints
    from routes.auth import auth_bp
    from routes.registration import registration_bp
    from routes.services import services_bp
    from routes.my_services import my_services_bp
    from routes.proxy import proxy_bp
    from routes.admin import admin_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(registration_bp)
    app.register_blueprint(services_bp)
    app.register_blueprint(my_services_bp)
    app.register_blueprint(proxy_bp)
    app.register_blueprint(admin_bp)

    # Landing page
    @app.route('/')
    def landing():
        return render_template('landing.html')

    # "Not found" and "not allowed" as portal pages; as JSON for calls made by scripts
    def _error_page(code, title, message):
        def handler(error):
            if request.method != 'GET' or request.path.startswith('/api/'):
                return jsonify({"error": title}), code
            return render_template('error.html', code=code, title=title, message=message), code
        app.register_error_handler(code, handler)

    _error_page(404, 'Page not found',
                'There is no page at this address, or it is not open to you.')
    _error_page(403, 'Not allowed',
                'Your account is not allowed to open this page.')

    # Jinja2 filter to parse JSON strings in templates
    @app.template_filter('from_json')
    def from_json_filter(s):
        try:
            return json.loads(s)
        except (TypeError, ValueError):
            return []

    # Check every minute that each service's app is running (see health.py).
    # Started by the first request, so CLI commands like seed-admin don't start it.
    @app.before_request
    def _start_health_checks():
        import health
        health.start(app)

    @app.template_filter('person')
    def person(name):
        """
        The first name and the initials of a user, for the top bar.
        User names are kept without spaces ("AdaLovelace"), so words are split at capitals.
        """
        words = re.findall(r'[A-Z][^A-Z\s]*|[^A-Z\s]+', name or '') or ['User']
        initials = words[0][0] + (words[-1][0] if len(words) > 1 else '')
        return {'first': words[0], 'initials': initials.upper()}

    # Make session info available to all templates
    @app.context_processor
    def inject_user():
        return {'current_user': session.get('portal_user'),
                'current_year': datetime.now().year,
                'access_help_url': app.config['ACCESS_HELP_URL'],
                # Asking for a new service project uses the same help desk form
                'service_project_request_url': app.config['SERVICE_PROJECT_REQUEST_URL'],
                'one_service_per_project': app.config['ONE_SERVICE_PER_PROJECT'],
                'web_service_review_url': app.config['WEB_SERVICE_REVIEW_URL'],
                'jira_ticket_url': app.config['JIRA_TICKET_URL'],
                'review_ticket_auto': jira_client.enabled()}

    # Create tables, and add columns introduced after a database was created
    with app.app_context():
        _upgrade_database()

    # CLI command to seed admin
    @app.cli.command('seed-admin')
    @click.argument('fabric_uuid')
    def seed_admin(fabric_uuid):
        """Create or promote a user to admin by FABRIC UUID."""
        user = User.query.filter_by(fabric_uuid=fabric_uuid).first()
        if user:
            user.role = 'admin'
            # Made admin by hand now: losing a FABRIC role no longer takes it away
            user.admin_from_fabric = False
            print(f"Promoted existing user '{user.username}' to admin.")
        else:
            user = User(
                fabric_uuid=fabric_uuid,
                username='admin',
                role='admin'
            )
            db.session.add(user)
            print(f"Created admin user with UUID: {fabric_uuid}")
        db.session.commit()

    # CLI command to verify the portal -> gateway connection
    @app.cli.command('check-gateway')
    def check_gateway():
        """Check gateway URL, TLS cert, IP allowlist and shared secret."""
        import gateway_client
        try:
            ok, detail = gateway_client.health()
        except gateway_client.GatewayError as e:
            ok, detail = False, str(e)
        print(('OK: ' if ok else 'FAILED: ') + str(detail))
        if not ok:
            raise SystemExit(1)

    return app


app = create_app()

if __name__ == '__main__':
    # Local testing only; deployments run Gunicorn. For debug mode use: flask --debug run
    app.run(host='127.0.0.1', port=5000)
