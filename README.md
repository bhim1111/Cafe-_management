# Hearth & Bean Cafe POS

A Django-based multi-restaurant point of sale and operations dashboard. Restaurants have isolated menus, orders, staff, inventory, customers, and settings. PostgreSQL is the database (set `DATABASE_URL`; local development with `DJANGO_DEBUG=1` defaults to `postgresql:///cafe_pos`); uploaded product and cafe images use the configured media storage.

The interface uses the Baker's Street brand palette: deep burgundy and warm ivory.

## Features

- Staff login with Admin, Manager, Cashier and Kitchen roles. User accounts and permissions are managed by an administrator.
- Restaurant workspace signup with the creator assigned as that restaurant's administrator; tenant-owned records are scoped to the signed-in staff member's restaurant.
- Email-verified restaurant onboarding with a 14-day trial, signup throttling and a shared-cache option for multi-worker deployments.
- One NPR 1,499/month restaurant plan with eSewa checkout, server-side payment verification, idempotent renewals and subscription access controls.
- Customer credit accounts with limits, outstanding balances, charge history, repayments and receivables reporting.
- Customer loyalty points earned on paid purchases, redeemable as POS discounts with configurable earn and redemption rates; cancelled orders reverse their reward points.
- Dedicated credit account management with balance summaries, repayments and signed balance adjustments.
- Partial payments can collect cash/card/digital and put the remainder on the selected customer's credit account; like full credit sales, this requires a credit-enabled customer and stays within their credit limit.
- Product add-ons with historical receipt names/prices, plus an admin-only staff role and account-status management page.
- Basic HR and payroll for admins and managers: employee records (position, contact, join date, bank details, optional staff login) with monthly, daily or hourly pay; monthly draft payslips worked out from the pay rate and completed attendance shifts; allowances and deductions (advances, leave, SSF/tax entered manually); printable payslips; and paying a payslip records it under Expenses as "Salaries & wages" so profit reports include it.
- Staff attendance clock-in/clock-out with shift history; managers and admins can view the restaurant team while other staff see only their own records.
- Drag-and-drop CSV/XLSX menu import with a preview/review step and duplicate-item skipping.
- POS cart with product/category search, dine-in/takeaway/delivery, discounts, tax, customer selection and an order review before saving; saved orders reach the kitchen immediately and can be paid later from order details.
- Table QR ordering with a searchable public, restaurant-scoped menu, optional product add-ons and guest notes; submitted orders enter the kitchen unpaid, and staff can view or print each table's QR code. The full staff POS and customer QR menus are installable home-screen web apps with platform-specific guidance; order and payment actions still require an internet connection and are never queued offline.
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

1. Create a restaurant workspace from the sign-in page, or sign in to an existing staff account. The workspace creator is its administrator.
2. Open **Settings** to set cafe name, logo, address, currency, tax rate, receipt footer, available payment methods, and loyalty earn/redemption rates. By default customers earn 1 point per whole currency unit paid and 100 points redeem for 1 currency unit off.
3. Create menu categories and products. Product images accept validated image uploads.
   To add many items together, open **Products → Import menu** and drag in a CSV or Excel `.xlsx` file. Include `item` (or `name`) and `price` column headers, plus an optional `category` column. Review the parsed products before confirming the import; matching items already in the category are skipped.
4. Add tables with an optional display name (for example, Patio or Window) alongside the required table number; blank names continue to display as `Table <number>`. The **Tables** page shows a unique QR code for each table. Guests can scan it to browse the available menu and send orders to the kitchen; payment is collected by staff later. Add ingredients and suppliers, then add product recipes to enable automatic stock deduction.
5. Record supplier purchases from Inventory; confirmed purchases add stock immediately.

The starter configuration uses NPR and a zero tax rate until configured. No demo credentials or sample transactions are included.

## Subscriptions and onboarding

New workspaces are inactive until their owner verifies their email. The 14-day trial starts at verification. The current plan is NPR 1,499 per restaurant per month and includes the existing POS features. Paid periods are extended only after eSewa confirms the payment through its server-side transaction-status endpoint. The app allows seven days after a paid period ends to complete a renewal.

eSewa ePay uses a customer-initiated one-time payment; renewals are manual and the app does not automatically charge an eSewa account. Configure the merchant product code and secret key before enabling checkout. Never put live credentials in source control:

