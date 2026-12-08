import hashlib
import secrets
from datetime import datetime, timezone

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for

from .. import timemachine as tm
from .. import login_store
from ..execution_pool import pool_manager

auth_bp = Blueprint("auth", __name__)


def code_hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def valid_student_no(value):
    return value.isascii() and value.isalnum() and 5 <= len(value) <= 20


def session_hash():
    return code_hash(session.get("session_id", ""))


def admin_session_valid():
    return bool(session.get("is_admin") and login_store.login_valid(session_hash(), "", "admin"))


def student_session_valid(exam_id, student):
    return bool(student and session.get("exam_id") == exam_id
                and login_store.login_valid(session_hash(), exam_id, student))


@auth_bp.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        ip = request.remote_addr or ""
        retry = login_store.admin_login_retry(ip)
        if retry:
            flash("Çok fazla giriş denemesi. Biraz bekleyip tekrar deneyin.")
            return render_template("login.html", instructor=True), 429, {"Retry-After": str(retry)}
        token = request.form.get("access_code", "")
        expected = current_app.config.get("ADMIN_LOGIN_TOKEN") or ""
        if expected and secrets.compare_digest(token.encode(), expected.encode()):
            login_store.admin_login_attempt(ip, success=True)
            login_store.revoke_login(session_hash())
            session.clear()
            session.permanent = True
            identifier = secrets.token_hex(32)
            login_store.open_login(code_hash(identifier), "", "admin", 12 * 3600)
            session.update(is_admin=True, role="admin", csrf_token=secrets.token_hex(32), session_id=identifier)
            return redirect(url_for("admin_bp.admin_dashboard"))
        login_store.admin_login_attempt(ip, success=False)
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
            if len(access_code) <= 64 and secrets.compare_digest(code_hash(access_code), expected) and roster and not roster["locked"]:
                info = {"no": student, "ad": roster["first_name"], "soyad": roster["last_name"],
                        "bolum": "", "sinif": "", "question": 1,
                        "timestamp": datetime.now(timezone.utc).isoformat()}
                previous = pool_manager.students.get(student)
                if previous:
                    info["question"] = previous["question"]
                pool_manager.add_student(student, info, ip=request.remote_addr)
                identifier = secrets.token_hex(32)
                login_store.open_login(code_hash(identifier), exam_id, student,
                                       max(0, pool_manager.remaining_seconds(student)) + 3600,
                                       ip_changed=bool(previous and previous["ip"] != request.remote_addr))
                session.clear()
                session.permanent = True
                session.update(user={"no": student, "ad": info["ad"], "soyad": info["soyad"]},
                               exam_id=exam_id, session_id=identifier)
                return redirect(url_for("index"))
        flash("Öğrenci numarası veya sınav erişim kodu geçersiz. Sınav başlayınca tekrar deneyin.")
        return render_template("login.html"), 401
    return render_template("login.html")


@auth_bp.get("/logout")
def logout():
    login_store.revoke_login(session_hash())
    session.clear()
    return redirect(url_for("auth.login"))
