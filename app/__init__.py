import os
from datetime import datetime

from flask import Flask, current_app, render_template
from flask_login import LoginManager, login_user
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError, ProgrammingError
from werkzeug.security import check_password_hash, generate_password_hash

from config import Config

db = SQLAlchemy()
login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message_category = "warning"


@event.listens_for(Engine, "connect")
def sqlite_compatibility_pragmas(dbapi_connection, connection_record):
    module_name = dbapi_connection.__class__.__module__
    if "sqlite3" not in module_name:
        return
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=OFF")
        cursor.execute("PRAGMA synchronous=OFF")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()
    except Exception:
        # Avoid hard-failing startup if pragma cannot be applied.
        pass


def create_app(config_object=Config):
    app = Flask(__name__, instance_relative_config=True)
    os.makedirs(app.instance_path, exist_ok=True)
    app.config.from_object(config_object)

    db.init_app(app)
    login_manager.init_app(app)

    register_blueprints(app)
    ensure_core_routes(app)
    register_error_handlers(app)

    with app.app_context():
        initialize_database()

    return app


def ensure_core_routes(app):
    existing_rules = {rule.rule for rule in app.url_map.iter_rules()}

    if "/login" not in existing_rules:
        from flask import flash, redirect, render_template, request, url_for

        @app.route("/login", methods=["GET", "POST"])
        def login_fallback():
            from app.models import User

            if request.method == "POST":
                username = request.form.get("username", "").strip()
                password = request.form.get("password", "")
                user = User.query.filter_by(username=username).first()

                valid_password = False
                if user and user.password_hash:
                    try:
                        valid_password = check_password_hash(user.password_hash, password)
                    except ValueError:
                        valid_password = False

                if user and valid_password and user.is_active:
                    login_user(user)
                    return redirect(url_for("dashboard.index"))

                flash("Invalid username or password.", "danger")

            return render_template("auth/login.html")

    existing_rules = {rule.rule for rule in app.url_map.iter_rules()}
    if "/" not in existing_rules:
        from flask import redirect, url_for

        @app.route("/")
        def root_fallback():
            return redirect(url_for("auth.login" if "auth.login" in app.view_functions else "login_fallback"))


def register_blueprints(app):
    from app.routes.admin import admin_bp
    from app.routes.auth import auth_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.orders import orders_bp
    from app.routes.products import products_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(products_bp)
    app.register_blueprint(orders_bp)
    app.register_blueprint(admin_bp)


def register_error_handlers(app):
    @app.errorhandler(403)
    def forbidden(error):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def internal_error(error):
        current_app.logger.exception("Unhandled internal server error: %s", error)
        try:
            db.session.rollback()
        except Exception:
            pass
        return render_template("errors/500.html"), 500


def initialize_database():
    from app.models import User

    try:
        prepare_database()
    except (OperationalError, ProgrammingError):
        db.session.rollback()
        if not reset_database_file():
            raise
        prepare_database()

    # Startup health check to fail fast if schema is broken.
    _ = User.query.limit(1).all()


def prepare_database():
    db.create_all()
    ensure_schema_compatibility()
    seed_admin_user()
    db.session.commit()


def seed_admin_user():
    from app.models import User

    admin = User.query.filter_by(username="admin").first()
    if not admin:
        admin = User(
            username="admin",
            full_name="System Administrator",
            role="Admin",
            is_active=True,
            password_hash=generate_password_hash("admin123"),
        )
        db.session.add(admin)
        return

    changed = False
    if not admin.full_name:
        admin.full_name = "System Administrator"
        changed = True
    if admin.role != "Admin":
        admin.role = "Admin"
        changed = True
    if admin.is_active is False:
        admin.is_active = True
        changed = True

    if not admin.password_hash:
        admin.password_hash = generate_password_hash("admin123")
        changed = True
    else:
        try:
            check_password_hash(admin.password_hash, "admin123")
        except Exception:
            admin.password_hash = generate_password_hash("admin123")
            changed = True

    if changed:
        db.session.add(admin)


