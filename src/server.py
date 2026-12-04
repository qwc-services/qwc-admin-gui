import importlib
import os
import re
import time
import urllib.parse
from shutil import copyfile

import requests
from flask import (
    Flask,
    Response,
    abort,
    json,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    stream_with_context,
)
from flask_bootstrap import Bootstrap5
from flask_mail import Mail
from flask_wtf.csrf import CSRFProtect
from qwc_services_core.auth import auth_manager, get_identity, optional_auth
from qwc_services_core.database import DatabaseEngine
from qwc_services_core.runtime_config import RuntimeConfig
from qwc_services_core.tenant_handler import TenantHandler, TenantPrefixMiddleware, TenantSessionInterface

from access_control import AccessControl
from controllers import (
    GroupsController,
    PermissionsController,
    RegistrableGroupsController,
    RegistrationRequestsController,
    ResourcesController,
    RolesController,
    UsersController,
)
from utils import i18n

SKIP_LOGIN = os.environ.get('SKIP_LOGIN', 'False').lower() == 'true'

# Flask application
app = Flask(__name__, template_folder='.')

jwt = auth_manager(app)
app.secret_key = app.config['JWT_SECRET_KEY']

app.config['BOOTSTRAP_SERVE_LOCAL'] = True
app.config['QWC_GROUP_REGISTRATION_ENABLED'] = os.environ.get(
    'GROUP_REGISTRATION_ENABLED', 'True').lower() == 'true'
app.config['IDLE_TIMEOUT'] = os.environ.get('IDLE_TIMEOUT', 0)

# JWT CSRF protection conflicts with WTF CSRF protection
app.config['JWT_COOKIE_CSRF_PROTECT'] = False
app.config['WTF_CSRF_SSL_STRICT'] = os.environ.get(
    'WTF_CSRF_SSL_STRICT', 'True').lower() == 'true'

# enable CSRF protection
csrf = CSRFProtect(app)
# load Bootstrap extension
Bootstrap5(app)


# Setup mailer
def mail_config_from_env(app):
    app.config['MAIL_SERVER'] = os.environ.get('MAIL_SERVER', '127.0.0.1')
    app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME')
    app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD')
    app.config['MAIL_PORT'] = int(os.environ.get('MAIL_PORT', 25))
    app.config['MAIL_USE_TLS'] = os.environ.get(
        'MAIL_USE_TLS', 'False').lower() == 'true'
    app.config['MAIL_USE_SSL'] = os.environ.get(
        'MAIL_USE_SSL', 'False').lower() == 'true'
    app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_DEFAULT_SENDER')
    app.config['MAIL_DEBUG'] = int(os.environ.get('MAIL_DEBUG', app.debug))
    app.config['MAIL_MAX_EMAILS'] = os.environ.get('MAIL_MAX_EMAILS')
    app.config['MAIL_SUPPRESS_SEND'] = os.environ.get(
        'MAIL_SUPPRESS_SEND', str(app.testing)).lower() == 'true'
    app.config['MAIL_ASCII_ATTACHMENTS'] = os.environ.get(
        'MAIL_ASCII_ATTACHMENTS', 'False').lower() == 'true'


mail_config_from_env(app)
mail = Mail(app)

tenant_handler = TenantHandler(app.logger)
app.wsgi_app = TenantPrefixMiddleware(app.wsgi_app)
app.session_interface = TenantSessionInterface()

db_engine = DatabaseEngine()

def public_route(func):
    func.is_public = True
    return func

class TenantConfigHandler:
    def __init__(self, tenant, db_engine, logger):
        self.tenant = tenant
        self._db_engine = db_engine
        self.logger = logger

        config_handler = RuntimeConfig("adminGui", logger, 'qwc-admin-gui.json')
        self._config = config_handler.tenant_config(tenant)

    def config(self):
        return self._config

    def db_engine(self):
        return self._db_engine

    def conn_str(self):
        return self._config.get('db_url')

    def qwc_config_schema(self):
        return self._config.get('qwc_config_schema')


def handler():
    tenant = tenant_handler.tenant()
    handler = tenant_handler.handler('adminGui', 'handler', tenant)
    if handler is None:
        handler = tenant_handler.register_handler(
            'handler', tenant,
            TenantConfigHandler(tenant, db_engine, app.logger))
    return handler


