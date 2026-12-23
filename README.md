# Northline POS — backend

Django API for the POS front end in `../pos`. Plain Django views, no extra framework: every
request is a handful of indexed queries and one JSON encode.

## Run it

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py create_platform_owner --email you@example.com    # prints a generated password
python manage.py seed_demo                                         # optional: a populated demo restaurant
python manage.py runserver 8000        # development
# production-style server (works on Windows too):
python -m waitress --listen=0.0.0.0:8000 --threads=8 config.wsgi:application
```

Then start the front end (`cd ../pos && npm run dev`) — it forwards `/api` to port 8000.

`python manage.py test core` runs the API tests.

## Accounts

| Who | How the account is made | What they see |
| --- | --- | --- |
| Platform owner | `manage.py create_platform_owner` | Console of every restaurant and user; can suspend a restaurant. Also `/admin/`. |
| Restaurant owner | "New restaurant" on the sign-in page | Everything in their restaurant. Gets the **restaurant ID** (`R-XXXX-XXXX-XXXX`). |
| Staff | "Join as staff" with the restaurant ID | Nothing until the owner approves them and picks a role; then that role's screens. |

- Roles belong to the restaurant. Seven are created at sign-up (Owner, Manager, Server, Bartender,
  Host, Cook, Dishwasher); the owner can change the screens and permissions of each and add more
  (Staff → Roles & access). The Owner role always has everything.
- The restaurant ID can be replaced by the owner at any time; the old one stops working.
- Attendance is marked by a person whose role has `markAttendance` (Owner and Manager by default).
  Staff cannot clock themselves in.

## How the front end stays fast and in step

- `GET /api/bootstrap` returns everything a device needs after sign-in in one response, trimmed
  to the caller's role (a cook receives no pay rates, guests, stock or sales history).
- Each area (service, floor, menu, inventory, team, guests, settings) has a change counter on the
  restaurant row. Devices call `GET /api/sync` every 2 seconds with the counters they hold; the
  usual answer is an empty `204`. When something moved, only that area is returned — for cheques,
  only the cheques that changed.
- A change returns the records it touched, so the device that made it needs no second request.
- Changes to one restaurant are applied one at a time (row lock), which keeps cheque numbers,
  table assignments and balances consistent when two tills act at once.

## Rules enforced here (the browser is never trusted)

- Every query is filtered by the caller's restaurant.
- Line names, tax classes and prices come from the menu, not from the request.
- Balances are recalculated with the same arithmetic as the till (`core/tax.py` mirrors
  `src/lib/tax.ts`); a cheque closes only when its balance is zero. Tip and tax province are fixed
  by the first payment.
- `open → void` and `paid → refunded` only, and only for roles with those permissions; discounts
  above 25% need `comp`.
- An approved pay period locks its timesheets.
- Voids, refunds, attendance marks and edits, staff and role changes are written to `AuditLog`.
- Sign-in and sign-up are rate limited; passwords are hashed with Django's PBKDF2.
- Passwords: anyone changes their own (`POST auth/password`). A role with the `resetPasswords`
  permission (Owner and Manager by default) gives a team member a temporary password
  (`POST staff/<id>/password`); it is returned once, the person is signed out everywhere and must
  choose a new password at next sign-in. Only an owner can reset an owner.
- Messages (`POST messages`, `POST messages/<id>/read`, `DELETE messages/<id>`) are text only and
  never leave the restaurant; each person's box has its own change counter (`mail` in `/sync`).

## Delivery apps, online booking, card terminal, cash drawer

**Delivery apps** (Settings → Delivery apps). Switching on Uber Eats, DoorDash or SkipTheDishes
creates an order address, `POST /api/hooks/<ubereats|doordash|skip>/<key>`. The key in the
address identifies the restaurant; an optional signing secret also requires
`X-Signature: sha256=<HMAC-SHA256 of the raw body>`. An order is sent as:

```json
{"id": "their-order-id", "displayId": "A1B2", "type": "delivery", "customer": {"name": "Dana"},
 "note": "No cutlery", "pickupAt": 1797503400000,
 "items": [{"name": "Classic Poutine", "quantity": 2, "price": 15.0, "note": "",
            "modifiers": [{"name": "Extra gravy", "price": 1.5}]}]}
