from flask import (
    Blueprint,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required
from werkzeug.security import generate_password_hash

from app import db
from app.models import AuditLog, User
from app.services import get_rental_settings, log_audit, role_required

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/staff", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def staff():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "").strip()

        if not username or not full_name or not password:
            flash("All fields are required to create staff.", "danger")
            return redirect(url_for("admin.staff"))

        if User.query.filter_by(username=username).first():
            flash("Username already exists.", "danger")
            return redirect(url_for("admin.staff"))

        user = User(
            username=username,
            full_name=full_name,
            role="Staff",
            password_hash=generate_password_hash(password),
        )
        db.session.add(user)
        db.session.flush()
        log_audit(
            current_user.id,
            "Staff Created",
            target_type="User",
            target_id=user.id,
            details=f"Created staff user {user.username}",
        )
        db.session.commit()
        flash("Staff account created.", "success")
        return redirect(url_for("admin.staff"))

    staff_users = (
        User.query.filter_by(role="Staff")
        .order_by(User.is_active.desc(), User.created_at.desc())
        .all()
    )
    return render_template("admin/staff.html", staff_users=staff_users)


@admin_bp.route("/staff/<int:user_id>/delete", methods=["POST"])
@login_required
@role_required("Admin")
def delete_staff(user_id):
    user = User.query.get_or_404(user_id)
    if user.role != "Staff":
        flash("Only staff users can be removed.", "danger")
        return redirect(url_for("admin.staff"))

    user.is_active = False
    log_audit(
        current_user.id,
        "Staff Removed",
        target_type="User",
        target_id=user.id,
        details=f"Disabled staff user {user.username}",
    )
    db.session.commit()
    flash("Staff account removed.", "success")
    return redirect(url_for("admin.staff"))


@admin_bp.route("/audit")
@login_required
@role_required("Admin")
def audit():
    logs = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(300).all()
    return render_template("admin/audit.html", logs=logs)


@admin_bp.route("/rental-settings", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def rental_settings():
    settings = get_rental_settings()

    if request.method == "POST":
        try:
            minimal_rental_days = int(request.form.get("minimal_rental_days") or 1)
            delay_cost_per_day = float(request.form.get("delay_cost_per_day") or 0)
        except ValueError:
            flash("Minimal days and delay cost must be numeric.", "danger")
            return redirect(url_for("admin.rental_settings"))

        if minimal_rental_days <= 0:
            flash("Minimal rental days must be at least 1.", "danger")
            return redirect(url_for("admin.rental_settings"))
        if delay_cost_per_day < 0:
            flash("Delay cost per day cannot be negative.", "danger")
            return redirect(url_for("admin.rental_settings"))

        selected_weekdays = request.form.getlist("unavailable_weekdays")
        weekday_values = []
        for value in selected_weekdays:
            try:
                day = int(value)
            except ValueError:
                continue
            if 0 <= day <= 6:
                weekday_values.append(str(day))

        settings.minimal_rental_days = minimal_rental_days
        settings.delay_cost_per_day = delay_cost_per_day
        settings.unavailable_weekdays = ",".join(sorted(set(weekday_values), key=int))
        settings.auto_apply_delay_cost = bool(request.form.get("auto_apply_delay_cost"))
        settings.allow_backdated_delivery = bool(
            request.form.get("allow_backdated_delivery")
        )

        log_audit(
            current_user.id,
            "Rental Settings Updated",
            target_type="System",
            details=(
                f"min_days={settings.minimal_rental_days}, "
                f"delay={settings.delay_cost_per_day}, "
                f"blocked={settings.unavailable_weekdays or '-'}"
            ),
        )
        db.session.commit()
        flash("Rental settings updated.", "success")
        return redirect(url_for("admin.rental_settings"))

    weekdays = [
        (0, "Monday"),
        (1, "Tuesday"),
        (2, "Wednesday"),
        (3, "Thursday"),
        (4, "Friday"),
        (5, "Saturday"),
        (6, "Sunday"),
    ]
    return render_template(
        "admin/rental_settings.html",
        settings=settings,
        weekdays=weekdays,
    )


@admin_bp.route("/backup")
@login_required
@role_required("Admin")
def backup():
    database_path = db.engine.url.database
    if not database_path:
        flash("Database path not found.", "danger")
        return redirect(url_for("dashboard.index"))

    log_audit(current_user.id, "Database Backup Downloaded", target_type="System")
    db.session.commit()
    return send_file(
        database_path,
        as_attachment=True,
        download_name="neraa-backup.sqlite3",
        mimetype="application/octet-stream",
    )