def reset_database_file():
    db_path = db.engine.url.database
    if not db_path:
        return False

    try:
        db.session.remove()
    except Exception:
        pass
    try:
        db.engine.dispose()
    except Exception:
        pass

    if os.path.exists(db_path):
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        target = f"{db_path}.broken-{timestamp}"
        try:
            os.replace(db_path, target)
        except OSError:
            return False

    journal = f"{db_path}-journal"
    if os.path.exists(journal):
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        try:
            os.replace(journal, f"{journal}.broken-{timestamp}")
        except OSError:
            pass
    return True


def ensure_schema_compatibility():
    if db.engine.dialect.name != "sqlite":
        return

    required_columns = {
        "user": {
            "full_name": "TEXT NOT NULL DEFAULT ''",
            "password_hash": "TEXT NOT NULL DEFAULT ''",
            "role": "TEXT NOT NULL DEFAULT 'Staff'",
            "is_active": "INTEGER NOT NULL DEFAULT 1",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "product": {
            "image": "TEXT",
            "internal_notes": "TEXT",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "customer": {
            "secondary_phone": "TEXT",
            "notes": "TEXT",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "order": {
            "discount_type": "TEXT",
            "discount_value": "REAL NOT NULL DEFAULT 0",
            "deposit": "REAL NOT NULL DEFAULT 0",
            "total_amount": "REAL NOT NULL DEFAULT 0",
            "actual_return_date": "DATE",
            "late_days": "INTEGER NOT NULL DEFAULT 0",
            "late_fee_amount": "REAL NOT NULL DEFAULT 0",
            "created_by": "INTEGER",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "order_item": {
            "quantity": "INTEGER NOT NULL DEFAULT 1",
            "unit_price": "REAL NOT NULL DEFAULT 0",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "accessory": {
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "extra_charge": {
            "remarks": "TEXT",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "order_activity": {
            "details": "TEXT",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "audit_log": {
            "target_type": "TEXT",
            "target_id": "TEXT",
            "details": "TEXT",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "packing_slip": {
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "product_rental_price": {
            "duration": "INTEGER NOT NULL DEFAULT 1",
            "period_unit": "TEXT NOT NULL DEFAULT 'day'",
            "price": "REAL NOT NULL DEFAULT 0",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "rental_setting": {
            "minimal_rental_days": "INTEGER NOT NULL DEFAULT 1",
            "delay_cost_per_day": "REAL NOT NULL DEFAULT 0",
            "unavailable_weekdays": "TEXT DEFAULT ''",
            "auto_apply_delay_cost": "INTEGER NOT NULL DEFAULT 1",
            "allow_backdated_delivery": "INTEGER NOT NULL DEFAULT 0",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "order_payment": {
            "amount": "REAL NOT NULL DEFAULT 0",
            "payment_method": "TEXT NOT NULL DEFAULT 'Cash'",
            "reference": "TEXT",
            "paid_on": "DATE",
            "notes": "TEXT",
            "created_by": "INTEGER",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
        "return_inspection": {
            "inspected_by": "INTEGER",
            "condition_notes": "TEXT",
            "damage_fee": "REAL NOT NULL DEFAULT 0",
            "cleaning_fee": "REAL NOT NULL DEFAULT 0",
            "inspected_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "created_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
            "updated_at": "DATETIME DEFAULT CURRENT_TIMESTAMP",
        },
    }

    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())

    for table_name, columns in required_columns.items():
        if table_name not in existing_tables:
            continue
        existing = {col["name"] for col in inspector.get_columns(table_name)}
        for col_name, col_type in columns.items():
            if col_name in existing:
                continue
            db.session.execute(
                text(
                    f'ALTER TABLE "{table_name}" ADD COLUMN "{col_name}" {col_type}'
                )
            )

    db.session.flush()
