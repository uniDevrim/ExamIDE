import os
import secrets

from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from .execution_pool import pool_manager
from .routes.admin_routes import admin_bp
from .routes.auth_routes import auth_bp
from .routes.client_routes import client_bp


def create_app(*, start_workers=True):
    app = Flask(__name__, static_folder="../frontend_client",
                template_folder="../frontend_client", static_url_path="")
    https_only = os.getenv("EXAMIDE_LAB_HTTPS") == "1"
    if os.getenv("EXAMIDE_TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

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
        return response

    @app.before_request
    def require_login():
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
            if session.get("exam_id") != pool_manager.exam_id or session["user"]["no"] not in pool_manager.students:
                session.clear()
                return redirect(url_for("auth.login"))
        return render_template("index.html", user=session["user"])

    return app
