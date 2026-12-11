import os
import secrets
from datetime import timedelta

from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from .execution_pool import pool_manager
from .routes.admin_routes import admin_bp
from .routes.auth_routes import admin_session_valid, auth_bp, student_session_valid
from .routes.client_routes import client_bp
from .telemetry import install as install_telemetry

CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self'; worker-src 'self' blob:; "
                           "style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                           "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'")
PERMISSIONS_POLICY = "camera=(), microphone=(), geolocation=(), payment=(), fullscreen=(self)"

def create_app(*, start_workers=True):
    app = Flask(__name__, static_folder="../frontend_client",
                template_folder="../frontend_client", static_url_path="")
    https_only = os.getenv("EXAMIDE_LAB_HTTPS") == "1"
    if os.getenv("EXAMIDE_TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    install_telemetry(app, trust_proxy=os.getenv("EXAMIDE_TRUST_PROXY") == "1")

    secret = os.getenv("SECRET_KEY", "")
    admin_code = os.getenv("EXAMIDE_ADMIN_TOKEN", "")
    if https_only and (len(secret) < 32 or len(admin_code) < 24 or secret == admin_code):
        raise ValueError("Configure a stable SECRET_KEY and a separate EXAMIDE_ADMIN_TOKEN for lab HTTPS")
    app.config.update(
        SECRET_KEY=secret or secrets.token_hex(32),
        ADMIN_LOGIN_TOKEN=admin_code,
        MAX_CONTENT_LENGTH=4 * 1024 * 1024,
        SESSION_COOKIE_NAME="my_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=https_only,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=25),
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    app.register_blueprint(client_bp, url_prefix="/api/client")
    app.register_blueprint(admin_bp, url_prefix="/api/admin")
    app.register_blueprint(auth_bp)

    pool_manager.initialize()
    if start_workers:
        pool_manager.launch_workers()

    @app.after_request
    def prevent_sensitive_caching(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        response.headers["Permissions-Policy"] = PERMISSIONS_POLICY
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.before_request
    def require_login():
        if session.get("is_admin") and not admin_session_valid():
            session.clear()
        if request.endpoint in {"static", "health"} or request.blueprint in {"auth", "admin_bp"}:
            return
        if session.get("is_admin") or "user" in session:
            return
        if request.path.startswith("/api/"):
            return jsonify(error="Öğrenci girişi gerekli.", code="student_login_required"), 401
        return redirect(url_for("auth.login"))

    @app.get("/healthz")
    def health():
        return "", 204

    @app.get("/")
    def index():
        if session.get("is_admin"):
            return redirect(url_for("admin_bp.admin_dashboard"))
        with pool_manager.lock:
            student = session["user"]["no"]
            if student not in pool_manager.students or not student_session_valid(pool_manager.exam_id, student):
                session.clear()
                return redirect(url_for("auth.login"))
        return render_template("index.html", user=session["user"])

    return app
