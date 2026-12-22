import os
import sys
import logging
from datetime import datetime, timedelta, timezone
from flask import Flask, request, jsonify, send_from_directory, session
from werkzeug.exceptions import NotFound
from flask_apscheduler import APScheduler
from flask_socketio import SocketIO
from flask_migrate import Migrate
import requests
import yaml
from dotenv import load_dotenv

from db_config import get_database_uri
from extensions import db
from sensolus_client_api import (
    SENSOLUS_BASE_URL,
    SENSOLUS_COOKIE_NAME,
    call_sensolus,
    make_sensolus_request,
)

# Get the project root (parent of backend folder)
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Load .env from project root (env vars take precedence over .env file)
load_dotenv(os.path.join(PROJECT_ROOT, '.env'))

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] [%(name)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    force=True,
)
logger = logging.getLogger("{{APP_NAME}}")
logger.setLevel(logging.INFO)

# Serve from 'frontend/dist' in production (Vite build output)
static_folder = os.path.join(PROJECT_ROOT, 'frontend', 'dist')
app = Flask(__name__, static_folder=static_folder)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')

# Database configuration
app.config['SQLALCHEMY_DATABASE_URI'] = get_database_uri()
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Flask-SQLAlchemy sets no pool defaults for Postgres. Without these, a connection
# that Postgres, PgBouncer or a NAT dropped while idle fails the next request that
# gets it (OperationalError: server closed the connection unexpectedly).
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,  # SELECT 1 on checkout; reconnects if the connection is dead
    'pool_recycle': 1800,   # replace connections older than 30 min, before idle timeouts hit
}

# Initialize extensions
db.init_app(app)
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

# Initialize Flask-Migrate
import models  # noqa: F401
migrations_dir = os.path.join(os.path.dirname(__file__), 'migrations')
Migrate(app, db, directory=migrations_dir)

MANAGER_AUTH_KEY = os.environ.get("MANAGER_AUTH_KEY")

# Manager-provided headers — typos in string literals silently 401, so route everything through these.
HEADER_MANAGER_AUTH = "X-Sensolus-Manager-Auth"
HEADER_SENSOLUS_AUTH = "X-Sensolus-Auth"

def _load_app_descriptor():
    """Load the single-source descriptor from the repo-root sensolus-app file.

    The same file is read by the manager from the git repo at registration time
    (its `build:` block drives the Jenkins pipeline) and baked into the image so
    this runtime endpoint serves identical content — no drift. The `build:`
    block is registration-only, so it's stripped from the runtime descriptor.
    """
    for name in ("sensolus-app.yaml", "sensolus-app.yml", "sensolus-app.json"):
        path = os.path.join(PROJECT_ROOT, name)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                descriptor = yaml.safe_load(f)  # safe_load also parses JSON
            descriptor.pop("build", None)
            logger.info("Loaded app descriptor from %s", name)
            return descriptor
    raise RuntimeError(
        f"No sensolus-app.(yaml|yml|json) found at {PROJECT_ROOT}"
    )


APP_DESCRIPTOR = _load_app_descriptor()


def _mask(value):
    """Mask a secret for logging — show length and first/last 2 chars only."""
    if not value:
        return "<empty>"
    if len(value) <= 4:
        return f"<len={len(value)} value=***>"
    return f"<len={len(value)} {value[:2]}...{value[-2:]}>"


def _deny(reason, **fields):
    """Log a manager-auth denial and also print to stderr so it cannot be
    silently swallowed by a misconfigured logging chain."""
    parts = " ".join(f"{k}={v}" for k, v in fields.items())
    msg = f"Manager auth denied: {reason} {parts}".strip()
    logger.warning(msg)
    print(f"[manager-auth] {msg}", file=sys.stderr, flush=True)


def require_manager_auth():
    """Return a 401 response if the request lacks a valid manager auth key."""
    presented = request.headers.get(HEADER_MANAGER_AUTH)
    common = dict(
        method=request.method,
        path=request.path,
        remote=request.remote_addr,
        presented=_mask(presented),
    )
    if not MANAGER_AUTH_KEY:
        _deny("MANAGER_AUTH_KEY env var is not set", **common)
        return jsonify({"error": "Manager auth not configured"}), 401
    if presented is None:
        _deny(
            f"{HEADER_MANAGER_AUTH} header missing",
            expected=_mask(MANAGER_AUTH_KEY),
            headers=",".join(request.headers.keys()),
            **common,
        )
        return jsonify({"error": "Unauthorized"}), 401
    if presented != MANAGER_AUTH_KEY:
        _deny(
            f"{HEADER_MANAGER_AUTH} value mismatch",
            expected=_mask(MANAGER_AUTH_KEY),
            **common,
        )
        return jsonify({"error": "Unauthorized"}), 401
    return None


