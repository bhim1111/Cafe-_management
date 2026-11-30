# Hearth & Bean Cafe POS

A Django-based cafe point of sale and operations dashboard. SQLite is the default database; uploaded product and cafe images are stored locally under `media/`.

## Features

- Staff login with Admin, Manager, Cashier and Kitchen roles. User accounts and permissions are managed by an administrator.
- Customer credit accounts with limits, outstanding balances, charge history, repayments and receivables reporting.
- Dedicated credit account management with balance summaries, repayments and signed balance adjustments.
- Later partial payments can collect cash/card/digital and add the remainder to the selected customer's due without applying the configured credit limit; full credit sales remain limit-checked.
- Product add-ons with historical receipt names/prices, plus an admin-only staff role and account-status management page.
- POS cart with product/category search, dine-in/takeaway/delivery, discounts, tax, customer selection and an order review before saving; saved orders reach the kitchen immediately and can be paid later from order details.
- Atomic order creation with historical item prices and recipe-based inventory deduction, plus one-time later payment recording, cash change and customer-credit settlement.
- Order history with unpaid payment and pending-order edit actions; available/reserved/occupied table management, table-originated dine-in orders and transfer; live kitchen queue and 80mm print stylesheet for receipts.
- Product and category maintenance, image uploads, ingredients, recipes, adjustments, stock movement history, supplier purchases, expenses and customers.
- Daily/weekly/monthly revenue and payment reports, best sellers, inventory snapshots, and sales dashboard chart.
- Dashboard day totals and order list roll over using the cafe's Asia/Kathmandu date; orders and payments are retained in order history.
- Daily cash closing reconciles opening float, recorded cash receipts, manual cash paid-outs and counted cash; saved closings remain in a dated history.
- Django admin for staff users, role profiles and operational data.

## Run locally

Python 3.10+ is recommended.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Visit `http://127.0.0.1:8000/` and sign in with the superuser created above. Create staff user accounts in Django admin; administrators can assign or update roles from the Staff page.

## Configure the cafe

1. Sign in as a superuser and open **Settings** to set cafe name, logo, address, currency, tax rate, receipt footer and available payment methods.
2. Create menu categories and products. Product images accept validated image uploads.
3. Add tables, ingredients and suppliers. Add product recipes to enable automatic stock deduction.
4. Record supplier purchases from Inventory; confirmed purchases add stock immediately.

The starter configuration uses NPR and a zero tax rate until configured. No demo credentials or sample transactions are included.

## Roles

- **Admin / Manager:** product, category, table, inventory, supplier/recipe, expense and settings maintenance; operational screens.
- **Cashier:** POS checkout, orders, tables, customers and read-only inventory/reports.
- **Kitchen staff:** kitchen queue and order preparation/readiness updates.
- **Superusers:** unrestricted access.

## Production notes

Set a unique `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=0`, and comma-separated `DJANGO_ALLOWED_HOSTS` before deployment. HTTPS redirect and secure session/CSRF cookies are enabled when debug is disabled. Set `DJANGO_SECURE_HSTS_SECONDS` only after HTTPS is verified across the full site. Configure static/media hosting and production database/backups for multi-terminal use. SQLite is intended for local startup and a single-site trial, not high-concurrency production.

## Checks

```bash
python manage.py check
python manage.py test
```
