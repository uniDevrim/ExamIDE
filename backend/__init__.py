from flask import Flask, render_template, request, session, redirect, url_for
from flask_cors import CORS
from backend.routes.client_routes import client_bp
from backend.routes.admin_routes import admin_bp
from backend.routes.auth_routes import auth_bp
from backend.execution_pool import pool_manager
import os
import secrets
from werkzeug.middleware.proxy_fix import ProxyFix

def create_app(*, start_workers=True):
    app = Flask(__name__, 
                static_folder='../frontend_client', 
                template_folder='../frontend_client',
                static_url_path='')
    
    # Nginx overwrites these two forwarding headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    
    # Restrict CORS to configured BASE_URL and localhost ports
    base_url = os.getenv('BASE_URL', 'http://localhost')
    allowed_origins = [base_url, "http://127.0.0.1:5000", "http://localhost:5000", "http://127.0.0.1", "http://localhost"]
    CORS(app, resources={r"/api/*": {"origins": allowed_origins}}, supports_credentials=True)

    app.config['SECRET_KEY'] = os.getenv('SECRET_KEY') or secrets.token_hex(32)
    app.config['MAX_CONTENT_LENGTH'] = 4 * 1024 * 1024
    app.config['SESSION_COOKIE_NAME'] = 'my_session'
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax' 
    app.config['SESSION_COOKIE_SECURE'] = False

    app.register_blueprint(client_bp, url_prefix='/api/client')
    app.register_blueprint(admin_bp, url_prefix='/api/admin')
    app.register_blueprint(auth_bp)

    pool_manager.initialize()
    if start_workers:
        pool_manager.launch_workers()

    @app.after_request
    def prevent_sensitive_caching(response):
        if request.endpoint != 'static':
            response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.before_request
    def require_login():
        if request.endpoint == 'static':
            return

        exempt_endpoints = ['auth.login', "static"]

        if 'user' not in session and not session.get('is_admin'):
            if request.endpoint not in exempt_endpoints:
                if request.blueprint != 'auth':
                    # API routes get a JSON 401 — not an HTML redirect
                    if request.path.startswith('/api/'):
                        from flask import jsonify
                        return jsonify({"error": "Unauthorized"}), 401
                    return redirect(url_for('auth.login'))

    @app.route('/')
    def index():
        return render_template("index.html", user=session.get('user'))

    return app