```text
ESEWA_PRODUCT_CODE=<merchant product code>
ESEWA_SECRET_KEY=<merchant secret key>
ESEWA_TEST_MODE=1
SUBSCRIPTION_PRICE=1499.00
SUBSCRIPTION_CURRENCY=NPR
```

Set `ESEWA_TEST_MODE=0` only for production credentials. For Render deployments, verification email can use Resend over HTTPS instead of SMTP. Set `RESEND_API_KEY` and `DEFAULT_FROM_EMAIL` to a sender address on a domain verified with Resend. The app selects Resend automatically when that key is present. Alternatively, configure SMTP using `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` (port 587) or `EMAIL_USE_SSL` (port 465), and `DEFAULT_FROM_EMAIL`. Email is optional for building and starting the app; without a configured provider, the verification link is written to application logs and is not delivered to an inbox. Configure SPF/DKIM for the sender domain and check the provider's delivery logs and the recipient's spam folder. Signup throttles are backed by Django's cache. For a multi-worker deployment, configure a shared Redis cache with `REDIS_URL`; the local-memory fallback is per-process.

### Owner console (platform owner)

Superusers get an **Owner console** at `/owner/` (also linked at the bottom of the sidebar). It lists every cafe with its status (trial, paid, overdue, expired, suspended, not verified), the money received this month and last month, expected monthly income, and recent payments.

On a cafe's page the owner can:
- **Record payment** received by bank transfer, Khalti, eSewa or cash, for 1–24 months. Access is extended from the end of the trial or the current paid period, or from today if that has already passed.
- **Void** the newest payment if it was entered by mistake. Its time is taken back.
- **Extend a trial**, **set the end date by hand**, or **suspend / reactivate** the cafe. Suspended cafes' staff only see the Subscription page.
- **Open their workspace** to help them. This works only for a superuser account that isn't also a cafe staff member.

Every change is recorded in the cafe's history (also read-only in Django admin under *Subscription events*).

Tell cafes how to pay you with `SUBSCRIPTION_PAYMENT_INSTRUCTIONS`. Use `\n` for new lines, for example `Khalti: 98XXXXXXXX\nBank: Bank name, A/C 0123..., Name`. It appears on every cafe's Subscription page.

### Rate limiting and client IPs

Signup, verification resend, QR ordering and sign-in are rate limited per visitor. Behind a proxy the app must know which header holds the real visitor address, or every visitor shares one limit:

```text
CLIENT_IP_HEADER=True-Client-IP   # default on Render (Cloudflare sets it); leave empty to use REMOTE_ADDR
TRUSTED_PROXY_COUNT=0             # or: number of your own proxies appending to X-Forwarded-For
LOGIN_FAILURE_LIMIT_PER_USERNAME=5
LOGIN_FAILURE_LIMIT_PER_IP=20
LOGIN_FAILURE_WINDOW_SECONDS=900
```

Only trust a header that your proxy always overwrites; a header that clients can send directly can be forged. Sign-in blocks a username after 5 failed attempts and an address after 20 failed attempts, for 15 minutes; a successful sign-in clears that username's count. Use a shared Redis cache (`REDIS_URL`) in production so all workers share the counts.

For Resend, add these environment variables in the hosting dashboard (do not commit the API key):

```text
RESEND_API_KEY=re_...
DEFAULT_FROM_EMAIL=Cafe POS <verify@your-verified-domain.com>
```

## Customer portal and loyalty

Each cafe has a mobile-first customer portal at `/c/<restaurant-slug>/login/`. Customers sign in with their mobile number and a 4-digit PIN (`PORTAL_LOGIN_METHOD=pin`, the default, needs no SMS service). They choose the PIN when they join on the portal; customers registered at the counter get a PIN from the cashier (POS → customer card → Set PIN), who also resets forgotten PINs. Five wrong PINs lock the number for 15 minutes. To use SMS one-time codes instead, set `PORTAL_LOGIN_METHOD=otp` and configure SMS below. In the portal they see their points, stamp card, rewards and past orders. They see only their own data.

- **Points:** set under *Loyalty → Settings*, for example "every Rs 100 = 5 points; 100 points = Rs 50". Points are earned only on the amount actually paid. They are taken back when an order is cancelled or refunded, and they can be redeemed at the POS.
- **Stamps:** choose the products that earn stamps and create rewards, for example "10 stamps = free coffee". Free items do not earn stamps. A refund takes the stamps back.
- **POS:** cashiers find a customer by mobile number or register them on the spot, then apply points or a stamp reward. Only admins can change the rules or adjust balances by hand, and every adjustment is recorded in the audit trail.
- **Refunds:** managers and admins can refund a settled order in full or in part from the order page. The refund is subtracted from sales, cash closing and reports.

