import csv
import io
import os
from uuid import uuid4
from datetime import date, datetime, timedelta

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from werkzeug.utils import secure_filename

from app import db
from app.models import (
    ACTIVE_BOOKING_STATUSES,
    Order,
    OrderItem,
    Product,
    ProductRentalPrice,
)
from app.services import log_audit, role_required

products_bp = Blueprint("products", __name__, url_prefix="/products")
ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}


@products_bp.route("/")
@login_required
def list_products():
    query = Product.query
    q = request.args.get("q", "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(Product.product_code.ilike(like), Product.name.ilike(like))
        )

    products = query.order_by(Product.created_at.desc()).all()
    return render_template(
        "products/list.html",
        products=products,
        q=q,
        has_export_products_endpoint="products.export_products_csv" in current_app.view_functions,
    )


@products_bp.route("/export")
@login_required
def export_products_csv():
    query = Product.query
    q = request.args.get("q", "").strip()
    if q:
        like = f"%{q}%"
        query = query.filter(
            or_(Product.product_code.ilike(like), Product.name.ilike(like))
        )
    products = query.order_by(Product.created_at.desc()).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["product_code", "name", "price", "quantity", "status", "internal_notes"])
    for product in products:
        writer.writerow(
            [
                product.product_code,
                product.name,
                f"{product.price:.2f}",
                product.quantity,
                product.status,
                product.internal_notes or "",
            ]
        )

    data = output.getvalue()
    output.close()
    filename = f"products-export-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@products_bp.route("/new", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def create_product():
    if request.method == "POST":
        product_code = request.form.get("product_code", "").strip().upper()
        name = request.form.get("name", "").strip()
        try:
            price = float(request.form.get("price") or 0)
            quantity = int(request.form.get("quantity") or 0)
        except ValueError:
            flash("Price and quantity must be numeric.", "danger")
            return render_template("products/form.html", product=None)
        internal_notes = request.form.get("internal_notes", "").strip()
        image_file = request.files.get("image_file")

        if not product_code or not name:
            flash("Product code and name are required.", "danger")
            return render_template("products/form.html", product=None)
        if price < 0:
            flash("Price cannot be negative.", "danger")
            return render_template("products/form.html", product=None)
        if quantity < 0:
            flash("Quantity cannot be negative.", "danger")
            return render_template("products/form.html", product=None)

        if Product.query.filter_by(product_code=product_code).first():
            flash("Product code must be unique.", "danger")
            return render_template("products/form.html", product=None)

        image = None
        if image_file and image_file.filename:
            try:
                image = save_uploaded_product_image(image_file)
            except ValueError as exc:
                flash(str(exc), "danger")
                return render_template("products/form.html", product=None)

        product = Product(
            product_code=product_code,
            name=name,
            price=price,
            quantity=quantity,
            image=image or None,
            internal_notes=internal_notes or None,
        )
        db.session.add(product)
        db.session.flush()
        log_audit(
            current_user.id,
            "Product Created",
            target_type="Product",
            target_id=product.id,
            details=f"{product.product_code} - {product.name}",
        )
        db.session.commit()
        flash("Product created.", "success")
        return redirect(url_for("products.list_products"))

    return render_template("products/form.html", product=None)