```

`type` is `delivery` or `pickup`; prices are dollars per unit and are the app's own. The reply
gives `orderNumber`, `status` and `prepMinutes`. `GET …/<key>/orders/<id>` returns the status
(pending, accepted, preparing, ready, completed, rejected, cancelled) and
`POST …/<key>/orders/<id>/cancel` cancels an order that is still open. Sending the same `id`
twice returns the first cheque. This is the receiving side only: each app sends orders only to
systems it has approved, so going live needs their POS-integration approval or an order-relay
service that already has it.

**Online booking** (Reservations → Online booking). The public page is `/book/<code>`;
`GET /api/public/booking/<code>?date=&party=` lists the day's times and
`POST /api/public/booking/<code>` books one. Free times come from the opening hours, the sitting
length, the tables on the floor plan and the bookings already made.

**Card terminal** (Settings → Card terminal). Five ways, chosen per restaurant:

- `standalone` — any machine; the cashier keys the amount and confirms on the till.
- `stripe`, `square` — drivers in `core/cardterm.py` (`DRIVERS`). The server talks to the
  processor with the restaurant's own key (kept in `Restaurant.secrets`, never sent to a device)
  and refunds go back to the card. A new processor is one more entry with the same five
  functions: `readers`, `start`, `check`, `cancel`, `refund`.
- `bridge` — any other machine. `tools/terminal_bridge.py` runs on a computer in the restaurant,
  asks `GET /api/terminal-bridge/<key>/next` for payments to take, drives the machine and answers
  `POST /api/terminal-bridge/<key>/charges/<id>` with
  `{"status": "approved" | "declined" | "cancelled", "brand": "visa", "reference": "…"}`.
  The machine's own commands go in the script's `Machine` class; as delivered it asks the person
  at the keyboard.
- `simulated` — approves after three seconds, for demos.

In every connected mode a payment is added to the cheque only when it is reported approved.
The Stripe and Square drivers have not been run against a real account or reader — try each
with a test key first.

**Cash drawer** (Settings → Cash drawer on this device). The till sends the ESC/POS drawer-kick
to the receipt printer from the browser (Web Serial, WebUSB or Epson ePOS-Print); the server only
records a drawer opened without a sale (`POST /api/drawer/open`, permission `openDrawer`).

## Configuration

Copy `.env.example` to `.env`. SQLite (WAL mode) is the default; set `DATABASE_URL` to a
PostgreSQL address for production and `pip install "psycopg[binary]"`. With `DEBUG=0`,
`SECRET_KEY` and `ALLOWED_HOSTS` are required.

## Not included yet

- Direct, approved connections to Uber Eats, DoorDash and SkipTheDishes (see above).
- Ready-made bridge adapters for specific machines (Moneris, Global Payments, Clover, PAX…):
  the bridge is there, each machine's commands still have to be written into it.
- Receipt printing straight to the printer (receipts use the browser print dialog).
- Password reset by email, and any other outgoing email or text messages.
- Payroll figures are calculated by the front end (`src/lib/payroll.ts`) and stored on approval;
  the deduction estimates there are not CRA tables.
- PostgreSQL has not been run on this machine — the tests ran on SQLite only.

## QR codes on the tables, and the menu link

Guests order on their own phones (`core/guest.py`, set up under Settings).

- **Table QR code** — each table has a permanent key; its code opens `/t/<key>`. The print never changes. What stops a photo of it being used elsewhere or later:
  - *today's code*: four digits derived from a private key and the date, so it changes by itself at midnight (restaurant time); staff see it in the top bar
  - *location* (optional): the phone must be within a set distance of the restaurant
  - *a pass*: what the phone holds after passing the checks; it runs out after a few hours and stops working the moment the table is paid or cleared
  - *acceptance*: unless switched off, each order waits on the Orders screen until someone accepts it
- **Menu link** — `/m/<code>` shows the menu to anyone and takes takeout orders only (paid at pickup). It cannot send an order to a table.
- Prices always come from the menu on the server, never from the phone.

### Takeout opening hours

Settings → "Menu link & takeout orders" → "Takeout opening hours". Off, the link takes orders whenever
takeout is switched on. On, each weekday has a first-order and last-order time (or is closed); a last-order
time at or before the first one runs past midnight. Outside the hours the menu stays visible, the page says
when ordering opens, and the server refuses an order whatever the phone sends. Times are in the restaurant's
time zone.

"Holidays and closed days" in the same place lists dates with no takeout orders at all. They apply with or
without set hours; the night before still runs to its own closing time.

## Menu set-up, purchase orders, email and payroll deductions

**Menu.** Categories and option groups (sizes, sides, add-ons) belong to each restaurant. Menu → "Categories"
adds, renames, reorders and removes categories; Menu → "Options" edits option groups and the price each
choice adds. An item is given its option groups in its own form, and can be deleted there.

**Purchase orders.** Inventory → "Purchase order" builds one order per supplier from everything under par.
Orders are recorded, can be printed (or saved as a PDF), and add to stock when marked received. An order
with a supplier email address is emailed when email is set up.

**Email.** Set these in `.env` to send real email (password-reset links and purchase orders):

    EMAIL_HOST=smtp.example.com
    EMAIL_PORT=587
    EMAIL_HOST_USER=...
    EMAIL_HOST_PASSWORD=...
    EMAIL_FROM=pos@yourdomain.com
    PUBLIC_URL=https://pos.yourdomain.com     # links in emails point here

With no `EMAIL_HOST` and `DEBUG=1`, every message is written to the `sent_emails` folder instead of being
sent. With no `EMAIL_HOST` and `DEBUG=0`, "Forgot your password?" tells the person to ask their manager.

**Payroll deductions.** CPP, CPP2, EI and income tax follow CRA guide T4127 (option 1). The figures are in
`pos/src/data/payrollTax.ts` (2026, 123rd edition, all provinces and territories except Quebec) and must be
replaced each January. A restaurant can change the headline figures in Settings → "Payroll deductions";
each person's TD1 claim amounts are on the Staff page.
Each of CPP, EI and income tax can be switched off there too (`settings.payrollOn`); a switched-off
deduction is simply not taken.

**Sales tax.** The owner chooses it in Settings → "Sales tax" (`settings.salesTax`): the province's taxes
(default), up to five taxes of their own (name, rate, applies to everything / food / alcohol), or none.
The choice travels as one short code (`ON`, `NONE`, or `C:Name|rate|appliesTo;...`, see `tax_code` in
`core/tax.py` and `taxCode` in `pos/src/lib/tax.ts`) and is stored on a cheque at its first payment, so a
later change never alters an old receipt.

## Testing

| What | Command | Covers |
|---|---|---|
| Backend unit tests | `python manage.py test core` | every endpoint and rule, on a throw-away database |
| Front-end unit tests | `npm run check` in `pos` | lint, types, calculations (tax, payroll), store, build |
| Integration test | `python tools/integration_test.py` | the running system over HTTP through the front end's address: a full working day on a new restaurant |
| Browser test | `npm run e2e` in `pos` | a real browser (installed Edge or Chrome) signs up, opens every screen, rings an order, and plays a guest ordering by QR code and menu link |

The last two need both servers running. They create restaurants named `IT …` and `E2E …`; remove them afterwards with
`python manage.py shell -c "from core.models import Restaurant; Restaurant.objects.filter(name__regex='^(IT|E2E) ').delete()"`.

## Clover card machines (no cable)

Clover Flex, Mini and Compact are driven through Clover's own "REST Pay Display" cloud service: this
server asks Clover, Clover passes the payment to the machine over the internet.

One Clover developer app serves every restaurant on the system. Set on the server:

| Variable | Value |
|---|---|
| `CLOVER_APP_ID` | the app's App ID (Clover developer dashboard → your app → App Settings) |
| `CLOVER_APP_SECRET` | the app's App Secret |
| `CLOVER_RAID` | the app's Remote App ID (13 characters) |
| `CLOVER_SANDBOX` | `1` while using Clover's test system, otherwise leave out |

In the Clover app's settings: App Type **Web**, permission **Merchant Read**, Default OAuth Response
**Code**, and Site URL `https://<your front end>/settings` (the owner is sent back there after signing
in). Each restaurant then connects in Settings → Card terminal → Clover → Connect Clover, opens the
**Cloud Pay Display** app on the machine, and picks the machine with "Find machines".

