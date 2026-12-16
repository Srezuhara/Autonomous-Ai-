# Sending email

Written for whoever deploys this. It covers the three ways the platform can
send its four messages, and the one-time Google setup the free option needs.

The platform sends exactly four kinds of email, all of them to an address
someone typed into a form:

| When | What |
|---|---|
| Registering | a 6-digit verification code |
| "Resend code" | the same, again |
| Forgot password | a 6-digit reset code |
| Registering an address that already has an account | a notice that no new account was created |

There is no marketing mail, no digest and no notification stream. The volume is
one message per sign-up attempt, which is what makes a Gmail account a workable
sender.

## Choosing a backend

`EMAIL_BACKEND` picks one:

| Value | Use it for |
|---|---|
| `console` (default) | development. The message, **including the code**, goes to the server log. Never production. |
| `memory` | the test suites. Appends to `mailer.outbox`. |
| `smtp` | a transactional provider — Brevo, Resend, SES, Postmark. Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM`. |
| `gmail_oauth` | a plain Gmail or Google Workspace account, over SMTP with OAuth2. Free, and the rest of this document. |

### Which to pick

A transactional provider is the better answer if you have one: better
deliverability, real bounce handling, and no seven-day expiry to think about.
`gmail_oauth` exists because this product is meant to cost nothing to run, and
Gmail's free tier sends about **500 recipients a day** — far more than the
limits in `api_platform/ratelimit.py` allow anyone to trigger.

## Landing in the inbox, not spam

Gmail-sent codes pass every authentication check (SPF, DKIM and DMARC, all
as `gmail.com`) and can still land in spam. A brand name ("Srezix") on a free
`@gmail.com` address, sending verification codes to people who have never
written to it, is the pattern phishing uses, and filters treat it that way.

What the code already does (`api_platform/mailer.build_message`): every
message is text + HTML saying the same thing, with a `Date`, a `Message-ID`, an
`Auto-Submitted: auto-generated` header, a line saying who sent it and why,
"never share this code", and a link to the site when `APP_URL` is set. That
helps, but only a sending domain of your own fixes the cause:

1. **Own a domain** (any registrar). Send from a subdomain, e.g.
   `mail.example.com`, so the main domain's reputation is kept apart.
2. **Use a transactional provider** with a free tier (Resend, Brevo, Postmark,
   Amazon SES). Add the domain there; it gives you DNS records to create:
   * **SPF**: a TXT record allowing the provider to send for the subdomain.
   * **DKIM**: one or more CNAME/TXT records; the provider signs every message.
   * **DMARC**: a TXT record at `_dmarc.<domain>`; start with
     `v=DMARC1; p=none; rua=mailto:<an address you read>`, move to
     `p=quarantine` once reports show only your provider sending.
3. **Point the platform at it:** `EMAIL_BACKEND=smtp`, the provider's
   `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD`, and
   `EMAIL_FROM="Srezix <no-reply@mail.example.com>"`. Set `APP_URL` to the
   site's https address. Recreate the API (`docker compose up -d api`).
4. **Check one message** in Gmail with *Show original*: SPF, DKIM and DMARC
   must all say `PASS` for your domain, not the provider's.

Until then, a recipient who marks one code as "Not spam" teaches their own
Gmail to trust the sender.

## Why OAuth2 and not an app password

Gmail dropped plain-password SMTP for anything but an "app password", and an
app password is still a password: a long-lived secret with **full mailbox
access**, sitting in the server's environment, usable by anyone who reads it,
and invisible in the account's security page once created.

OAuth2 puts a short-lived access token on the wire instead. The server holds a
refresh token, exchanges it for an access token that expires in about an hour,
and that token is what SMTP sees. Revoking the app's access in the Google
account page kills it immediately, without changing any configuration here.

## One-time Google setup

1. **Create a project** at <https://console.cloud.google.com/>.
2. **Enable the Gmail API** for it (APIs & Services → Library → Gmail API).
3. **Configure the OAuth consent screen**:
   - User type *External* is fine for a personal Gmail account.
   - Add the scope `https://mail.google.com/`. The narrower `gmail.send` scope
     covers only the REST API, **not** SMTP, and login will fail with a bare
     `535` if you pick it.
   - Add your own address as a test user.
   - **Publish the app** (Publishing status → *In production*). This is the
     step people skip: while the consent screen is in *Testing*, Google expires
     refresh tokens after **seven days**, and email quietly stops working a
     week after launch. Publishing an app that requests `mail.google.com` for
     its own account does not require Google's verification review as long as
     you are the only user, but read the warning it shows you.
4. **Create credentials** → OAuth client ID → *Desktop app*. Note the client id
   and client secret.
5. **Get the refresh token**:

   ```
   venv/Scripts/python.exe tools/gmail_refresh_token.py
   ```

   It opens the consent screen, catches the redirect on a loopback port, and
   prints the refresh token. Nothing is written to disk.

6. **Set the environment**:

   ```
   EMAIL_BACKEND=gmail_oauth
   GMAIL_USER=you@gmail.com
   GMAIL_CLIENT_ID=...
   GMAIL_CLIENT_SECRET=...
   GMAIL_REFRESH_TOKEN=...
   EMAIL_FROM=AI App Builder <you@gmail.com>
   ```

   `EMAIL_FROM` falls back to `GMAIL_USER` when unset. Gmail rewrites the
   `From` address to the authenticated account anyway unless you have set up a
   verified alias, so a display name is the only part of it you really control.

## How it behaves

- The access token is **cached until two minutes before it expires**, so a
  burst of sign-ups costs one token request, not one per message.
- A failure to get a token raises with the missing setting named, and **never
  logs the secret or the response body**.
- `api_platform/routes/auth.py` sends in a background task and logs failures
  rather than failing the request: a registration is not lost because Gmail was
  briefly unavailable, and the user can ask for the code again.

## When it stops working

| Symptom | Cause |
|---|---|
| `Google did not return an access token (invalid_grant)` | The refresh token expired or was revoked. The usual reason is a consent screen still in *Testing* — publish it, then re-run the script. |
| SMTP `535` with a token that was just issued | The wrong scope. It must be `https://mail.google.com/`. |
| `needs GMAIL_CLIENT_ID, ...` | Exactly what it says; the backend is selected but not configured. |
| Mail sends, arrives in spam | Expected for a new sender on a free tier. A transactional provider with a verified domain is the fix, not a setting here. |

## Rotating the secret

Revoke the app in the Google account's *Third-party access* page, run
`tools/gmail_refresh_token.py` again, replace `GMAIL_REFRESH_TOKEN` and
restart. The cached access token does not survive a restart, so nothing else is
needed.
