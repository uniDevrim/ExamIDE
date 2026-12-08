import hashlib
import secrets
from datetime import datetime, timezone

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for

from .. import timemachine as tm
from ..execution_pool import pool_manager

auth_bp = Blueprint("auth", __name__)


def code_hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def valid_student_no(value):
    return value.isascii() and value.isalnum() and 5 <= len(value) <= 20


@auth_bp.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        token = request.form.get("access_code", "")
        expected = current_app.config.get("ADMIN_LOGIN_TOKEN") or ""
        if expected and secrets.compare_digest(token.encode(), expected.encode()):
            session.clear()
            session.permanent = True
            session.update(is_admin=True, role="admin", csrf_token=secrets.token_hex(32))
            return redirect(url_for("admin_bp.admin_dashboard"))
        flash("Geçersiz yönetici kodu.")
        return render_template("login.html", instructor=True), 401
    return render_template("login.html", instructor=True)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("is_admin"):
        return redirect(url_for("admin_bp.admin_dashboard"))
    if request.method == "POST":
        student = request.form.get("ogrenci_no", "").strip()
        access_code = request.form.get("access_code", "").strip()
        with pool_manager.lock:
            pool_manager.refresh_state()
            exam_id = pool_manager.exam_id
            eligible = valid_student_no(student) and pool_manager.exam_state != "idle"
            roster = tm.roster_student(exam_id, student) if eligible else None
            expected = roster["code_hash"] if roster else "0" * 64
            if len(access_code) <= 64 and secrets.compare_digest(code_hash(access_code), expected) and roster:
                info = {"no": student, "ad": roster["first_name"], "soyad": roster["last_name"],
                        "bolum": "", "sinif": "", "question": 1,
                        "timestamp": datetime.now(timezone.utc).isoformat()}
                pool_manager.add_student(student, info, ip=request.remote_addr)
                session.clear()
                session.permanent = True
                session.update(user={"no": student, "ad": info["ad"], "soyad": info["soyad"]},
                               exam_id=exam_id)
                return redirect(url_for("index"))
        flash("Öğrenci numarası veya sınav erişim kodu geçersiz. Sınav başlayınca tekrar deneyin.")
        return render_template("login.html"), 401
    return render_template("login.html")


@auth_bp.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