@app.route('/.well-known/sensolus-app')
def app_descriptor():
    unauthorized = require_manager_auth()
    if unauthorized:
        return unauthorized
    return jsonify(APP_DESCRIPTOR)

# --- Background scheduler ---
scheduler = APScheduler()
scheduler.init_app(app)


@scheduler.task('interval', id='heartbeat', minutes=10)
def heartbeat():
    logger.info("Scheduled heartbeat: the background scheduler is alive and well.")


@app.route('/')
def index():
    return send_from_directory(app.static_folder, 'index.html')


@app.route('/assets/<path:filename>')
def serve_assets(filename):
    """Serve Vite build assets."""
    return send_from_directory(os.path.join(app.static_folder, 'assets'), filename)


# Paths the backend owns. Anything under them that does not match a route above is a
# genuine 404 and must say so: answering with the SPA shell would turn a typo'd API call
# into a page of HTML and hide the mistake.
_BACKEND_PREFIXES = ('api/', 'actions/', 'cards/', '.well-known/')


@app.route('/<path:path>')
def spa(path):
    """Serve the SPA shell for React Router paths (/devices, /widgets, ...).

    The router handles these in the browser, but a hard refresh, a bookmark or a shared
    link asks the server for them first. Without this they returned 404 in the container.
    Development never showed it: Vite serves its own fallback on :3000.
    """
    if path.startswith(_BACKEND_PREFIXES):
        return jsonify({'error': 'Not found'}), 404
    try:
        # A real file in frontend/dist (favicon.ico, robots.txt, ...) is served as itself.
        # send_from_directory rejects traversal out of the directory, so `path` is safe.
        return send_from_directory(app.static_folder, path)
    except NotFound:
        return send_from_directory(app.static_folder, 'index.html')


@app.route('/api/auth/check')
def check_auth():
    """Check if the user has a valid session cookie or stored API key."""
    token = request.cookies.get(SENSOLUS_COOKIE_NAME)
    stored_api_key = session.get('api_key')
    logger.info(f"Auth check: hasSessionToken={token is not None}, hasStoredApiKey={stored_api_key is not None}")
    return jsonify({
        "hasSessionToken": token is not None,
        "hasStoredApiKey": stored_api_key is not None
    })


@app.route('/api/auth/api-key', methods=['POST'])
def set_api_key():
    """Validate and save an API key in the session.

    Validates against /loginInfo so an invalid key is rejected before it gets stored.
    """
    body = request.get_json(silent=True) or {}
    api_key = (body.get('apiKey') or '').strip()
    if not api_key:
        return jsonify({"error": "API key is required"}), 400

    try:
        response = call_sensolus('GET', '/loginInfo', params={'apiKey': api_key}, timeout=10)
    except requests.exceptions.RequestException as e:
        logger.error(f"API key validation request failed: {e}")
        return jsonify({"error": f"Validation failed: {e}"}), 502

    if response.status_code in (401, 403):
        return jsonify({"error": "Invalid API key"}), 401
    if response.status_code >= 400:
        return jsonify({"error": f"Validation failed: HTTP {response.status_code}"}), 502

    session['api_key'] = api_key
    # Invalidate cached user identity — it'll be re-resolved on next favourites call
    session.pop('user_key', None)
    logger.info("API key validated and stored in session")
    return jsonify({"ok": True})


@app.route('/api/auth/api-key', methods=['DELETE'])
def clear_api_key():
    """Remove the stored API key from the session."""
    session.pop('api_key', None)
    session.pop('user_key', None)
    return jsonify({"ok": True})


@app.route('/api/loginInfo')
def get_login_info():
    """Get user login info and preferences (language, timezone, units)."""
    logger.info("=== GET /api/loginInfo ===")
    data, status_code = make_sensolus_request('/loginInfo')
    return jsonify(data), status_code


@app.route('/api/geozones')
def get_geozones():
    """Get all geozones for an organisation."""
    logger.info("=== GET /api/geozones ===")

    extra_params = {}
    org_id = request.args.get('orgId')
    if org_id:
        extra_params['orgId'] = org_id

    data, status_code = make_sensolus_request('/geozones', extra_params)
    return jsonify(data), status_code


