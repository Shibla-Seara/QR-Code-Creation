# Seara Digital Business Cards (QR)

An in-house platform for employee digital business cards. HR invites an employee, the employee fills in a secure form, and HR approves or rejects it. Approved employees get their QR code by email. Anyone who scans the code opens a branded card and can save the contact to their phone in one tap.

## Features

| Area | What it does |
|---|---|
| **HR panel** (`/hr`) | Dashboard with status counts and search. Invite one employee or upload a CSV. Review a phone-style preview, then approve, or reject with reasons and a comment. Edit, revoke or reactivate cards, view the audit log, export CSV |
| **Employee form** (`/f/<token>`) | Single-use link that expires after 72 h. Name, email and department come from HR and can't be changed. Photo upload is validated, cropped and stripped of metadata. Optional Arabic name and title. Consent checkbox |
| **Rejection loop** | HR picks reason codes and adds a comment. The employee gets an email and a new link with their previous answers filled in and the fields to fix highlighted. After 3 rejections the case escalates to HR, and an admin can grant one more attempt |
| **Approval** | The email includes the QR code (inline image and PNG attachment) plus a `.vcf` contact file |
| **Public card** (`/c/<id>`) | Branded page that works on phones, with Call, Email, WhatsApp, website, LinkedIn and an address map link. **Save contact** downloads a vCard 3.0 with the photo included |
| **Dynamic QR** | The QR holds only the card URL. When HR edits details, the same printed QR shows the new data. A revoked card shows a "no longer active" page |
| **Security** | Microsoft Entra ID SSO with Admin and Approver roles, CSRF protection, rate limiting, security headers, an audit trail for every action, and photos re-encoded on upload |
| **Analytics** | Card views and contact saves per employee |
| **Leaver auto-revoke** | Regularly checks every active card against Microsoft 365. If the account is disabled or deleted, it revokes the card or reports it to HR. Includes a safety brake and a manual "Check now" button on the Audit page |
| **Wallet passes** | "Add to Apple Wallet" / "Add to Google Wallet" in the approval email, and the `.pkpass` file is attached. The pass shows the QR code, so the employee can open it at meetings. Google passes are marked expired when a card is revoked |

### Roles
- **Admin** (`HR_ADMIN_EMAILS`): everything, including edit, revoke, reactivate, grant another attempt, audit log and export.
- **Approver** (`HR_APPROVER_EMAILS`): invite, review, approve or reject, resend links and QR emails.

## Sign-in

| Who | How |
|---|---|
| **HR team** (`/hr/login`) | One shared email and password for the whole HR team, set with `HR_EMAIL` and `HR_PASSWORD` (the older `LOCAL_ADMIN_EMAIL` / `LOCAL_ADMIN_PASSWORD` names still work). Microsoft sign-in is offered too when it's configured |
| **Employees** (`/me/login`) | **Email and password**: employees create an account on `/me/signup` with their organization email (`EMPLOYEE_EMAIL_DOMAINS`) and confirm it with a 6-digit email code. **Forgot password** (`/me/forgot`) resets it with an email code. The passwordless **email code** sign-in and Microsoft sign-in still work |

Passwords are stored as salted scrypt hashes. Five wrong passwords lock the account for 15 minutes, and sign-in attempts are rate limited per IP and per email.

## QR code library

`/hr/qr` (Active) and `/hr/qr/archived` (Archived) list every card as a tile: the framed QR code, scan count, Download (PNG, or SVG for print from the ⋮ menu), the card link, **Edit content** (card details) and **Edit design** (code and frame colours; the QR link never changes, so printed codes keep working). Search by name, email, department or title and sort by created, updated, name or scans. **Archive** deactivates the card (scanning shows a "no longer active" page) and moves it to Archived, where **Restore** brings it back.

## Brands (Seara, Friboi, JBS)

