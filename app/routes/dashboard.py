from datetime import date, timedelta

from flask import Blueprint, render_template
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy import desc, func

from app import db
from app.models import (
    AuditLog,
    ORDER_STAGES,
    Order,
    OrderItem,
    Product,
    ReturnInspection,
    User,
)
from app.services import update_return_due_orders

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.route("/dashboard")
@login_required
def index():
    try:
        update_return_due_orders()
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()

    if current_user.role == "Admin":
        return render_admin_dashboard()
    return render_staff_dashboard()


def render_admin_dashboard():
    stage_counts = {
        stage: Order.query.filter_by(status=stage).count() for stage in ORDER_STAGES
    }
    stage_palette = {
        "Draft": "bg-slate-100 text-slate-700 border-slate-300",
        "Pending": "bg-amber-100 text-amber-800 border-amber-300",
        "Approved": "bg-sky-100 text-sky-800 border-sky-300",
        "Out for Delivery": "bg-indigo-100 text-indigo-800 border-indigo-300",
        "Delivered": "bg-blue-100 text-blue-800 border-blue-300",
        "Return Due": "bg-rose-100 text-rose-800 border-rose-300",
        "Returned": "bg-emerald-100 text-emerald-800 border-emerald-300",
        "Completed": "bg-green-100 text-green-800 border-green-300",
        "Cancelled": "bg-zinc-100 text-zinc-700 border-zinc-300",
    }

    today = date.today()
    first_day = today.replace(day=1)
    tomorrow = today + timedelta(days=1)

    revenue = (
        db.session.query(func.coalesce(func.sum(Order.total_amount), 0))
        .filter(Order.status != "Cancelled")
        .filter(Order.created_at >= first_day)
        .scalar()
        or 0
    )
    deliver_tomorrow = Order.query.filter(
        Order.delivery_date == tomorrow,
        Order.status.in_(["Pending", "Approved", "Out for Delivery"]),
    ).count()
    return_today = Order.query.filter(
        Order.return_date == today,
        Order.status.in_(["Approved", "Out for Delivery", "Delivered", "Return Due"]),
    ).count()
    pending_inspection = (
        Order.query.outerjoin(ReturnInspection, ReturnInspection.order_id == Order.id)
        .filter(Order.status == "Returned")
        .filter(ReturnInspection.id.is_(None))
        .count()
    )

    low_stock = Product.query.filter(Product.quantity <= 2).order_by(Product.quantity.asc()).all()

    top_rented = (
        db.session.query(
            Product.name,
            Product.product_code,
            func.coalesce(func.sum(OrderItem.quantity), 0).label("qty"),
        )
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id)
        .filter(Order.status != "Cancelled")
        .group_by(Product.id)
        .order_by(desc("qty"))
        .limit(5)
        .all()
    )
    top_labels = [row.product_code for row in top_rented]
    top_values = [int(row.qty) for row in top_rented]

    receivable_orders = Order.query.filter(Order.status != "Cancelled").all()
    outstanding_receivables = 0.0
    for order in receivable_orders:
        base_total = sum(item.quantity * item.unit_price for item in order.items)
        extra_total = sum(charge.amount for charge in order.extra_charges)
        subtotal = base_total + extra_total
        discount_amount = 0.0
        if order.discount_type == "percent":
            discount_amount = (order.discount_value / 100.0) * subtotal
        elif order.discount_type == "fixed":
            discount_amount = order.discount_value
        discount_amount = max(0, min(discount_amount, subtotal))
        total_amount = max(subtotal - discount_amount, 0)
        payable_after_deposit = max(total_amount - (order.deposit or 0), 0)
        paid_total = sum(p.amount for p in order.payments)
        outstanding_receivables += max(payable_after_deposit - paid_total, 0)

    staff_performance = (
        db.session.query(
            User.full_name,
            User.username,
            func.coalesce(func.count(Order.id), 0).label("orders_count"),
        )
        .outerjoin(Order, Order.created_by == User.id)
        .filter(User.role == "Staff")
        .group_by(User.id)
        .order_by(desc("orders_count"))
        .all()
    )
    staff_labels = [row.username for row in staff_performance]
    staff_values = [int(row.orders_count) for row in staff_performance]

    recent_activities = (
        AuditLog.query.order_by(AuditLog.created_at.desc()).limit(12).all()
    )

    return render_template(
        "dashboard/admin.html",
        stage_counts=stage_counts,
        stage_palette=stage_palette,
        revenue=revenue,
        deliver_tomorrow=deliver_tomorrow,
        return_today=return_today,
        pending_inspection=pending_inspection,
        outstanding_receivables=outstanding_receivables,
        low_stock=low_stock,
        top_rented=top_rented,
        staff_performance=staff_performance,
        top_labels=top_labels,
        top_values=top_values,
        staff_labels=staff_labels,
        staff_values=staff_values,
        recent_activities=recent_activities,
    )


def render_staff_dashboard():
    my_orders = (
        Order.query.filter_by(created_by=current_user.id)
        .order_by(Order.created_at.desc())
        .limit(10)
        .all()
    )
    my_summary = (
        db.session.query(Order.status, func.count(Order.id))
        .filter(Order.created_by == current_user.id)
        .group_by(Order.status)
        .all()
    )
    summary_map = {k: v for k, v in my_summary}

    return render_template(
        "dashboard/staff.html",
        my_orders=my_orders,
        summary_map=summary_map,
    )