@app.route('/api/site-maps')
def get_site_maps():
    """Get the site maps (floor plans) an organisation owns or has shared with it."""
    logger.info("=== GET /api/site-maps ===")

    extra_params = {}
    org_id = request.args.get('orgId')
    if org_id:
        extra_params['orgId'] = org_id

    data, status_code = make_sensolus_request('/site-maps', extra_params)

    # image.downloadUrl is relative to the platform host; make it absolute so
    # the browser loads it straight from Sensolus (the imageToken authorises it).
    if status_code == 200 and isinstance(data, list):
        platform_origin = SENSOLUS_BASE_URL.split('/rest/', 1)[0]
        for site_map in data:
            image = site_map.get('image') or {}
            url = image.get('downloadUrl')
            if url and url.startswith('/'):
                image['downloadUrl'] = f"{platform_origin}{url}"
    return jsonify(data), status_code


@app.route('/api/devices/byFilter', methods=['POST'])
def get_devices_by_filter():
    """Get devices by filter (e.g. organisation filter)."""
    logger.info("=== POST /api/devices/byFilter ===")

    extra_params = {}
    for param in ['fields']:
        val = request.args.get(param)
        if val is not None:
            extra_params[param] = val

    body = request.get_json()
    data, status_code = make_sensolus_request('/devices/byFilter', extra_params, method='POST', json_body=body)
    return jsonify(data), status_code


def _find_device(serial, fields):
    """The device with exactly this serial, as the caller's token sees it, or None.

    The IDENTIFIER filter matches serials and names partially, so keep only the exact
    serial. Returns (device or None, status code of the API call).
    """
    data, status_code = make_sensolus_request(
        '/devices/byFilter',
        {'fields': fields, 'includeCustomData': 'false', 'includeSubscriptionInfo': 'false',
         'includeProfileInfo': 'false'},
        method='POST',
        json_body={
            'maxResults': 100,
            'startIndex': 0,
            'filter': {'field': 'IDENTIFIER', 'value': serial, 'type': 'STRING',
                       'includedNull': False, 'includedNotNull': False},
        },
    )
    if status_code != 200 or not isinstance(data, dict):
        return None, status_code
    device = next((d for d in data.get('data') or [] if d.get('serial') == serial), None)
    return device, status_code


@app.route('/cards/<serial>/summary')
def card_summary(serial):
    """A Status card on the platform's asset page (sensolus-app.yaml, assetCards).

    The platform's backend calls this as the user who opened the asset: the user's
    token arrives as the session cookie, and make_sensolus_request forwards it. The
    API therefore returns the device only when that user may see it. The serial in
    the URL is a hint, never a permission: never answer from this app's own data for
    a serial the API did not return.

    Answer rows of plain text (at most 8), or 204 for "no card for this asset".
    Any other status, or an answer slower than 3 seconds, shows no card either.
    The platform shows the labels as they are: they are not translated.
    """
    device, status_code = _find_device(serial, 'serial,name,productName,status,lastSeenAlive')
    if status_code != 200:
        return jsonify({'error': 'Could not read the device'}), status_code
    if device is None:
        return '', 204
    status = device.get('status')
    rows = [
        {'label': 'Name', 'value': device.get('name') or device['serial']},
        {'label': 'Product', 'value': device.get('productName')},
        # "status": ok / warning / error draws a green, yellow or red tag; anything
        # else, or none, shows the value as plain text.
        {'label': 'Status', 'value': status, 'status': 'ok' if status == 'ACTIVE' else None},
        # An ISO 8601 time: the platform shows it in the user's time zone and language.
        {'label': 'Last seen', 'value': device.get('lastSeenAlive'), 'type': 'datetime'},
    ]
    # A row without a value would be dropped by the platform anyway.
    return jsonify({'rows': [r for r in rows if r['value'] not in (None, '')]})


LOCATIONIQ_KEY = os.environ.get('LOCATIONIQ_KEY', '')
MAPBOX_KEY = os.environ.get('MAPBOX_KEY', '')


@app.route('/api/config')
def app_config():
    """Runtime config served to the frontend. Lets one Docker image deploy
    across dev/demo/prod by reading keys from the container's env at request
    time instead of baking them into the bundle at build time."""
    return jsonify({
        'mapboxKey': MAPBOX_KEY,
        'locationiqKey': LOCATIONIQ_KEY,
    }), 200


@app.route('/api/geocode')
def geocode():
    """Proxy LocationIQ autocomplete to avoid CORS/domain restrictions."""
    q = request.args.get('q', '')
    if not q:
        return jsonify([]), 200

    try:
        response = requests.get(
            'https://eu1.locationiq.com/v1/autocomplete.php',
            params={'key': LOCATIONIQ_KEY, 'q': q},
            timeout=10
        )
        response.raise_for_status()
        return jsonify(response.json()), 200
    except requests.exceptions.RequestException as e:
        logger.error(f"Geocode error: {e}")
        return jsonify([]), 200