@products_bp.route("/bulk", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def bulk_create_products():
    sample_csv = (
        "product_code,name,price,quantity,image,internal_notes\n"
        "NRH-1001,Bridal Lehenga,4500,3,,Premium handwork set\n"
        "NRH-1002,Groom Sherwani,3200,5,,Classic ivory edition"
    )

    if request.method == "POST":
        csv_data = request.form.get("csv_data", "").strip()
        csv_file = request.files.get("csv_file")

        if csv_file and csv_file.filename:
            try:
                csv_data = csv_file.read().decode("utf-8-sig")
            except UnicodeDecodeError:
                flash("CSV file must be UTF-8 encoded.", "danger")
                return render_template("products/bulk.html", sample_csv=sample_csv)

        if not csv_data.strip():
            flash("Provide CSV data or upload a CSV file.", "danger")
            return render_template("products/bulk.html", sample_csv=sample_csv)

        rows, parse_errors = parse_bulk_csv_rows(csv_data)
        if parse_errors:
            for error in parse_errors[:20]:
                flash(error, "danger")
            if len(parse_errors) > 20:
                flash(f"...and {len(parse_errors) - 20} more errors.", "danger")
            return render_template("products/bulk.html", sample_csv=sample_csv)

        created_count, warnings = add_bulk_products(rows)
        if created_count:
            log_audit(
                current_user.id,
                "Bulk Product Import",
                target_type="Product",
                details=f"Imported {created_count} products",
            )
            db.session.commit()
            flash(f"{created_count} product(s) imported successfully.", "success")
        else:
            db.session.rollback()
            flash("No products were imported.", "warning")

        for warning in warnings[:20]:
            flash(warning, "warning")
        if len(warnings) > 20:
            flash(f"...and {len(warnings) - 20} more warning(s).", "warning")

        return redirect(url_for("products.list_products"))

    return render_template("products/bulk.html", sample_csv=sample_csv)


@products_bp.route("/<int:product_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def edit_product(product_id):
    product = Product.query.get_or_404(product_id)
    if request.method == "POST":
        old_snapshot = f"{product.product_code} | {product.name} | qty={product.quantity}"
        product.product_code = request.form.get("product_code", "").strip().upper()
        product.name = request.form.get("name", "").strip()
        try:
            product.price = float(request.form.get("price") or 0)
            product.quantity = int(request.form.get("quantity") or 0)
        except ValueError:
            flash("Price and quantity must be numeric.", "danger")
            return render_template("products/form.html", product=product)
        product.internal_notes = request.form.get("internal_notes", "").strip() or None
        old_image = product.image

        if not product.product_code or not product.name:
            flash("Product code and name are required.", "danger")
            return render_template("products/form.html", product=product)
        if product.price < 0:
            flash("Price cannot be negative.", "danger")
            return render_template("products/form.html", product=product)
        if product.quantity < 0:
            flash("Quantity cannot be negative.", "danger")
            return render_template("products/form.html", product=product)

        if request.form.get("remove_image") == "on":
            product.image = None
            remove_local_product_image(old_image)

        image_file = request.files.get("image_file")
        if image_file and image_file.filename:
            try:
                saved_url = save_uploaded_product_image(image_file)
            except ValueError as exc:
                flash(str(exc), "danger")
                return render_template("products/form.html", product=product)
            product.image = saved_url
            if old_image and old_image != saved_url:
                remove_local_product_image(old_image)

        duplicate = (
            Product.query.filter(Product.product_code == product.product_code, Product.id != product.id)
            .first()
        )
        if duplicate:
            flash("Product code already exists.", "danger")
            return render_template("products/form.html", product=product)

        db.session.flush()
        log_audit(
            current_user.id,
            "Product Edited",
            target_type="Product",
            target_id=product.id,
            details=f"{old_snapshot} -> {product.product_code} | {product.name} | qty={product.quantity}",
        )
        db.session.commit()
        flash("Product updated.", "success")
        return redirect(url_for("products.list_products"))

    return render_template("products/form.html", product=product)


@products_bp.route("/<int:product_id>")
@login_required
def product_detail(product_id):
    product = Product.query.get_or_404(product_id)
    booking_rows = (
        Order.query.join(OrderItem, OrderItem.order_id == Order.id)
        .filter(OrderItem.product_id == product.id)
        .distinct()
        .order_by(Order.delivery_date.desc())
        .all()
    )

    calendar_rows = build_availability_calendar(product, days=30)
    return render_template(
        "products/detail.html",
        product=product,
        booking_rows=booking_rows,
        calendar_rows=calendar_rows,
        today=date.today(),
    )


@products_bp.route("/<int:product_id>/pricing", methods=["POST"])
@login_required
@role_required("Admin")
def add_rental_price(product_id):
    product = Product.query.get_or_404(product_id)
    try:
        duration = int(request.form.get("duration") or 1)
        price = float(request.form.get("price") or 0)
    except ValueError:
        flash("Duration and price must be numeric.", "danger")
        return redirect(url_for("products.product_detail", product_id=product.id))

    period_unit = (request.form.get("period_unit") or "day").strip().lower()
    if period_unit not in {"hour", "day", "week", "month"}:
        flash("Invalid period unit.", "danger")
        return redirect(url_for("products.product_detail", product_id=product.id))
    if duration <= 0:
        flash("Duration must be at least 1.", "danger")
        return redirect(url_for("products.product_detail", product_id=product.id))
    if price < 0:
        flash("Price cannot be negative.", "danger")
        return redirect(url_for("products.product_detail", product_id=product.id))

    existing = ProductRentalPrice.query.filter_by(
        product_id=product.id, duration=duration, period_unit=period_unit
    ).first()
    if existing:
        existing.price = price
        message = "Rental pricing rule updated."
    else:
        db.session.add(
            ProductRentalPrice(
                product_id=product.id,
                duration=duration,
                period_unit=period_unit,
                price=price,
            )
        )
        message = "Rental pricing rule added."

    log_audit(
        current_user.id,
        "Product Rental Pricing Updated",
        target_type="Product",
        target_id=product.id,
        details=f"{product.product_code}: {duration} {period_unit} => {price}",
    )
    db.session.commit()
    flash(message, "success")
    return redirect(url_for("products.product_detail", product_id=product.id))


@products_bp.route("/<int:product_id>/pricing/<int:price_id>/delete", methods=["POST"])
@login_required
@role_required("Admin")
def delete_rental_price(product_id, price_id):
    product = Product.query.get_or_404(product_id)
    row = ProductRentalPrice.query.filter_by(id=price_id, product_id=product.id).first_or_404()
    details = f"{product.product_code}: {row.duration} {row.period_unit} => {row.price}"
    db.session.delete(row)
    log_audit(
        current_user.id,
        "Product Rental Pricing Deleted",
        target_type="Product",
        target_id=product.id,
        details=details,
    )
    db.session.commit()
    flash("Rental pricing rule removed.", "success")
    return redirect(url_for("products.product_detail", product_id=product.id))


def save_uploaded_product_image(file_storage):
    filename = secure_filename(file_storage.filename or "")
    if "." not in filename:
        raise ValueError("Image file must have an extension (png, jpg, jpeg, webp, gif).")
    extension = filename.rsplit(".", 1)[1].lower()
    if extension not in ALLOWED_IMAGE_EXTENSIONS:
        raise ValueError("Only png, jpg, jpeg, webp, and gif images are allowed.")

    upload_dir = current_app.config.get(
        "PRODUCT_UPLOAD_DIR", os.path.join(current_app.static_folder, "uploads", "products")
    )
    os.makedirs(upload_dir, exist_ok=True)

    saved_name = f"prod_{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{uuid4().hex[:8]}.{extension}"
    file_storage.save(os.path.join(upload_dir, saved_name))
    return url_for("static", filename=f"uploads/products/{saved_name}")


def remove_local_product_image(image_url):
    if not image_url:
        return

    marker = "/static/uploads/products/"
    if marker in image_url:
        filename = image_url.split(marker, 1)[1]
    elif image_url.startswith("uploads/products/"):
        filename = image_url.split("uploads/products/", 1)[1]
    else:
        return

    upload_dir = current_app.config.get(
        "PRODUCT_UPLOAD_DIR", os.path.join(current_app.static_folder, "uploads", "products")
    )
    file_path = os.path.join(upload_dir, filename)
    if os.path.exists(file_path):
        try:
            os.remove(file_path)
        except OSError:
            pass


def build_availability_calendar(product, days=30):
    today = date.today()
    rows = []
    for offset in range(days):
        current = today + timedelta(days=offset)
        booked_qty = (
            db.session.query(func.coalesce(func.sum(OrderItem.quantity), 0))
            .join(Order, Order.id == OrderItem.order_id)
            .filter(OrderItem.product_id == product.id)
            .filter(Order.status.in_(ACTIVE_BOOKING_STATUSES))
            .filter(Order.delivery_date <= current)
            .filter(Order.return_date >= current)
            .scalar()
            or 0
        )
        available = max(product.quantity - int(booked_qty), 0)
        rows.append({"date": current, "booked": int(booked_qty), "available": available})
    return rows


def parse_bulk_csv_rows(csv_data):
    errors = []
    rows = []

    reader = csv.DictReader(io.StringIO(csv_data))
    if not reader.fieldnames:
        return [], ["CSV header is missing."]

    header_map = {}
    for name in reader.fieldnames:
        if name:
            header_map[name.strip().lower()] = name

    required = ["product_code", "name", "price", "quantity"]
    missing = [field for field in required if field not in header_map]
    if missing:
        return [], [
            "CSV must include columns: product_code, name, price, quantity "
            "(optional: image, internal_notes)."
        ]

    for line_no, raw in enumerate(reader, start=2):
        if not any((value or "").strip() for value in raw.values()):
            continue

        product_code = (raw.get(header_map["product_code"]) or "").strip().upper()
        name = (raw.get(header_map["name"]) or "").strip()
        price_raw = (raw.get(header_map["price"]) or "").strip()
        qty_raw = (raw.get(header_map["quantity"]) or "").strip()
        image = (raw.get(header_map.get("image", "")) or "").strip() or None
        internal_notes = (
            (raw.get(header_map.get("internal_notes", "")) or "").strip() or None
        )

        if not product_code:
            errors.append(f"Row {line_no}: product_code is required.")
            continue
        if not name:
            errors.append(f"Row {line_no}: name is required.")
            continue

        try:
            price = float(price_raw)
        except ValueError:
            errors.append(f"Row {line_no}: invalid price '{price_raw}'.")
            continue
        if price < 0:
            errors.append(f"Row {line_no}: price cannot be negative.")
            continue

        try:
            quantity = int(qty_raw)
        except ValueError:
            errors.append(f"Row {line_no}: invalid quantity '{qty_raw}'.")
            continue
        if quantity < 0:
            errors.append(f"Row {line_no}: quantity cannot be negative.")
            continue

        rows.append(
            {
                "line_no": line_no,
                "product_code": product_code,
                "name": name,
                "price": price,
                "quantity": quantity,
                "image": image,
                "internal_notes": internal_notes,
            }
        )

    return rows, errors


def add_bulk_products(rows):
    warnings = []
    created_count = 0

    if not rows:
        return created_count, warnings

    codes = [row["product_code"] for row in rows]
    existing_codes = {
        row[0] for row in db.session.query(Product.product_code).filter(Product.product_code.in_(codes)).all()
    }
    seen_codes = set()

    for row in rows:
        code = row["product_code"]
        if code in seen_codes:
            warnings.append(f"Row {row['line_no']}: duplicate product_code '{code}' in CSV.")
            continue
        seen_codes.add(code)

        if code in existing_codes:
            warnings.append(f"Row {row['line_no']}: product_code '{code}' already exists.")
            continue

        product = Product(
            product_code=code,
            name=row["name"],
            price=row["price"],
            quantity=row["quantity"],
            image=row["image"],
            internal_notes=row["internal_notes"],
        )
        db.session.add(product)
        created_count += 1

    return created_count, warnings