def auth_path_prefix():
    tenant = tenant_handler.tenant()
    config_handler = RuntimeConfig("adminGui", app.logger, 'qwc-admin-gui.json')
    config = config_handler.tenant_config(tenant)
    auth_path = config.get('auth_service_url')
    return app.session_interface.tenant_path_prefix().rstrip("/") + "/" + auth_path.lstrip("/")


# create controllers (including their routes)
UsersController(app, handler, mail)
GroupsController(app, handler)
RolesController(app, handler)
ResourcesController(app, handler)
PermissionsController(app, handler)
if app.config.get('QWC_GROUP_REGISTRATION_ENABLED'):
    RegistrableGroupsController(app, handler)
    RegistrationRequestsController(app, handler, mail)

access_control = AccessControl(handler, app.logger)


plugins_loaded = False
@app.before_request
def load_plugins():
    global plugins_loaded
    if not plugins_loaded:
        # HACK to work around
        #     The setup method 'add_url_rule' can no longer be called on the application.
        #     It has already handled its first request, any changes will not be applied consistently.
        # From the flask code, before_request is called immediately after _got_first_request=True, so
        # there should be no harm clearing the flag again temporarily
        app._got_first_request = False
        plugins_loaded = True
        app.config['PLUGINS'] = []
        for plugin in handler().config().get("plugins"):
            app.logger.info(f"Loading plugin '{plugin}'")
            try:
                mod = importlib.import_module("plugins." + plugin)
                mod.load_plugin(app, handler)
                app.config['PLUGINS'].append({"id": plugin, "name": mod.name})
            except Exception as e:
                app.logger.warning(f"Could not load plugin {plugin}: {e}")
        app._got_first_request = True


@app.before_request
@optional_auth
def assert_admin_role():
    view_func = app.view_functions.get(request.endpoint) if request.endpoint else None
    if view_func and getattr(view_func, "is_public", False):
        return

    identity = get_identity()
    app.logger.debug(f"Access with identity {identity}")
    if not access_control.is_admin(identity):
        if SKIP_LOGIN:
            # Allow access without login
            app.logger.info(f"Login skipped for user {identity}")
        else:
            app.logger.info(f"Access denied for user {identity}")
            prefix = auth_path_prefix()
            if identity:
                # Already logged in, but not with admin role
                config = handler().config()
                admin_gui_title = config.get('admin_gui_title') or i18n('interface.main.title')
                favicon = config.get('favicon')
                return render_template(
                    'templates/access_denied.html',
                    admin_gui_title=admin_gui_title,
                    favicon=favicon,
                    i18n=i18n,
                    login_url=prefix + f'/logout?url={request.url}'
                )
            else:
                return redirect(prefix + f'/login?url={request.url}')


@app.route('/logout')
def logout():
    prefix = auth_path_prefix()
    return redirect(f'{prefix}/logout?url=' + request.url.replace("/logout", ""))

def home_modules(config):
    """ Return the enabled home page modules, in display order """
    have_config_generator = bool(config.get("config_generator_service_url"))
    have_qgis_server = bool(config.get("default_qgis_server_url"))
    solr_index_update_enabled = bool(config.get('solr_service_url'))

    modules = [
        {'id': 'config_generator', 'enabled': have_config_generator},
        {'id': 'qgis_server', 'enabled': have_qgis_server},
        {'id': 'solr', 'enabled': solr_index_update_enabled},
    ]
    return [module for module in modules if module['enabled']]


# routes
@app.route('/')
def home():
    config = handler().config()
    admin_gui_title = config.get('admin_gui_title') or i18n('interface.main.title')
    admin_gui_subtitle = config.get('admin_gui_subtitle') or i18n('interface.main.subtitle')
    favicon = config.get('favicon')
    return render_template(
        'templates/home.html',
        admin_gui_title=admin_gui_title,
        admin_gui_subtitle=admin_gui_subtitle,
        favicon=favicon,
        modules=home_modules(config), i18n=i18n
    )


@app.route('/pluginstatic/<plugin>/<filename>')
def plugin_static(plugin, filename):
    """ Return assets from plugins """
    return send_from_directory(
        os.path.join("plugins", plugin, "static"), filename)