@app.route('/api/reverse-geocode')
def reverse_geocode():
    """Proxy LocationIQ reverse geocoding to avoid CORS/domain restrictions."""
    lat = request.args.get('lat', '')
    lng = request.args.get('lng', '')
    if not lat or not lng:
        return jsonify({'error': 'lat and lng are required'}), 400

    try:
        response = requests.get(
            'https://eu1.locationiq.com/v1/reverse',
            params={'key': LOCATIONIQ_KEY, 'lat': lat, 'lon': lng, 'format': 'json'},
            timeout=10
        )
        response.raise_for_status()
        return jsonify(response.json()), 200
    except requests.exceptions.RequestException as e:
        logger.error(f"Reverse geocode error: {e}")
        return jsonify({'error': 'Reverse geocode failed'}), 502


def _get_user_key():
    """
    Resolve a stable user key for favourites.
    Uses cached loginInfo from session. If not cached yet, fetches it.
    Priority: email > apiKeyName > hashed API key.
    """
    # Check if we already resolved and cached it
    cached = session.get('user_key')
    if cached:
        logger.debug(f"User key from cache: {cached}")
        return cached

    # Fetch loginInfo from Sensolus API
    logger.info("Resolving user key from loginInfo...")
    data, status = make_sensolus_request('/loginInfo')
    if status == 200:
        user_key = data.get('email') or data.get('username')
        if not user_key:
            # API key auth — use the key name if available
            user_key = data.get('apiKeyName')
        if user_key:
            logger.info(f"Resolved user key: {user_key}")
            session['user_key'] = user_key
            return user_key
        logger.warning(f"loginInfo returned 200 but no user identifier found: {list(data.keys())}")
    else:
        logger.warning(f"loginInfo returned status {status}: {data}")

    # Last resort: use the stored API key itself (hashed)
    import hashlib
    api_key = session.get('api_key', '')
    if api_key:
        user_key = f"apikey:{hashlib.sha256(api_key.encode()).hexdigest()[:16]}"
        logger.info(f"Falling back to hashed API key: {user_key}")
        session['user_key'] = user_key
        return user_key

    logger.warning("Could not resolve user key — no auth available")
    return None


