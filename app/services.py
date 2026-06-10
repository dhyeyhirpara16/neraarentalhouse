import math
from datetime import date, timedelta

from flask import abort
from flask_login import current_user
from sqlalchemy import func

from app import db
from app.models import (
    ACTIVE_BOOKING_STATUSES,
    ORDER_STAGES,
    AuditLog,
    ExtraCharge,
    Order,
    OrderActivity,
    OrderItem,
    PackingSlip,
    Product,
    ProductRentalPrice,
    RentalSetting,
)


def role_required(*roles):
    def decorator(view_func):
        from functools import wraps

        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if current_user.role not in roles:
                abort(403)
            return view_func(*args, **kwargs)

        return wrapped

    return decorator


def log_audit(user_id, action, target_type=None, target_id=None, details=None):
    db.session.add(
        AuditLog(
            user_id=user_id,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id else None,
            details=details,
        )
    )


def log_order_activity(order_id, user_id, action, details=None):
    db.session.add(
        OrderActivity(order_id=order_id, user_id=user_id, action=action, details=details)
    )


def can_set_status(user_role, new_status):
    if new_status not in ORDER_STAGES:
        return False
    if user_role == "Admin":
        return True
    return ORDER_STAGES.index(new_status) <= ORDER_STAGES.index("Pending")


def can_transition_status(user_role, old_status, new_status):
    if not can_set_status(user_role, new_status):
        return False
    if new_status == old_status:
        return True
    if user_role != "Admin":
        allowed = {"Draft", "Pending"}
        return old_status in allowed and new_status in allowed
    return True


def validate_booking_conflicts(order_items, delivery_date, return_date, exclude_order_id=None):
    conflicts = []

    for item in order_items:
        product_id = int(item.get("product_id"))
        quantity = int(item.get("quantity", 1))
        product = Product.query.get(product_id)
        if not product:
            conflicts.append(f"Product ID {product_id} was not found.")
            continue

        overlapping_query = (
            db.session.query(func.coalesce(func.sum(OrderItem.quantity), 0))
            .join(Order, Order.id == OrderItem.order_id)
            .filter(OrderItem.product_id == product_id)
            .filter(Order.status.in_(ACTIVE_BOOKING_STATUSES))
            .filter(Order.delivery_date <= return_date)
            .filter(Order.return_date >= delivery_date)
        )

        if exclude_order_id:
            overlapping_query = overlapping_query.filter(Order.id != exclude_order_id)

        overlapping_qty = overlapping_query.scalar() or 0
        if overlapping_qty + quantity > product.quantity:
            conflicts.append(
                f"{product.product_code} is already booked in overlapping dates "
                f"(available: {max(product.quantity - overlapping_qty, 0)}, requested: {quantity})."
            )

    return conflicts


def calculate_order_totals(items_payload, charges_payload, discount_type, discount_value):
    base_total = 0.0
    for row in items_payload:
        unit_price = float(row.get("unit_price", 0) or 0)
        quantity = int(row.get("quantity", 1) or 1)
        base_total += unit_price * quantity

    extra_total = 0.0
    for charge in charges_payload:
        extra_total += float(charge.get("amount", 0) or 0)

    subtotal = base_total + extra_total
    discount_value = float(discount_value or 0)
    discount_amount = 0.0

    if discount_type == "percent":
        discount_amount = (discount_value / 100.0) * subtotal
    elif discount_type == "fixed":
        discount_amount = discount_value

    discount_amount = max(0.0, min(discount_amount, subtotal))
    total_amount = max(subtotal - discount_amount, 0.0)

    return {
        "base_total": round(base_total, 2),
        "extra_total": round(extra_total, 2),
        "subtotal": round(subtotal, 2),
        "discount_amount": round(discount_amount, 2),
        "total_amount": round(total_amount, 2),
    }


def ensure_packing_slip(order):
    if order.status == "Approved" and not order.packing_slip:
        db.session.add(PackingSlip(order_id=order.id))


def update_return_due_orders():
    today = date.today()
    orders = Order.query.filter(
        Order.status.in_(["Approved", "Out for Delivery", "Delivered"]),
        Order.return_date <= today,
    ).all()
    for order in orders:
        order.status = "Return Due"


def get_rental_settings():
    return RentalSetting.get_singleton()


def rental_duration_days(delivery_date, return_date):
    if not delivery_date or not return_date:
        return 0
    return max((return_date - delivery_date).days + 1, 1)


def period_to_days(unit, duration):
    duration = max(int(duration or 1), 1)
    if unit == "hour":
        return max(duration / 24.0, 1 / 24.0)
    if unit == "week":
        return duration * 7
    if unit == "month":
        return duration * 30
    return duration


def get_best_rental_unit_price(product, duration_days):
    if not product:
        return 0.0
    if duration_days <= 0:
        return float(product.price or 0)

    lines = ProductRentalPrice.query.filter_by(product_id=product.id).all()
    if not lines:
        return float(product.price or 0)

    best_cost = None
    for line in lines:
        period_days = period_to_days(line.period_unit, line.duration)
        units_needed = max(math.ceil(duration_days / period_days), 1)
        total = units_needed * float(line.price or 0)
        if best_cost is None or total < best_cost:
            best_cost = total

    fallback_price = float(product.price or 0)
    if best_cost is None:
        return fallback_price
    if fallback_price > 0:
        return min(best_cost, fallback_price)
    return best_cost


def validate_rental_calendar(delivery_date, return_date):
    errors = []
    settings = get_rental_settings()
    today = date.today()

    if delivery_date and not settings.allow_backdated_delivery and delivery_date < today:
        errors.append("Backdated delivery is disabled in rental settings.")

    duration_days = rental_duration_days(delivery_date, return_date)
    if duration_days and duration_days < max(settings.minimal_rental_days, 1):
        errors.append(
            f"Minimum rental duration is {settings.minimal_rental_days} day(s)."
        )

    unavailable = settings.unavailable_weekday_set
    if unavailable and delivery_date and return_date:
        current = delivery_date
        while current <= return_date:
            if current.weekday() in unavailable:
                errors.append(
                    f"Selected dates include blocked weekday ({current.strftime('%A')}) on {current.isoformat()}."
                )
                break
            current += timedelta(days=1)

    return errors


def apply_late_fee_if_needed(order, force_actual_return_date=None):
    settings = get_rental_settings()
    if not settings.auto_apply_delay_cost:
        return 0.0

    actual_date = force_actual_return_date or order.actual_return_date or date.today()
    order.actual_return_date = actual_date
    late_days = max((actual_date - order.return_date).days, 0)
    amount = round(late_days * float(settings.delay_cost_per_day or 0), 2)

    order.late_days = late_days
    order.late_fee_amount = amount

    existing = ExtraCharge.query.filter_by(order_id=order.id, name="Late Return Fee").first()
    if amount <= 0:
        if existing:
            db.session.delete(existing)
        return 0.0

    if existing:
        existing.amount = amount
        existing.remarks = f"Auto: {late_days} late day(s)"
    else:
        db.session.add(
            ExtraCharge(
                order_id=order.id,
                name="Late Return Fee",
                amount=amount,
                remarks=f"Auto: {late_days} late day(s)",
            )
        )
    return amount
