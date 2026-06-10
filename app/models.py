from datetime import date, datetime

from flask_login import UserMixin

from app import db, login_manager

ORDER_STAGES = [
    "Draft",
    "Pending",
    "Approved",
    "Out for Delivery",
    "Delivered",
    "Return Due",
    "Returned",
    "Completed",
    "Cancelled",
]

ACTIVE_BOOKING_STATUSES = {
    "Pending",
    "Approved",
    "Out for Delivery",
    "Delivered",
    "Return Due",
}


@login_manager.user_loader
def load_user(user_id):
    from app import db

    try:
        return User.query.get(int(user_id))
    except Exception:
        db.session.rollback()
        return None


class TimestampMixin:
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class User(UserMixin, TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    full_name = db.Column(db.String(120), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="Staff")
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    orders_created = db.relationship("Order", back_populates="created_by_user", lazy=True)
    audit_logs = db.relationship("AuditLog", back_populates="user", lazy=True)
    payments_added = db.relationship("OrderPayment", back_populates="created_by_user", lazy=True)
    inspections_done = db.relationship(
        "ReturnInspection", back_populates="inspected_by_user", lazy=True
    )

    def __repr__(self):
        return f"<User {self.username}>"


class Product(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_code = db.Column(db.String(50), unique=True, nullable=False, index=True)
    name = db.Column(db.String(150), nullable=False)
    price = db.Column(db.Float, nullable=False, default=0.0)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    image = db.Column(db.String(255), nullable=True)
    internal_notes = db.Column(db.Text, nullable=True)

    order_items = db.relationship("OrderItem", back_populates="product", lazy=True)
    rental_prices = db.relationship(
        "ProductRentalPrice",
        back_populates="product",
        cascade="all, delete-orphan",
        lazy=True,
        order_by="ProductRentalPrice.duration.asc()",
    )

    @property
    def booked_quantity(self):
        return sum(
            item.quantity
            for item in self.order_items
            if item.order and item.order.status in ACTIVE_BOOKING_STATUSES
        )

    @property
    def available_quantity(self):
        return max(self.quantity - self.booked_quantity, 0)

    @property
    def status(self):
        if self.quantity <= 2:
            return "Low Stock"
        if self.available_quantity == 0:
            return "Fully Booked"
        return f"Available ({self.available_quantity})"

    def __repr__(self):
        return f"<Product {self.product_code}>"


class Customer(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    primary_phone = db.Column(db.String(25), nullable=False, index=True)
    secondary_phone = db.Column(db.String(25), nullable=True)
    address = db.Column(db.Text, nullable=False)
    notes = db.Column(db.Text, nullable=True)

    orders = db.relationship("Order", back_populates="customer", lazy=True)

    def __repr__(self):
        return f"<Customer {self.name}>"


class Order(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bill_number = db.Column(db.String(30), unique=True, nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customer.id"), nullable=False)
    delivery_date = db.Column(db.Date, nullable=False, index=True)
    return_date = db.Column(db.Date, nullable=False, index=True)
    status = db.Column(db.String(30), nullable=False, default="Draft", index=True)
    actual_return_date = db.Column(db.Date, nullable=True)
    late_days = db.Column(db.Integer, nullable=False, default=0)
    late_fee_amount = db.Column(db.Float, nullable=False, default=0.0)

    discount_type = db.Column(db.String(20), nullable=True)  # percent / fixed
    discount_value = db.Column(db.Float, nullable=False, default=0.0)
    deposit = db.Column(db.Float, nullable=False, default=0.0)
    total_amount = db.Column(db.Float, nullable=False, default=0.0)

    created_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    customer = db.relationship("Customer", back_populates="orders")
    created_by_user = db.relationship("User", back_populates="orders_created")
    items = db.relationship(
        "OrderItem", back_populates="order", cascade="all, delete-orphan", lazy=True
    )
    accessories = db.relationship(
        "Accessory", back_populates="order", cascade="all, delete-orphan", lazy=True
    )
    extra_charges = db.relationship(
        "ExtraCharge", back_populates="order", cascade="all, delete-orphan", lazy=True
    )
    activities = db.relationship(
        "OrderActivity", back_populates="order", cascade="all, delete-orphan", lazy=True
    )
    packing_slip = db.relationship(
        "PackingSlip", back_populates="order", uselist=False, cascade="all, delete-orphan"
    )
    payments = db.relationship(
        "OrderPayment", back_populates="order", cascade="all, delete-orphan", lazy=True
    )
    return_inspection = db.relationship(
        "ReturnInspection",
        back_populates="order",
        uselist=False,
        cascade="all, delete-orphan",
    )

    @staticmethod
    def next_bill_number():
        current_year = date.today().year
        prefix = f"NRH-{current_year}-"
        latest = (
            Order.query.filter(Order.bill_number.like(f"{prefix}%"))
            .order_by(Order.id.desc())
            .first()
        )
        if not latest:
            return f"{prefix}0001"

        sequence = int(latest.bill_number.split("-")[-1]) + 1
        return f"{prefix}{sequence:04d}"

    def __repr__(self):
        return f"<Order {self.bill_number}>"


class OrderItem(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False, default=1)
    unit_price = db.Column(db.Float, nullable=False, default=0.0)

    order = db.relationship("Order", back_populates="items")
    product = db.relationship("Product", back_populates="order_items")


class Accessory(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False)
    remarks = db.Column(db.String(255), nullable=False)

    order = db.relationship("Order", back_populates="accessories")


class ExtraCharge(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    remarks = db.Column(db.String(255), nullable=True)

    order = db.relationship("Order", back_populates="extra_charges")


class OrderActivity(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    action = db.Column(db.String(80), nullable=False)
    details = db.Column(db.Text, nullable=True)

    order = db.relationship("Order", back_populates="activities")
    user = db.relationship("User")


class AuditLog(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    action = db.Column(db.String(120), nullable=False)
    target_type = db.Column(db.String(50), nullable=True)
    target_id = db.Column(db.String(50), nullable=True)
    details = db.Column(db.Text, nullable=True)

    user = db.relationship("User", back_populates="audit_logs")


class PackingSlip(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), unique=True, nullable=False)

    order = db.relationship("Order", back_populates="packing_slip")


class ProductRentalPrice(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False, index=True)
    duration = db.Column(db.Integer, nullable=False, default=1)
    period_unit = db.Column(db.String(20), nullable=False, default="day")  # hour/day/week/month
    price = db.Column(db.Float, nullable=False, default=0.0)

    product = db.relationship("Product", back_populates="rental_prices")


class RentalSetting(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    minimal_rental_days = db.Column(db.Integer, nullable=False, default=1)
    delay_cost_per_day = db.Column(db.Float, nullable=False, default=0.0)
    unavailable_weekdays = db.Column(db.String(64), nullable=True, default="")
    auto_apply_delay_cost = db.Column(db.Boolean, nullable=False, default=True)
    allow_backdated_delivery = db.Column(db.Boolean, nullable=False, default=False)

    @property
    def unavailable_weekday_set(self):
        if not self.unavailable_weekdays:
            return set()
        output = set()
        for item in self.unavailable_weekdays.split(","):
            item = item.strip()
            if not item:
                continue
            try:
                value = int(item)
            except ValueError:
                continue
            if 0 <= value <= 6:
                output.add(value)
        return output

    @classmethod
    def get_singleton(cls):
        row = cls.query.first()
        if row:
            return row
        row = cls()
        db.session.add(row)
        db.session.flush()
        return row


class OrderPayment(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    payment_method = db.Column(db.String(40), nullable=False, default="Cash")
    reference = db.Column(db.String(120), nullable=True)
    paid_on = db.Column(db.Date, nullable=False, default=date.today)
    notes = db.Column(db.Text, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    order = db.relationship("Order", back_populates="payments")
    created_by_user = db.relationship("User", back_populates="payments_added")


class ReturnInspection(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), unique=True, nullable=False)
    inspected_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    condition_notes = db.Column(db.Text, nullable=True)
    damage_fee = db.Column(db.Float, nullable=False, default=0.0)
    cleaning_fee = db.Column(db.Float, nullable=False, default=0.0)
    inspected_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    order = db.relationship("Order", back_populates="return_inspection")
    inspected_by_user = db.relationship("User", back_populates="inspections_done")