@app.route('/api/favourites')
def get_favourites():
    """Get the serials of the current user's favourite devices."""
    logger.info("=== GET /api/favourites ===")
    try:
        from models import FavouriteDevice
        user_key = _get_user_key()
        if not user_key:
            logger.info("No user key — returning empty favourites")
            return jsonify([])
        favs = FavouriteDevice.query.filter_by(user_key=user_key).all()
        logger.info(f"Returning {len(favs)} favourites for {user_key}")
        return jsonify([f.serial for f in favs])
    except Exception as e:
        logger.exception(f"Error in get_favourites: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/favourites/<serial>', methods=['PUT'])
def add_favourite(serial):
    """Add a device to the current user's favourites."""
    logger.info(f"=== PUT /api/favourites/{serial} ===")
    try:
        from models import FavouriteDevice
        user_key = _get_user_key()
        if not user_key:
            logger.warning("Cannot add favourite — no user key")
            return jsonify({'error': 'Not authenticated'}), 401
        existing = FavouriteDevice.query.filter_by(user_key=user_key, serial=serial).first()
        if not existing:
            db.session.add(FavouriteDevice(user_key=user_key, serial=serial))
            db.session.commit()
            logger.info(f"Added favourite device {serial} for {user_key}")
        return jsonify({'serial': serial, 'favourite': True})
    except Exception as e:
        db.session.rollback()
        logger.exception(f"Error in add_favourite: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/favourites/<serial>', methods=['DELETE'])
def remove_favourite(serial):
    """Remove a device from the current user's favourites."""
    logger.info(f"=== DELETE /api/favourites/{serial} ===")
    try:
        from models import FavouriteDevice
        user_key = _get_user_key()
        if not user_key:
            logger.warning("Cannot remove favourite — no user key")
            return jsonify({'error': 'Not authenticated'}), 401
        fav = FavouriteDevice.query.filter_by(user_key=user_key, serial=serial).first()
        if fav:
            db.session.delete(fav)
            db.session.commit()
            logger.info(f"Removed favourite device {serial} for {user_key}")
        return jsonify({'serial': serial, 'favourite': False})
    except Exception as e:
        db.session.rollback()
        logger.exception(f"Error in remove_favourite: {e}")
        return jsonify({'error': str(e)}), 500


def _parse_timestamp(value):
    """A platform timestamp (ISO 8601, 'Z' for UTC) as an aware datetime, or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# POST /devices/byFilter returns at most this many devices per call.
DEVICE_PAGE_SIZE = 5000


def _fetch_all_devices(api_key, fields):
    """Every device the key sees, one page at a time.

    An IDENTIFIER filter with an empty value matches all of them. The include* flags
    leave out what the caller doesn't read, which spares the platform the work.
    """
    devices = []
    while True:
        response = call_sensolus(
            'POST',
            '/devices/byFilter',
            params={
                'apiKey': api_key,
                'fields': fields,
                'includeCustomData': 'false',
                'includeSubscriptionInfo': 'false',
                'includeProfileInfo': 'false',
                'includeLocationData': 'false',
            },
            json={
                'maxResults': DEVICE_PAGE_SIZE,
                'startIndex': len(devices),
                'filter': {'field': 'IDENTIFIER', 'value': '', 'type': 'STRING',
                           'includedNull': False, 'includedNotNull': False},
            },
            timeout=60,
        )
        response.raise_for_status()
        page = response.json()
        batch = page.get('data') or []
        devices.extend(batch)
        if not batch or len(devices) >= page.get('count', 0):
            return devices


@app.route('/actions/daily-summary', methods=['POST'])
def daily_summary():
    """The one scheduled action sensolus-app.yaml declares (scheduledActions).

    The platform calls it once a day, through the Agent Manager, with a read-only key
    of the organisation that added the app (X-Sensolus-Auth). It counts that
    organisation's devices and how many reported in the last 24 hours, and logs the
    result: the shape of a real job (a report, an alert, a sync), not one in itself.
    Test it from the Agent Manager's Descriptor tab.
    """
    unauthorized = require_manager_auth()
    if unauthorized:
        return unauthorized

    api_key = request.headers.get(HEADER_SENSOLUS_AUTH)
    if not api_key:
        return jsonify({"error": f"Missing {HEADER_SENSOLUS_AUTH} header"}), 400

    logger.info("=== POST /actions/daily-summary ===")
    try:
        devices = _fetch_all_devices(api_key, 'serial,lastSeenAlive')
    except requests.exceptions.RequestException as e:
        logger.exception(f"Failed to fetch devices: {e}")
        return jsonify({"error": f"Failed to fetch devices: {e}"}), 502

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    seen = 0
    for device in devices:
        seen_at = _parse_timestamp(device.get('lastSeenAlive'))
        if seen_at and seen_at > since:
            seen += 1
    summary = {
        'devices': len(devices),
        'seenLast24h': seen,
        'generatedAt': datetime.now(timezone.utc).isoformat(),
    }
    logger.info(f"Daily summary: {summary}")
    return jsonify(summary)


def bootstrap():
    """Create the database, apply migrations and start the scheduler — once
    per process.

    This runs at import, not under `if __name__ == '__main__'`: in the
    container gunicorn imports `app:app` (see the Dockerfile CMD), so a
    __main__-only bootstrap would never fire and the app would serve against a
    database with no tables and no scheduler.
    """
    from init_db import ensure_database, run_migrations
    # Two steps, each allowed to fail on its own: a failed database check must not
    # keep the migrations from running.
    try:
        ensure_database()
    except Exception as e:
        logger.warning(f"Could not check or create the database: {e}")
    try:
        # Pass the app: letting init_db re-import this module would run every
        # module-level statement a second time.
        run_migrations(app)
    except Exception as e:
        logger.warning(f"Migrations skipped: {e}")
    scheduler.start()


# `flask db migrate` builds the app to read its models — bootstrapping there
# would run the very migrations the command is about to write. The marker lives
# on `extensions` rather than in this module's globals so that it survives this
# module being imported under more than one name in the same process.
_UNDER_FLASK_CLI = os.path.basename(sys.argv[0]).startswith('flask')
import extensions  # noqa: E402

if not _UNDER_FLASK_CLI and not getattr(extensions, 'bootstrapped', False):
    extensions.bootstrapped = True
    bootstrap()


# There is deliberately no `if __name__ == '__main__'` block. This module is
# never an entry point: gunicorn imports `app:app` in development and in the
# container alike (backend/gunicorn.conf.py, which ./start-backend.sh and the
# Dockerfile CMD both use). `python app.py` would start Flask's development
# server, which is what shipped an unbootable image once already (STIC-16081) —
# removing the path removes the mistake.