SMS settings (environment variables, only needed with `PORTAL_LOGIN_METHOD=otp`):

```text
SMS_BACKEND=sparrow            # "" disables OTP sign-in; "console" only logs codes (development)
SPARROW_SMS_TOKEN=...
SPARROW_SMS_FROM=...           # sender identity approved by Sparrow SMS
SPARROW_SMS_URL=https://api.sparrowsms.com/v2/sms/   # optional
SMS_ALLOW_CONSOLE=0            # never set to 1 in production
OTP_TTL_SECONDS=300  OTP_RESEND_SECONDS=60  OTP_MAX_ATTEMPTS=5
OTP_MAX_PER_MOBILE_PER_HOUR=5  OTP_MAX_PER_IP_PER_HOUR=20
CUSTOMER_SESSION_SECONDS=2592000
```

Deploying this feature:

```bash
python manage.py migrate          # applies 0020–0024, copies existing points rules, backfills mobile numbers
python manage.py collectstatic --noinput
python manage.py loyalty_maintenance   # run daily: checks balances against the ledger, removes old OTP records
```

Cafes that already used points keep their old rules after the migration. Review them under *Loyalty → Settings*. Two customers who shared a phone number, and customers with landline numbers, cannot use the portal until their number is fixed. The loyalty dashboard shows how many there are.

## Thermal printing: bills and KOT

Bills and KOTs (kitchen order tickets) print on ordinary 58 mm or 80 mm thermal receipt printers through the browser. No extra software is needed.

- **Cafe settings:** choose the receipt printer paper (80 mm or 58 mm). Add a PAN / VAT number if it should appear on bills. Two switches are optional:
  - **Print the KOT automatically when an order is sent to the kitchen** (from the POS)
  - **Print the bill automatically after payment**
- **Print bill:** the button is on the order page, the Orders list and the Receipt page. Only the bill is printed, not the app around it.
- **Print KOT:** the button is on the order page, the Orders list and every Kitchen display ticket. A KOT shows the table or order type, the items with add-ons, the total item count and the order note, but no prices. A second copy is marked **REPRINT · COPY 2**, so the kitchen doesn't make the order twice.
- **Kitchen display:** tick **Auto-print new KOTs on this screen** on the computer connected to the kitchen printer. Every new order prints once, including QR and waiter orders. Leave it on for one screen only.
- **One-time printer setup:** install the printer's driver and set it as the default printer. In the print window, set margins to **None** and turn off **Headers and footers**. To print with no dialog at all, start Chrome with `--kiosk-printing`.

## Roles

- **Admin / Manager:** product, category, table, inventory, supplier/recipe, expense and settings maintenance; operational screens.
- **Cashier:** POS checkout, orders, tables, customers and read-only inventory/reports.
- **Kitchen staff:** kitchen queue and order preparation/readiness updates.
- **Superusers:** unrestricted access.

## Production notes

Settings live in `config/settings/`: `base.py` holds what every environment shares, and `development.py`, `staging.py` and `production.py` hold the differences. `DJANGO_ENV` (`development`, `staging` or `production`) picks one; when it is not set, `DJANGO_DEBUG=1` means development and anything else means production. Debug pages only ever run in development. Staging and production redirect to HTTPS, use secure cookies and send HSTS (one hour on staging, one year on production by default; change it with `DJANGO_SECURE_HSTS_SECONDS`, `0` turns it off). Give staging its own database and secret key.

Set a unique `DJANGO_SECRET_KEY` and comma-separated `DJANGO_ALLOWED_HOSTS` before deployment. On Render, `RENDER_EXTERNAL_HOSTNAME` is automatically allowed and trusted as an HTTPS CSRF origin. If you use a custom domain, add its hostname to `DJANGO_ALLOWED_HOSTS` and its full HTTPS origin (for example, `https://cafe.example.com`) to the comma-separated `DJANGO_CSRF_TRUSTED_ORIGINS`. Run `python manage.py check --deploy` with the production environment variables before going live. Configure static/media hosting and production database/backups for multi-terminal use. SQLite is intended for local startup and a single-site trial, not high-concurrency production. Apply database migrations during deployment.

Set `DATABASE_URL` to a PostgreSQL connection string in production, for example:

```text
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE_NAME
```

## Checks

```bash
python manage.py check
python manage.py test
```