Each card belongs to a brand, which sets its logo (on the card and in the QR centre), colour (card background, QR frame, wallet pass), company name and default website. HR picks the brand on **Invite** (or a `brand` column in the bulk CSV: `seara`, `friboi`, `jbs`) and can change it on **Edit card**. Employees can pick it when they request a card. The QR pages can be filtered by brand.

Logos live in `app/static/brand/` as `seara-logo.png`, `friboi-logo.png` and `jbs-logo.png` (the Friboi and JBS files shipped are placeholders: replace them with the real logos, transparent PNG about 600 px wide). Colours, names, websites and logo paths are in `app/brands.py` and can be overridden with environment variables such as `BRAND_FRIBOI_COLOR` or `BRAND_JBS_WEBSITE`.

## Stats

`/hr/stats` shows active QR codes, total and unique scans for the last 7, 30 or 90 days or all time, a daily bar chart (total vs unique), and tables for operating systems, countries (with flags), cities and scans per QR code, each with Export as CSV. Every card view records the device OS (from the browser), a hashed visitor id for unique counts (the IP is never stored) and the country and city. Location comes from a Cloudflare `CF-IPCountry` header if present, otherwise from a free IP lookup after the page is sent (`GEOIP_LOOKUP`, default `https://ipwho.is/{ip}`; set `off` to disable). Link-preview bots (WhatsApp, Slack and so on) aren't counted. Scans from before this feature have only a per-card total, with no date, device or location.

## Branding

Generated business cards use Seara orange `#FF5300` (Pantone 021 C): the card page background, icons and the frame around downloaded QR codes and wallet passes. The Seara logo sits just above the profile photo. Change it with `CARD_COLOR` (the old `PAGE_COLOR` variable is ignored, so delete it from Railway).

## Tech stack
Python 3.12 · FastAPI · SQLAlchemy · PostgreSQL · Jinja2 · segno (QR codes) · Pillow · MSAL and Microsoft Graph

Photos and QR codes are stored in or generated from PostgreSQL, so no file storage volume is needed.