Clover answers a payment only when the guest has finished at the machine, so that one request can
last up to about two minutes; the host must allow requests that long (on Vercel, Fluid compute).
If the answer is lost, the payment is looked up at Clover rather than guessed at.

Tested here only against imitated Clover answers (`CloverTerminal` in `core/tests.py`), written from
Clover's documentation. It has not been run against a real Clover machine.

## Dish photos

A photo added in the menu editor is shrunk in the browser (about 900 px, under 350 KB) and kept in
the database (`MenuPhoto`), so it works on hosts with no disk. It is served at
`/api/public/photo/<key>` and cached for good; a new upload gets a new key.

## Public website and contact form

- The front end now serves a public website to visitors: `/` (home), `/about` and `/contact`.
  The sign-in and sign-up page moved to `/auth` (`/auth?mode=restaurant` and `/auth?mode=staff`
  open on that tab). A signed-in user still gets the app at `/`; a signed-out visitor who opens
  an app address is sent to `/auth`.
- The website's code is in `pos/src/site/` and its pictures in `pos/public/site/`. It is loaded
  only for visitors, so the app itself is no heavier.
- `POST /api/public/contact` takes the contact form (name, email, message, plus optional
  business, phone, locations and topic). It is limited to 5 messages an hour per address, and a
  hidden field that only scripts fill in drops the message without saving it.
- Messages appear in the platform owner's console under **Messages**, with an unread count
  (`GET /api/platform/messages`, `PATCH` / `DELETE /api/platform/messages/<id>`).
- This needs migration `0016_contact_messages`. On the live database run `manage.py migrate`
  after deploying, as for any other migration.
- `node e2e/site_shots.mjs <folder>` (in `pos`) takes full-page pictures of every website page
  on a desktop and a phone screen and reports anything wider than the screen or not loaded.