def proxy_config_generator(endpoint):
    current_handler = handler()
    req_url = current_handler.config().get("config_generator_service_url").rstrip('/') + endpoint

    params = {
        "tenant": current_handler.tenant,
    }
    response = requests.get(req_url, params=params|request.args)
    return Response(
        response.content,
        status=response.status_code,
        content_type=response.headers.get('Content-Type')
    )

@app.route('/generate_configs')
def generate_configs_start():
    return proxy_config_generator("/generate_configs")

@app.route('/generate_configs_cancel')
def generate_configs_cancel():
    return proxy_config_generator("/generate_configs_cancel")

@app.route('/generate_configs_status')
def generate_configs_status():
    return proxy_config_generator("/generate_configs_status")


@app.route('/qgis_server_logs', methods=['POST'])
def qgis_server_logs():
    """ Return qgis server logs """

    current_handler = handler()
    default_qgis_server_url = current_handler.config().get("default_qgis_server_url").rstrip('/')
    ows_prefix = current_handler.config().get("ows_prefix").rstrip('/')
    if default_qgis_server_url.endswith(ows_prefix):
        default_qgis_server_url = default_qgis_server_url[:-len(ows_prefix)]

    params = {
        "n": request.args.get('qgis_server_log_lines', '100')
    }
    response = requests.post(
        urllib.parse.urljoin(default_qgis_server_url, "logs"),
        params=params
    )

    def colorize(line):
        if line[9:16] == "WARNING":
            return f'<b style="color: orange">{line}</b>'
        elif line[9:17] == "CRITICAL" or line.startswith("Traceback"):
            return f'<b style="color: red">{line}</b>'
        else:
            return line
    text = "\n".join(map(colorize, response.text.split("\n")))

    return (text, response.status_code)

@app.route('/update_solr_index', methods=['POST'])
def update_solr_index():
    """Update Solr index for a tenant."""
    config = handler().config()
    tenant = handler().tenant

    solr_service_url = config.get('solr_service_url')
    if not solr_service_url:
        abort(404, "Missing config for 'solr_service_url'")

    # get DataImportHandler for tenant
    solr_tenant_dih = config.get('solr_tenant_dih')
    if not solr_tenant_dih:
        abort(500, "Missing config for 'solr_tenant_dih'")

    # get optional source DataImportHandler config file for tenant
    solr_tenant_dih_config_file = config.get('solr_tenant_dih_config_file')
    # get optional target path for Solr configs
    solr_config_path = config.get('solr_config_path')

    if solr_tenant_dih_config_file and solr_config_path:
        try:
            # copy tenant config file to Solr configs dir
            file_name = os.path.basename(solr_tenant_dih_config_file)
            app.logger.info(f"Updating Solr config file '{file_name}' for tenant '{tenant}'")
            copyfile(
                solr_tenant_dih_config_file,
                os.path.join(solr_config_path, file_name)
            )
        except Exception as e:
            msg = f"Could not copy Solr tenant config:\n{e}"
            app.logger.error(msg)
            abort(500, msg)

    try:
        timeout = config.get('proxy_timeout')

        # clear search index for tenant
        url = urllib.parse.urljoin(solr_service_url, "update?commitWithin=1000")
        data = {'delete': {'query': f"tenant:{tenant}"}}
        headers = {'content-type': 'application/json'}
        app.logger.info(f"Clearing Solr search index for tenant '{tenant}'")
        response = requests.post(
            url, data=json.dumps(data), headers=headers, timeout=timeout
        )
        if response.status_code != 200:
            abort(
                response.status_code,
                f"Could not clear Solr search index:\n{response.text}"
            )

        # wait until index has been cleared
        solr_update_check_max_retries = config.get('solr_update_check_max_retries')
        solr_update_check_wait = config.get('solr_update_check_wait')
        num_found = -1
        for _i in range(solr_update_check_max_retries):
            time.sleep(solr_update_check_wait)

            # send dummy query with tenant filter
            url = urllib.parse.urljoin(
                solr_service_url,
                f"select?omitHeader=true&q=tenant:{tenant}&rows=0"
            )
            app.logger.info(f"Checking result count for tenant '{tenant}'")
            response = requests.get(url, timeout=timeout)

            # check if result count is 0
            num_found = json.loads(response.text) \
                .get('response', {}).get('numFound', -1)
            if num_found == 0:
                break

        if num_found != 0:
            abort(500, f"Solr search index could not be cleared ({num_found} results)")

        # update search index for tenant
        url = urllib.parse.urljoin(solr_service_url, f"{solr_tenant_dih}?command=full-import&clean=false")
        app.logger.info(f"Updating Solr search index for '{solr_tenant_dih}' for tenant '{tenant}'")
        response = requests.get(url, timeout=timeout)
        if response.status_code != 200:
            abort(response.status_code, f"Could not create Solr search index:\n{response.text}")

        # wait until index has been updated
        for _i in range(solr_update_check_max_retries):
            time.sleep(solr_update_check_wait)

            # check status for tenant
            url = urllib.parse.urljoin(solr_service_url, f"{solr_tenant_dih}?command=status")
            app.logger.info(f"Checking Solr status for tenant '{tenant}'")
            response = requests.get(url, timeout=timeout)

            status_response = json.loads(response.text)
            status = status_response.get('status')
            if status == 'idle':
                import_failed = 'Full Import failed' in status_response.get(
                    'statusMessages', {}
                )
                if not import_failed:
                    msg = f"Solr search index for tenant '{tenant}' has been successfully updated"
                    app.logger.info(msg)
                    return msg
                else:
                    abort(500, "Solr full import failed. Check Solr logs for errors.")

        # if still updating
        return f"Started Solr search index update for tenant '{tenant}'"
    except Exception as e:
        msg = f"Could not update Solr search index:\n{e}"
        app.logger.error(msg)
        abort(500, msg)