---

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
export HR_EMAIL=hr@example.com HR_PASSWORD=choose-a-password   # Windows: set ...
uvicorn app.main:app --reload
```
Open http://localhost:8000/hr. With `MAIL_BACKEND=console`, emails are logged to the terminal instead of sent. Copy the form link from the employee page in the HR panel.

Run the tests with `pytest -q`.

---

## Deploy on Railway

1. **Push this folder to a private GitHub repo.**
2. In Railway, click **New Project → Deploy from GitHub repo** and pick the repo. Railway detects Python and uses `railway.json`.
3. **Add a database:** click **+ New → Database → PostgreSQL**.
4. In the web service, open **Variables** and add everything from `.env.example`:
   - `DATABASE_URL` = `${{Postgres.DATABASE_URL}}` (a reference variable)
   - `ENVIRONMENT` = `production`
   - `SECRET_KEY` = a long random string (`python -c "import secrets; print(secrets.token_urlsafe(48))"`)
   - `BASE_URL` = the final public URL, e.g. `https://cards.searafoodsme.com`
   - `HR_ADMIN_EMAILS`, `HR_APPROVER_EMAILS`, `HR_NOTIFY_EMAIL`
   - Set `HR_EMAIL` and `HR_PASSWORD` (the HR team's shared login) and `EMPLOYEE_EMAIL_DOMAINS` (e.g. `searafoodsme.com`)
5. **Domain:** go to **Settings → Networking → Custom Domain**, add `cards.searafoodsme.com`, then create the CNAME record Railway shows at your DNS provider. Railway issues the SSL certificate automatically.
   - **Choose the final domain before printing any QR codes.** The QR contains `BASE_URL`, so changing it later breaks codes that are already printed.
6. Deploy. Check `https://cards.searafoodsme.com/health`, which should return `{"status":"ok"}`.

## Microsoft 365 setup (IT, about 20 minutes)

**1. App registration:** in Entra ID, go to **App registrations → New registration**.
- Name: `Seara Digital Cards`. Supported accounts: *this organisation only*.
- Redirect URI: platform **Web**, `https://cards.searafoodsme.com/auth/callback`
- **Certificates & secrets → New client secret.** Copy the value into `AZURE_CLIENT_SECRET`.
- Copy the **Directory (tenant) ID** into `AZURE_TENANT_ID` and the **Application (client) ID** into `AZURE_CLIENT_ID`.

**2. API permissions → Microsoft Graph**
- Delegated: `User.Read` (HR sign-in; usually already there).
- **Do not add the `Mail.Send` application permission here.** It would let the app send as *any* mailbox. Sending is granted in step 4, limited to one mailbox.
- Optional, for leaver detection only: Application `User.Read.All`. Then click **Grant admin consent**.

**3. Shared sender mailbox:** in the Exchange admin center, create a shared mailbox, e.g. `hr-cards@yourdomain.com`. Shared mailboxes need no licence. It must be in the **same Microsoft 365 tenant** as the app registration. Set `MAIL_SENDER` to it and `MAIL_BACKEND=graph`.

**4. Allow the app to send only from that mailbox (Exchange RBAC for Applications).** Run this in PowerShell as an Exchange administrator:
```powershell
Install-Module ExchangeOnlineManagement -Scope CurrentUser   # first time only
Connect-ExchangeOnline

# AppId = Application (client) ID. ObjectId = Object ID from *Enterprise applications* (NOT App registrations)
New-ServicePrincipal -AppId <APP_ID> -ObjectId <ENTERPRISE_APP_OBJECT_ID> -DisplayName "Seara Digital Cards"
New-ManagementScope -Name "Seara Cards Sender" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'hr-cards@yourdomain.com'"
New-ManagementRoleAssignment -App <APP_ID> -Role "Application Mail.Send" -CustomResourceScope "Seara Cards Sender"

# Check: should say InScope = True for the sender mailbox, and False for any other mailbox
Test-ServicePrincipalAuthorization -Identity <APP_ID> -Resource hr-cards@yourdomain.com
```
The permission can take 30 minutes to 2 hours to take effect.

**5. Finish up:** once Microsoft sign-in works, remove `LOCAL_ADMIN_PASSWORD`, or keep it as a strong break-glass password stored in your password vault.

Never commit `.env` or secrets to Git. Store them only in Railway Variables. If a secret is ever exposed, rotate it in Entra ID.

## Email option without IT app permissions: "Connect mailbox"

Use this when IT gave you access to a shared mailbox (e.g. `Ecard@searafoodsme.com`) but can't set up the app-only permission above.

1. **Entra ID → App registrations → New registration** (if your organisation lets staff register apps):
   - Name: `Seara Digital Cards`, this organisation only
   - Redirect URIs (Web): `https://<your-domain>/auth/mailbox-callback` and `https://<your-domain>/auth/callback`
   - **Certificates & secrets**: create a client secret
   - **API permissions → Microsoft Graph → Delegated**: `Mail.Send`, `Mail.Send.Shared`, `User.Read`
2. Set these Railway variables: `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `MAIL_BACKEND=mailbox`, `MAIL_SENDER=Ecard@searafoodsme.com`, `MAIL_SENDER_NAME=Seara E-Cards`.
3. In the HR panel, open **Email → Connect mailbox** and sign in. You can sign in as the shared mailbox itself, or as yourself if you have **Send as** permission on it. Then accept the prompt.
4. Click **Send test**.

How it works:
- Only an encrypted sign-in token is stored, never a password.
- If the connection expires or is revoked, HR gets a notification and the Email page shows **Needs attention**. Click **Reconnect mailbox** to fix it.
- If you sign in as a person and that person leaves or loses access, someone else must reconnect.
- If Microsoft shows **"Need admin approval"**, IT must grant consent to the app.

## Leaver auto-revocation

1. In the same Entra ID app registration, go to **API permissions** and add the Microsoft Graph **Application** permission `User.Read.All`, then click **Grant admin consent**.
2. Set `DIRECTORY_SYNC_MODE=report` first. Once a day, HR gets an email listing active cards whose Microsoft 365 account is **disabled** or **not found**. Nothing is revoked yet.
3. Once the reports look right, change it to `DIRECTORY_SYNC_MODE=revoke`. Cards are then revoked automatically and HR gets a summary.
4. Safety rules:
   - A lookup error never revokes a card.
   - If one run would revoke more than 20% of active cards (and more than 5), nothing is revoked and HR gets a report instead.
   - Every run is logged in the Audit log.
5. Admins can also run it by hand from **Audit log → Leaver check**.

> The check matches each card's email against the Microsoft 365 `mail` or `userPrincipalName`. Invite employees with their real work email.

## Apple Wallet

Requires an **Apple Developer Program** membership (annual fee, paid to Apple).
1. In developer.apple.com, go to **Certificates, IDs & Profiles → Identifiers → +**, choose **Pass Type IDs**, and create e.g. `pass.com.seara.businesscard`. Set `APPLE_PASS_TYPE_ID` to it.
2. Create a **Pass Type ID Certificate** for it. Install it on a Mac, then export it from Keychain as a `.p12` that includes the private key, with a password.
3. Download Apple's **WWDR intermediate certificate (G4)** from the Apple PKI page.
4. Set these variables:
   - `APPLE_TEAM_ID` = your 10-character team ID
   - `APPLE_PASS_CERT_P12_BASE64` = output of `base64 -w0 pass.p12` (on macOS: `base64 -i pass.p12`)
   - `APPLE_PASS_CERT_PASSWORD`
   - `APPLE_WWDR_CERT_BASE64`
5. The Pass Type ID certificate expires every year. Renew it in time, or new passes will stop working.

## Google Wallet

1. In **pay.google.com/business/console**, set up a Google Wallet issuer account. Your **Issuer ID** goes in `GOOGLE_WALLET_ISSUER_ID`.
2. In Google Cloud, enable the **Google Wallet API**, create a **service account**, and download a JSON key.
3. In the Wallet console, go to **Users** and add the service account email as a **Developer**.
4. Set `GOOGLE_WALLET_SERVICE_ACCOUNT_JSON_BASE64` = output of `base64 -w0 key.json`.
5. Test with your own account first. Google needs to approve the issuer for publishing before other employees can save passes.

How it works:
- The passes use the generic pass type. The employee photo comes from the public card URL, so `BASE_URL` must be public over HTTPS.
- Every pass's QR points to the live card. A revoked employee's pass leads to the "no longer active" page.
- Google passes are also marked expired through the Google Wallet API.

---

## Card status lifecycle

```
invited ──► submitted ──► approved ──► revoked ──► (reactivate) approved
               ▲   │
               │   ▼
           rejected (new link, max 3) ──► escalated ──► (admin: one more attempt) rejected
```

## Project layout
```
app/
  main.py            app, middleware, error pages
  config.py          environment settings
  models.py          Employee, Invite, AuditLog, rejection reasons
  security.py        roles, CSRF, rate limiting
  routes/            auth.py (SSO/login), hr.py (HR panel), public.py (form + card)
  services/          workflow.py (state machine + emails), cards.py (photo/QR/vCard), mailer.py (Graph),
                     wallet.py (Apple/Google passes), directory_sync.py (leaver detection)
  templates/         hr/, public/, emails/
  static/style.css
tests/              end-to-end lifecycle, wallet and leaver-detection tests
```

## Roadmap ideas
- Apple pass updates/voiding via the PassKit web service (push updates)
- Sync job title / department from Entra ID automatically
- Print-ready PDF business card generator
- Reminder emails for invites nobody has opened (24 h / 48 h)
- Database migrations with Alembic once the schema starts changing
