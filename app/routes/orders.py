import io
import os
import csv
from datetime import datetime

from flask import (
    Blueprint,
    Response,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError

from app import db
from app.models import (
    ORDER_STAGES,
    Accessory,
    Customer,
    ExtraCharge,
    Order,
    OrderPayment,
    OrderItem,
    Product,
    ReturnInspection,
)
from app.services import (
    apply_late_fee_if_needed,
    calculate_order_totals,
    can_set_status,
    can_transition_status,
    ensure_packing_slip,
    get_best_rental_unit_price,
    get_rental_settings,
    log_audit,
    log_order_activity,
    rental_duration_days,
    role_required,
    update_return_due_orders,
    validate_rental_calendar,
    validate_booking_conflicts,
)

orders_bp = Blueprint("orders", __name__, url_prefix="/orders")


@orders_bp.route("/")
@login_required
def list_orders():
    try:
        update_return_due_orders()
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()

    query = Order.query.join(Customer, Customer.id == Order.customer_id)
    stage_count_query = Order.query

    if current_user.role == "Staff":
        query = query.filter(Order.created_by == current_user.id)
        stage_count_query = stage_count_query.filter(Order.created_by == current_user.id)

    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()
    date_from = parse_date(request.args.get("date_from", ""))
    date_to = parse_date(request.args.get("date_to", ""))

    if q:
        like = f"%{q}%"
        query = query.outerjoin(OrderItem, OrderItem.order_id == Order.id).outerjoin(
            Product, Product.id == OrderItem.product_id
        )
        query = query.filter(
            or_(
                Customer.primary_phone.ilike(like),
                Customer.secondary_phone.ilike(like),
                Order.bill_number.ilike(like),
                Product.product_code.ilike(like),
            )
        )

    if status in ORDER_STAGES:
        query = query.filter(Order.status == status)
    if date_from:
        query = query.filter(Order.delivery_date >= date_from)
    if date_to:
        query = query.filter(Order.return_date <= date_to)

    orders = query.order_by(Order.created_at.desc()).distinct().all()
    quick_stage_counts = {
        stage: stage_count_query.filter(Order.status == stage).count() for stage in ORDER_STAGES
    }
    return render_template(
        "orders/list.html",
        orders=orders,
        stages=ORDER_STAGES,
        quick_stage_counts=quick_stage_counts,
        has_export_orders_endpoint="orders.export_orders_csv" in current_app.view_functions,
        has_delete_order_endpoint="orders.delete_order" in current_app.view_functions,
        filters={
            "q": q,
            "status": status,
            "date_from": request.args.get("date_from", ""),
            "date_to": request.args.get("date_to", ""),
        },
    )


@orders_bp.route("/export")
@login_required
def export_orders_csv():
    query = Order.query.join(Customer, Customer.id == Order.customer_id)
    if current_user.role == "Staff":
        query = query.filter(Order.created_by == current_user.id)

    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()
    date_from = parse_date(request.args.get("date_from", ""))
    date_to = parse_date(request.args.get("date_to", ""))

    if q:
        like = f"%{q}%"
        query = query.outerjoin(OrderItem, OrderItem.order_id == Order.id).outerjoin(
            Product, Product.id == OrderItem.product_id
        )
        query = query.filter(
            or_(
                Customer.primary_phone.ilike(like),
                Customer.secondary_phone.ilike(like),
                Order.bill_number.ilike(like),
                Product.product_code.ilike(like),
            )
        )

    if status in ORDER_STAGES:
        query = query.filter(Order.status == status)
    if date_from:
        query = query.filter(Order.delivery_date >= date_from)
    if date_to:
        query = query.filter(Order.return_date <= date_to)

    orders = query.order_by(Order.created_at.desc()).distinct().all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "bill_number",
            "customer_name",
            "primary_phone",
            "delivery_date",
            "return_date",
            "status",
            "deposit",
            "total_amount",
            "paid_total",
            "balance_due",
        ]
    )
    for order in orders:
        totals = order_totals_breakdown(order)
        writer.writerow(
            [
                order.bill_number,
                order.customer.name,
                order.customer.primary_phone,
                order.delivery_date.isoformat(),
                order.return_date.isoformat(),
                order.status,
                f"{order.deposit:.2f}",
                f"{order.total_amount:.2f}",
                f"{totals['paid_total']:.2f}",
                f"{totals['balance_due']:.2f}",
            ]
        )

    data = output.getvalue()
    output.close()
    filename = f"orders-export-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@orders_bp.route("/new", methods=["GET", "POST"])