@app.route("/proxy", methods=['GET', 'POST', 'PUT', 'DELETE'])
def proxy():
    """Proxy for calling whitelisted internal services.

    Parameter:
        url: Target URL
    """
    url = request.args.get('url')
    current_handler = handler()

    PROXY_URL_WHITELIST = current_handler.config().get("proxy_url_whitelist")

    # check if URL is in whitelist
    url_permitted = False
    for expr in PROXY_URL_WHITELIST:
        if re.match(expr, url):
            url_permitted = True
            break
    if not url_permitted:
        app.logger.info(f"Proxy forbidden for URL '{url}'")
        abort(403)

    # settings for proxy to internal services
    PROXY_TIMEOUT = current_handler.config().get("proxy_timeout")

    # forward request
    if request.method == 'GET':
        res = requests.get(url, stream=True, timeout=PROXY_TIMEOUT)
    elif request.method == 'POST':
        headers = {'content-type': request.headers['content-type']}
        res = requests.post(url, stream=True, timeout=PROXY_TIMEOUT,
                            data=request.get_data(), headers=headers)
    elif request.method == 'PUT':
        headers = {'content-type': request.headers['content-type']}
        res = requests.put(url, stream=True, timeout=PROXY_TIMEOUT,
                           data=request.get_data(), headers=headers)
    elif request.method == 'DELETE':
        res = requests.delete(url, stream=True, timeout=PROXY_TIMEOUT)
    else:
        raise RuntimeError("Invalid operation")
    response = Response(stream_with_context(res.iter_content(chunk_size=1024)),
                        status=res.status_code)
    response.headers['content-type'] = res.headers['content-type']
    return response

""" service info endpoint """
@app.route("/service_info")
@public_route
def service_info():
    return jsonify({
        "name": "adminGui"
    })

""" schema endpoint """
@app.route("/schema.json")
@public_route
def config_schema():
    with open(RuntimeConfig.schema_path('qwc-admin-gui.json')) as fh:
        return jsonify(json.load(fh))

""" config validation endpoint """
@app.route("/validate_config", methods=['POST'])
@public_route
@csrf.exempt
def validate_config():
    handler = RuntimeConfig("adminGui", app.logger, 'qwc-admin-gui.json')
    config = request.get_json()
    if config is None:
        return jsonify({"errors": "Invalid or missing JSON payload"}), 400

    return jsonify(handler.validate(config))

""" readyness probe endpoint """
@app.route("/ready", methods=['GET'])
@public_route
def ready():
    return jsonify({"status": "OK"})


""" liveness probe endpoint """
@app.route("/healthz", methods=['GET'])
@public_route
def healthz():
    return jsonify({"status": "OK"})


# local webserver
if __name__ == '__main__':
    print("Starting QWC Admin GUI...")
    from flask_cors import CORS
    CORS(app)
    app.run(host='localhost', port=os.environ.get("FLASK_RUN_PORT", 5000), debug=True)
