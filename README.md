# NERAA RENTAL HOUSE

Professional Odoo-style clothing rental management system built with Flask.

## Stack

- Flask
- SQLAlchemy (SQLite)
- Flask-Login
- Tailwind CSS
- Chart.js
- ReportLab

## Setup

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python run.py
```

`run.py` starts Flask debug mode with auto-reload enabled.

Open: `http://127.0.0.1:5000`

Default admin credentials:

- Username: `admin`
- Password: `admin123`

## First Login Flow

1. Open `http://127.0.0.1:5000/login`
2. Login as admin
3. Go to `Rental Settings` in sidebar and configure:
   - minimal rental days
   - delay cost per day
   - blocked weekdays
4. Add products (single or bulk CSV)
5. Create orders

## If You Previously Saw Internal Server Error

Run these cleanup steps once, then restart:

```powershell
Remove-Item -Force instance\neraa.db, instance\neraa.db-journal -ErrorAction SilentlyContinue
Remove-Item -Force instance\neraa_rental.db, instance\neraa_rental.db-journal -ErrorAction SilentlyContinue
Remove-Item -Force instance\neraa_erp.db, instance\neraa_erp.db-journal -ErrorAction SilentlyContinue
```

The app now uses `instance/neraa_erp.db` by default.

## Implemented Modules

- Role-based authentication (Admin, Staff)
- Product management with booking history + availability view
- Direct product image upload (file-based, no URL required)
- Bulk product import via CSV (with validations)
- Product CSV export
- Product rental slab pricing (hour/day/week/month)
- Order workflow with strict stage controls
- Create-order product lookup by product code with inline image preview
- Anti-overlap booking validation (server-side)
- Accessories and extra charges support
- Discount + deposit handling
- Rental settings (min days, blocked weekdays, late fee rules)
- Auto late return fee on Returned stage
- Invoice PDF and 3x2 packing slip PDF
- Inline print endpoints/buttons for invoice and packing slip
- Order payment tracking (method, reference, paid date, notes)
- Payment receipt PDF generation
- Return inspection with auto damage/cleaning charges
- Order CSV export with balance due
- Admin + Staff dashboards with charts
- Search/filter (phone, bill number, product code, date range, status)
- Admin kanban board with drag/drop stage updates
- Order activity timeline and audit logs
- Admin order delete action (staff blocked)
- Admin staff creation/removal
- SQLite backup download
- Dark mode toggle with local storage
- Friendly 403/404/500 error pages

## Notes

- SQLite runs with compatibility pragmas to reduce Windows disk journal errors.
- Database file is stored at `instance/neraa_erp.db` unless `DATABASE_URL` is set.