@login_required
@role_required("Admin", "Staff")
def create_order():
    products = Product.query.order_by(Product.product_code.asc()).all()
    rental_settings = get_rental_settings()
    if request.method == "POST":
        parsed, errors = parse_order_payload(request.form, role=current_user.role)

        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template(
                "orders/form.html",
                order=None,
                products=products,
                stages=ORDER_STAGES,
                rental_settings=rental_settings,
            )

        conflict_errors = validate_booking_conflicts(
            parsed["items"], parsed["delivery_date"], parsed["return_date"]
        )
        if conflict_errors:
            for msg in conflict_errors:
                flash(msg, "danger")
            return render_template(
                "orders/form.html",
                order=None,
                products=products,
                stages=ORDER_STAGES,
                rental_settings=rental_settings,
            )

        customer = Customer(
            name=parsed["customer_name"],
            primary_phone=parsed["primary_phone"],
            secondary_phone=parsed["secondary_phone"],
            address=parsed["address"],
            notes=parsed["customer_notes"],
        )
        db.session.add(customer)
        db.session.flush()

        totals = calculate_order_totals(
            parsed["items"],
            parsed["extra_charges"],
            parsed["discount_type"],
            parsed["discount_value"],
        )

        order = Order(
            bill_number=Order.next_bill_number(),
            customer_id=customer.id,
            delivery_date=parsed["delivery_date"],
            return_date=parsed["return_date"],
            status=parsed["status"],
            discount_type=parsed["discount_type"],
            discount_value=parsed["discount_value"],
            deposit=parsed["deposit"],
            total_amount=totals["total_amount"],
            created_by=current_user.id,
        )
        db.session.add(order)
        db.session.flush()

        for item in parsed["items"]:
            db.session.add(
                OrderItem(
                    order_id=order.id,
                    product_id=item["product_id"],
                    quantity=item["quantity"],
                    unit_price=item["unit_price"],
                )
            )

        for remark in parsed["accessories"]:
            db.session.add(Accessory(order_id=order.id, remarks=remark))

        for charge in parsed["extra_charges"]:
            db.session.add(
                ExtraCharge(
                    order_id=order.id,
                    name=charge["name"],
                    amount=charge["amount"],
                    remarks=charge.get("remarks"),
                )
            )

        ensure_packing_slip(order)
        log_order_activity(order.id, current_user.id, "Order Created", "Draft generated from form")
        if parsed["extra_charges"]:
            log_order_activity(
                order.id,
                current_user.id,
                "Charges Added",
                f"{len(parsed['extra_charges'])} extra charge row(s) added",
            )
        if order.status == "Approved":
            log_order_activity(order.id, current_user.id, "Packing Slip Created", "Auto-generated on approval")
        log_audit(
            current_user.id,
            "Order Created",
            target_type="Order",
            target_id=order.id,
            details=f"{order.bill_number} ({order.status})",
        )
        db.session.commit()
        flash("Order created successfully.", "success")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    return render_template(
        "orders/form.html",
        order=None,
        products=products,
        stages=ORDER_STAGES,
        rental_settings=rental_settings,
    )


@orders_bp.route("/<int:order_id>")
@login_required
def order_detail(order_id):
    order = get_visible_order_or_404(order_id)
    totals = order_totals_breakdown(order)
    return render_template(
        "orders/detail.html",
        order=order,
        totals=totals,
        stages=ORDER_STAGES,
        has_delete_order_endpoint="orders.delete_order" in current_app.view_functions,
        has_print_invoice_endpoint="orders.print_invoice" in current_app.view_functions,
        has_print_packing_endpoint="orders.print_packing_slip" in current_app.view_functions,
        has_add_payment_endpoint="orders.add_payment" in current_app.view_functions,
        has_delete_payment_endpoint="orders.delete_payment" in current_app.view_functions,
        has_payment_receipt_endpoint="orders.download_payment_receipt" in current_app.view_functions,
        has_inspection_endpoint="orders.save_return_inspection" in current_app.view_functions,
        payment_methods=["Cash", "UPI", "Bank Transfer", "Card", "Cheque", "Other"],
    )


@orders_bp.route("/<int:order_id>/edit", methods=["GET", "POST"])
@login_required
def edit_order(order_id):
    order = get_visible_order_or_404(order_id)
    if current_user.role == "Staff" and order.status not in {"Draft", "Pending"}:
        flash("Staff can edit only Draft or Pending orders.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    products = Product.query.order_by(Product.product_code.asc()).all()
    rental_settings = get_rental_settings()

    if request.method == "POST":
        parsed, errors = parse_order_payload(request.form, role=current_user.role, existing_order=order)
        if errors:
            for err in errors:
                flash(err, "danger")
            return render_template(
                "orders/form.html",
                order=order,
                products=products,
                stages=ORDER_STAGES,
                rental_settings=rental_settings,
            )

        conflict_errors = validate_booking_conflicts(
            parsed["items"], parsed["delivery_date"], parsed["return_date"], exclude_order_id=order.id
        )
        if conflict_errors:
            for msg in conflict_errors:
                flash(msg, "danger")
            return render_template(
                "orders/form.html",
                order=order,
                products=products,
                stages=ORDER_STAGES,
                rental_settings=rental_settings,
            )

        old_status = order.status
        if not can_transition_status(current_user.role, old_status, parsed["status"]):
            flash("You are not allowed to perform this status transition.", "danger")
            return render_template(
                "orders/form.html",
                order=order,
                products=products,
                stages=ORDER_STAGES,
                rental_settings=rental_settings,
            )

        order.customer.name = parsed["customer_name"]
        order.customer.primary_phone = parsed["primary_phone"]
        order.customer.secondary_phone = parsed["secondary_phone"]
        order.customer.address = parsed["address"]
        order.customer.notes = parsed["customer_notes"]

        order.delivery_date = parsed["delivery_date"]
        order.return_date = parsed["return_date"]
        order.status = parsed["status"]
        order.discount_type = parsed["discount_type"]
        order.discount_value = parsed["discount_value"]
        order.deposit = parsed["deposit"]

        totals = calculate_order_totals(
            parsed["items"],
            parsed["extra_charges"],
            parsed["discount_type"],
            parsed["discount_value"],
        )
        order.total_amount = totals["total_amount"]

        OrderItem.query.filter_by(order_id=order.id).delete()
        Accessory.query.filter_by(order_id=order.id).delete()
        ExtraCharge.query.filter_by(order_id=order.id).delete()

        for item in parsed["items"]:
            db.session.add(
                OrderItem(
                    order_id=order.id,
                    product_id=item["product_id"],
                    quantity=item["quantity"],
                    unit_price=item["unit_price"],
                )
            )

        for remark in parsed["accessories"]:
            db.session.add(Accessory(order_id=order.id, remarks=remark))

        for charge in parsed["extra_charges"]:
            db.session.add(
                ExtraCharge(
                    order_id=order.id,
                    name=charge["name"],
                    amount=charge["amount"],
                    remarks=charge.get("remarks"),
                )
            )

        ensure_packing_slip(order)
        log_order_activity(order.id, current_user.id, "Order Edited", "Order fields, items, and charges updated")
        if parsed["extra_charges"]:
            log_order_activity(
                order.id,
                current_user.id,
                "Charges Added",
                f"{len(parsed['extra_charges'])} extra charge row(s) saved",
            )
        if old_status != order.status:
            log_order_activity(
                order.id,
                current_user.id,
                "Status Changed",
                f"{old_status} -> {order.status}",
            )
        log_audit(
            current_user.id,
            "Order Edited",
            target_type="Order",
            target_id=order.id,
            details=f"{order.bill_number} updated",
        )
        db.session.commit()
        flash("Order updated successfully.", "success")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    return render_template(
        "orders/form.html",
        order=order,
        products=products,
        stages=ORDER_STAGES,
        rental_settings=rental_settings,
    )


@orders_bp.route("/<int:order_id>/status", methods=["POST"])
@login_required
@role_required("Admin")
def update_status(order_id):
    order = Order.query.get_or_404(order_id)
    new_status = request.form.get("status") or (request.json or {}).get("status")
    if new_status not in ORDER_STAGES:
        if request.is_json:
            return jsonify({"ok": False, "error": "Invalid status"}), 400
        flash("Invalid status.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    old_status = order.status
    actual_return_date = parse_date(
        request.form.get("actual_return_date")
        or ((request.json or {}).get("actual_return_date") if request.is_json else "")
    )
    order.status = new_status
    if new_status == "Returned":
        late_amount = apply_late_fee_if_needed(
            order, force_actual_return_date=actual_return_date
        )
        if late_amount > 0:
            log_order_activity(
                order.id,
                current_user.id,
                "Late Fee Applied",
                f"Late fee {late_amount:.2f} auto-applied",
            )
    else:
        order.actual_return_date = None
        order.late_days = 0
        order.late_fee_amount = 0.0
        late_charge = ExtraCharge.query.filter_by(
            order_id=order.id, name="Late Return Fee"
        ).first()
        if late_charge:
            db.session.delete(late_charge)
    order.total_amount = recalculate_persisted_order_total(order)
    ensure_packing_slip(order)
    log_order_activity(order.id, current_user.id, "Status Changed", f"{old_status} -> {new_status}")
    if old_status != new_status and new_status == "Approved":
        log_order_activity(order.id, current_user.id, "Packing Slip Created", "Auto-generated on approval")
    log_audit(
        current_user.id,
        "Order Status Changed",
        target_type="Order",
        target_id=order.id,
        details=f"{order.bill_number}: {old_status} -> {new_status}",
    )
    db.session.commit()

    if request.is_json:
        return jsonify({"ok": True})
    flash("Order status updated.", "success")
    return redirect(url_for("orders.order_detail", order_id=order.id))


@orders_bp.route("/kanban")
@login_required
@role_required("Admin")
def kanban():
    columns = {stage: [] for stage in ORDER_STAGES}
    orders = Order.query.order_by(Order.delivery_date.asc()).all()
    for order in orders:
        columns.setdefault(order.status, []).append(order)
    return render_template("orders/kanban.html", columns=columns, stages=ORDER_STAGES)


@orders_bp.route("/<int:order_id>/invoice")
@login_required
def download_invoice(order_id):
    order = get_visible_order_or_404(order_id)
    pdf_data = build_invoice_pdf(order)
    return send_file(
        io.BytesIO(pdf_data),
        as_attachment=True,
        download_name=f"{order.bill_number}-invoice.pdf",
        mimetype="application/pdf",
    )


@orders_bp.route("/<int:order_id>/invoice/print")
@login_required
def print_invoice(order_id):
    order = get_visible_order_or_404(order_id)
    pdf_data = build_invoice_pdf(order)
    return send_file(
        io.BytesIO(pdf_data),
        as_attachment=False,
        download_name=f"{order.bill_number}-invoice.pdf",
        mimetype="application/pdf",
    )


@orders_bp.route("/<int:order_id>/packing-slip")
@login_required
def download_packing_slip(order_id):
    order = get_visible_order_or_404(order_id)
    if not order.packing_slip and order.status != "Approved":
        flash("Packing slip is available after approval.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    if not order.packing_slip and order.status == "Approved":
        ensure_packing_slip(order)
        db.session.commit()

    pdf_data = build_packing_slip_pdf(order)
    return send_file(
        io.BytesIO(pdf_data),
        as_attachment=True,
        download_name=f"{order.bill_number}-packing-slip.pdf",
        mimetype="application/pdf",
    )


@orders_bp.route("/<int:order_id>/packing-slip/print")
@login_required
def print_packing_slip(order_id):
    order = get_visible_order_or_404(order_id)
    if not order.packing_slip and order.status != "Approved":
        flash("Packing slip is available after approval.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    if not order.packing_slip and order.status == "Approved":
        ensure_packing_slip(order)
        db.session.commit()

    pdf_data = build_packing_slip_pdf(order)
    return send_file(
        io.BytesIO(pdf_data),
        as_attachment=False,
        download_name=f"{order.bill_number}-packing-slip.pdf",
        mimetype="application/pdf",
    )


@orders_bp.route("/<int:order_id>/delete", methods=["POST"])
@login_required
@role_required("Admin")
def delete_order(order_id):
    order = Order.query.get_or_404(order_id)
    bill_number = order.bill_number
    order_id_value = order.id
    db.session.delete(order)
    log_audit(
        current_user.id,
        "Order Deleted",
        target_type="Order",
        target_id=order_id_value,
        details=f"{bill_number} permanently deleted",
    )
    db.session.commit()
    flash("Order deleted.", "success")
    return redirect(url_for("orders.list_orders"))


@orders_bp.route("/<int:order_id>/payments", methods=["POST"])
@login_required
@role_required("Admin", "Staff")
def add_payment(order_id):
    order = get_visible_order_or_404(order_id)
    try:
        amount = float(request.form.get("amount") or 0)
    except ValueError:
        flash("Payment amount must be numeric.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    if amount <= 0:
        flash("Payment amount must be greater than 0.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    payment_method = (request.form.get("payment_method") or "Cash").strip() or "Cash"
    reference = (request.form.get("reference") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None
    paid_on = parse_date(request.form.get("paid_on")) or datetime.utcnow().date()

    payment = OrderPayment(
        order_id=order.id,
        amount=amount,
        payment_method=payment_method,
        reference=reference,
        notes=notes,
        paid_on=paid_on,
        created_by=current_user.id,
    )
    db.session.add(payment)
    log_order_activity(
        order.id,
        current_user.id,
        "Payment Added",
        f"{amount:.2f} via {payment_method}",
    )
    log_audit(
        current_user.id,
        "Order Payment Added",
        target_type="Order",
        target_id=order.id,
        details=f"{order.bill_number}: {amount:.2f} via {payment_method}",
    )
    db.session.commit()
    flash("Payment recorded.", "success")
    return redirect(url_for("orders.order_detail", order_id=order.id))


@orders_bp.route("/<int:order_id>/payments/<int:payment_id>/delete", methods=["POST"])
@login_required
@role_required("Admin")
def delete_payment(order_id, payment_id):
    order = Order.query.get_or_404(order_id)
    payment = OrderPayment.query.filter_by(id=payment_id, order_id=order.id).first_or_404()
    amount = payment.amount
    method = payment.payment_method
    db.session.delete(payment)
    log_order_activity(
        order.id,
        current_user.id,
        "Payment Removed",
        f"{amount:.2f} via {method}",
    )
    log_audit(
        current_user.id,
        "Order Payment Deleted",
        target_type="Order",
        target_id=order.id,
        details=f"{order.bill_number}: removed {amount:.2f}",
    )
    db.session.commit()
    flash("Payment removed.", "success")
    return redirect(url_for("orders.order_detail", order_id=order.id))


@orders_bp.route("/<int:order_id>/payments/<int:payment_id>/receipt")
@login_required
def download_payment_receipt(order_id, payment_id):
    order = get_visible_order_or_404(order_id)
    payment = OrderPayment.query.filter_by(id=payment_id, order_id=order.id).first_or_404()
    pdf_data = build_payment_receipt_pdf(order, payment)
    return send_file(
        io.BytesIO(pdf_data),
        as_attachment=True,
        download_name=f"{order.bill_number}-payment-{payment.id}.pdf",
        mimetype="application/pdf",
    )


@orders_bp.route("/<int:order_id>/inspection", methods=["POST"])
@login_required
@role_required("Admin")
def save_return_inspection(order_id):
    order = Order.query.get_or_404(order_id)
    try:
        damage_fee = float(request.form.get("damage_fee") or 0)
        cleaning_fee = float(request.form.get("cleaning_fee") or 0)
    except ValueError:
        flash("Damage and cleaning fees must be numeric.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    if damage_fee < 0 or cleaning_fee < 0:
        flash("Fees cannot be negative.", "danger")
        return redirect(url_for("orders.order_detail", order_id=order.id))

    notes = (request.form.get("condition_notes") or "").strip() or None
    inspection = order.return_inspection
    if not inspection:
        inspection = ReturnInspection(order_id=order.id, inspected_by=current_user.id)
        db.session.add(inspection)

    inspection.inspected_by = current_user.id
    inspection.condition_notes = notes
    inspection.damage_fee = round(damage_fee, 2)
    inspection.cleaning_fee = round(cleaning_fee, 2)
    inspection.inspected_at = datetime.utcnow()

    sync_named_extra_charge(
        order.id,
        "Damage Fee",
        inspection.damage_fee,
        remarks="Auto from return inspection",
    )
    sync_named_extra_charge(
        order.id,
        "Cleaning Fee",
        inspection.cleaning_fee,
        remarks="Auto from return inspection",
    )

    order.total_amount = recalculate_persisted_order_total(order)
    log_order_activity(
        order.id,
        current_user.id,
        "Return Inspection Updated",
        f"damage={inspection.damage_fee:.2f}, cleaning={inspection.cleaning_fee:.2f}",
    )
    log_audit(
        current_user.id,
        "Return Inspection Updated",
        target_type="Order",
        target_id=order.id,
        details=f"{order.bill_number}",
    )
    db.session.commit()
    flash("Return inspection saved.", "success")
    return redirect(url_for("orders.order_detail", order_id=order.id))


def parse_order_payload(form, role, existing_order=None):
    errors = []

    customer_name = form.get("customer_name", "").strip()
    primary_phone = form.get("primary_phone", "").strip()
    secondary_phone = form.get("secondary_phone", "").strip()
    address = form.get("address", "").strip()
    customer_notes = form.get("customer_notes", "").strip()
    delivery_date = parse_date(form.get("delivery_date", ""))
    return_date = parse_date(form.get("return_date", ""))

    if not customer_name:
        errors.append("Customer name is required.")
    if not primary_phone:
        errors.append("Primary phone is required.")
    if not address:
        errors.append("Address is required.")
    if not delivery_date or not return_date:
        errors.append("Delivery and return dates are required.")
    if delivery_date and return_date and delivery_date > return_date:
        errors.append("Delivery date cannot be later than return date.")
    for err in validate_rental_calendar(delivery_date, return_date):
        errors.append(err)

    submitted_status = form.get("status", "Pending").strip() or "Pending"
    if not can_set_status(role, submitted_status):
        errors.append("You cannot set this order status.")

    duration_days = rental_duration_days(delivery_date, return_date)

    product_ids = form.getlist("product_id[]")
    product_codes = form.getlist("product_code_lookup[]")
    quantities = form.getlist("quantity[]")
    unit_prices = form.getlist("unit_price[]")

    items = []
    row_count = max(len(product_ids), len(product_codes), len(quantities), len(unit_prices))
    for idx in range(row_count):
        raw_product_id = (product_ids[idx] if idx < len(product_ids) else "").strip()
        raw_product_code = (product_codes[idx] if idx < len(product_codes) else "").strip().upper()

        if not raw_product_id and not raw_product_code:
            continue

        try:
            quantity = int(quantities[idx] if idx < len(quantities) else 1)
            unit_price = float(unit_prices[idx]) if idx < len(unit_prices) and unit_prices[idx] else None
        except ValueError:
            errors.append("Invalid product row values.")
            continue

        product = None
        if raw_product_id:
            try:
                product_id = int(raw_product_id)
            except ValueError:
                errors.append("Invalid product ID value.")
                continue
            product = Product.query.get(product_id)
        elif raw_product_code:
            product = Product.query.filter(
                func.upper(Product.product_code) == raw_product_code
            ).first()

        if not product:
            if raw_product_code:
                errors.append(f"Product code '{raw_product_code}' does not exist.")
            else:
                errors.append("Selected product does not exist.")
            continue

        product_id = product.id

        if quantity <= 0:
            errors.append(f"Quantity for {product.product_code} must be at least 1.")
            continue

        if unit_price is None or unit_price <= 0:
            unit_price = get_best_rental_unit_price(product, duration_days)

        items.append(
            {
                "product_id": product_id,
                "quantity": quantity,
                "unit_price": float(unit_price if unit_price is not None else product.price),
            }
        )

    if not items:
        errors.append("At least one product is required.")

    accessory_values = [x.strip() for x in form.getlist("accessory[]") if x.strip()]

    charge_names = form.getlist("charge_name[]")
    charge_amounts = form.getlist("charge_amount[]")
    charge_remarks = form.getlist("charge_remarks[]")

    extra_charges = []
    for idx, name in enumerate(charge_names):
        name = name.strip()
        if not name:
            continue
        try:
            amount = float(charge_amounts[idx] if idx < len(charge_amounts) else 0)
        except ValueError:
            errors.append(f"Invalid amount for extra charge '{name}'.")
            continue
        if amount < 0:
            errors.append(f"Extra charge '{name}' cannot be negative.")
            continue
        remark = charge_remarks[idx].strip() if idx < len(charge_remarks) else ""
        extra_charges.append({"name": name, "amount": amount, "remarks": remark or None})

    discount_type = form.get("discount_type", "").strip() or None
    if discount_type == "none":
        discount_type = None
    discount_value_raw = form.get("discount_value", "0").strip() or "0"
    deposit_raw = form.get("deposit", "0").strip() or "0"
    try:
        discount_value = float(discount_value_raw)
        deposit = float(deposit_raw)
    except ValueError:
        discount_value = 0
        deposit = 0
        errors.append("Discount and deposit must be numeric.")

    if discount_value < 0:
        errors.append("Discount cannot be negative.")
    if deposit < 0:
        errors.append("Deposit cannot be negative.")
    if discount_type not in {None, "fixed", "percent"}:
        errors.append("Invalid discount type.")
    if discount_type == "percent" and discount_value > 100:
        errors.append("Percentage discount cannot exceed 100.")

    parsed = {
        "customer_name": customer_name,
        "primary_phone": primary_phone,
        "secondary_phone": secondary_phone or None,
        "address": address,
        "customer_notes": customer_notes or None,
        "delivery_date": delivery_date,
        "return_date": return_date,
        "status": submitted_status,
        "items": items,
        "accessories": accessory_values,
        "extra_charges": extra_charges,
        "discount_type": discount_type,
        "discount_value": discount_value,
        "deposit": deposit,
    }
    return parsed, errors


def parse_date(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def get_visible_order_or_404(order_id):
    order = Order.query.get_or_404(order_id)
    if current_user.role == "Staff" and order.created_by != current_user.id:
        from flask import abort

        abort(403)
    return order


def order_totals_breakdown(order):
    base_total = sum(item.quantity * item.unit_price for item in order.items)
    extra_total = sum(ch.amount for ch in order.extra_charges)
    paid_total = sum(p.amount for p in order.payments)
    subtotal = base_total + extra_total
    discount_amount = 0.0

    if order.discount_type == "percent":
        discount_amount = (order.discount_value / 100.0) * subtotal
    elif order.discount_type == "fixed":
        discount_amount = order.discount_value

    discount_amount = max(0, min(discount_amount, subtotal))
    total_amount = max(subtotal - discount_amount, 0)
    payable_after_deposit = max(total_amount - (order.deposit or 0), 0)
    balance_due = max(payable_after_deposit - paid_total, 0)
    overpaid_amount = max(paid_total - payable_after_deposit, 0)
    return {
        "base_total": round(base_total, 2),
        "extra_total": round(extra_total, 2),
        "subtotal": round(subtotal, 2),
        "discount_amount": round(discount_amount, 2),
        "total_amount": round(total_amount, 2),
        "payable_after_deposit": round(payable_after_deposit, 2),
        "paid_total": round(paid_total, 2),
        "balance_due": round(balance_due, 2),
        "overpaid_amount": round(overpaid_amount, 2),
    }


def recalculate_persisted_order_total(order):
    totals = order_totals_breakdown(order)
    return totals["total_amount"]


def sync_named_extra_charge(order_id, name, amount, remarks=None):
    existing = ExtraCharge.query.filter_by(order_id=order_id, name=name).first()
    amount = round(float(amount or 0), 2)
    if amount <= 0:
        if existing:
            db.session.delete(existing)
        return

    if existing:
        existing.amount = amount
        existing.remarks = remarks
        return

    db.session.add(
        ExtraCharge(
            order_id=order_id,
            name=name,
            amount=amount,
            remarks=remarks,
        )
    )


def build_invoice_pdf(order):
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "logo.png")
    if os.path.exists(logo_path):
        p.drawImage(logo_path, 40, height - 90, width=60, height=60, preserveAspectRatio=True, mask="auto")

    p.setFont("Helvetica-Bold", 18)
    p.drawString(110, height - 60, "NERAA RENTAL HOUSE")
    p.setFont("Helvetica", 10)
    p.drawString(110, height - 78, "Professional Clothing Rental Invoice")
    p.line(40, height - 98, width - 40, height - 98)

    p.setFont("Helvetica-Bold", 11)
    p.drawString(40, height - 120, f"Bill No: {order.bill_number}")
    p.drawString(300, height - 120, f"Status: {order.status}")
    p.setFont("Helvetica", 10)
    p.drawString(40, height - 138, f"Customer: {order.customer.name}")
    p.drawString(40, height - 153, f"Phone: {order.customer.primary_phone}")
    p.drawString(40, height - 168, f"Address: {order.customer.address[:70]}")
    p.drawString(300, height - 138, f"Delivery: {order.delivery_date.strftime('%d-%b-%Y')}")
    p.drawString(300, height - 153, f"Return: {order.return_date.strftime('%d-%b-%Y')}")

    y = height - 190
    p.setFillColor(colors.HexColor("#f1f5f9"))
    p.rect(40, y - 6, width - 80, 18, fill=1, stroke=0)
    p.setFillColor(colors.black)
    p.setFont("Helvetica-Bold", 10)
    p.drawString(45, y, "Product")
    p.drawString(260, y, "Code")
    p.drawString(340, y, "Qty")
    p.drawString(390, y, "Unit")
    p.drawString(470, y, "Amount")

    p.setFont("Helvetica", 10)
    y -= 20
    for item in order.items:
        if y < 120:
            p.showPage()
            y = height - 60
        p.drawString(45, y, item.product.name[:30])
        p.drawString(260, y, item.product.product_code[:14])
        p.drawString(340, y, str(item.quantity))
        p.drawRightString(450, y, f"{item.unit_price:.2f}")
        p.drawRightString(540, y, f"{item.quantity * item.unit_price:.2f}")
        y -= 16

    if order.extra_charges:
        y -= 8
        p.setFont("Helvetica-Bold", 10)
        p.drawString(45, y, "Extra Charges")
        p.setFont("Helvetica", 10)
        y -= 16
        for charge in order.extra_charges:
            p.drawString(55, y, charge.name[:40])
            p.drawRightString(540, y, f"{charge.amount:.2f}")
            y -= 14

    totals = order_totals_breakdown(order)
    y -= 4
    p.line(360, y, 540, y)
    y -= 16
    p.drawRightString(510, y, "Subtotal:")
    p.drawRightString(540, y, f"{totals['subtotal']:.2f}")
    y -= 14
    p.drawRightString(510, y, "Discount:")
    p.drawRightString(540, y, f"- {totals['discount_amount']:.2f}")
    y -= 14
    p.drawRightString(510, y, "Deposit:")
    p.drawRightString(540, y, f"{order.deposit:.2f}")
    y -= 16
    p.setFont("Helvetica-Bold", 11)
    p.drawRightString(510, y, "Final Amount:")
    p.drawRightString(540, y, f"{totals['total_amount']:.2f}")

    y -= 26
    p.setFont("Helvetica", 9)
    p.drawString(40, y, "Generated by NERAA RENTAL HOUSE ERP")

    p.showPage()
    p.save()
    pdf = buffer.getvalue()
    buffer.close()
    return pdf


def build_packing_slip_pdf(order):
    width, height = 3 * inch, 2 * inch
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=(width, height))

    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "logo.png")
    if os.path.exists(logo_path):
        p.drawImage(logo_path, 6, height - 28, width=22, height=22, preserveAspectRatio=True, mask="auto")

    p.setFont("Helvetica-Bold", 8)
    p.drawString(32, height - 14, "NERAA RENTAL HOUSE")
    p.setFont("Helvetica", 7)
    p.drawString(6, height - 38, f"Customer: {order.customer.name[:26]}")
    p.drawString(6, height - 49, f"Bill: {order.bill_number}")
    codes = ", ".join([row.product.product_code for row in order.items])[:40]
    p.drawString(6, height - 60, f"Products: {codes}")
    p.drawString(6, height - 71, f"Delivery: {order.delivery_date.strftime('%d-%b-%y')}")
    p.drawString(6, height - 82, f"Return: {order.return_date.strftime('%d-%b-%y')}")
    accessories = ", ".join([a.remarks for a in order.accessories])[:42] or "-"
    p.drawString(6, height - 93, f"Accessories: {accessories}")

    p.rect(3, 3, width - 6, height - 6)
    p.showPage()
    p.save()
    pdf = buffer.getvalue()
    buffer.close()
    return pdf


def build_payment_receipt_pdf(order, payment):
    buffer = io.BytesIO()
    p = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter

    logo_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "logo.png")
    if os.path.exists(logo_path):
        p.drawImage(logo_path, 40, height - 90, width=60, height=60, preserveAspectRatio=True, mask="auto")

    p.setFont("Helvetica-Bold", 18)
    p.drawString(110, height - 60, "NERAA RENTAL HOUSE")
    p.setFont("Helvetica", 10)
    p.drawString(110, height - 78, "Payment Receipt")
    p.line(40, height - 98, width - 40, height - 98)

    totals = order_totals_breakdown(order)
    p.setFont("Helvetica-Bold", 11)
    p.drawString(40, height - 124, f"Bill No: {order.bill_number}")
    p.drawString(300, height - 124, f"Receipt Ref: PAY-{payment.id:05d}")
    p.setFont("Helvetica", 10)
    p.drawString(40, height - 142, f"Customer: {order.customer.name}")
    p.drawString(40, height - 157, f"Phone: {order.customer.primary_phone}")
    p.drawString(40, height - 172, f"Payment Date: {payment.paid_on.strftime('%d-%b-%Y')}")
    p.drawString(300, height - 142, f"Method: {payment.payment_method}")
    p.drawString(300, height - 157, f"Amount: {payment.amount:.2f}")
    p.drawString(300, height - 172, f"Collected By: {payment.created_by_user.username if payment.created_by_user else '-'}")
    if payment.reference:
        p.drawString(40, height - 187, f"Reference: {payment.reference[:70]}")
    if payment.notes:
        p.drawString(40, height - 202, f"Notes: {payment.notes[:80]}")

    y = height - 238
    p.setFillColor(colors.HexColor("#f1f5f9"))
    p.rect(40, y - 6, width - 80, 18, fill=1, stroke=0)
    p.setFillColor(colors.black)
    p.setFont("Helvetica-Bold", 10)
    p.drawString(45, y, "Financial Snapshot")

    p.setFont("Helvetica", 10)
    y -= 24
    p.drawString(45, y, f"Final Amount: {totals['total_amount']:.2f}")
    y -= 16
    p.drawString(45, y, f"Deposit: {order.deposit:.2f}")
    y -= 16
    p.drawString(45, y, f"Total Paid: {totals['paid_total']:.2f}")
    y -= 16
    p.setFont("Helvetica-Bold", 10)
    p.drawString(45, y, f"Balance Due: {totals['balance_due']:.2f}")

    p.setFont("Helvetica", 9)
    p.drawString(40, 42, f"Generated: {datetime.utcnow().strftime('%d-%b-%Y %H:%M UTC')}")
    p.drawString(40, 28, "NERAA RENTAL HOUSE ERP")

    p.showPage()
    p.save()
    pdf = buffer.getvalue()
    buffer.close()
    return pdf
