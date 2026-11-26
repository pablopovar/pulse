# Pulse authentication and report access

## Administrator accounts

Pulse uses named administrator accounts stored in its research database. Every administrator has the same permissions. Sign-in is required for all administration pages regardless of whether the request comes from localhost, a LAN address, or a reverse proxy.

The **Users** page lets administrators add, edit, and remove other administrators. Usernames are email addresses. Newly set passwords must contain at least 12 characters. The last administrator account cannot be removed, and an administrator cannot remove their own account while signed in.

On the first startup after migration `0020_admin_users.sql`, Pulse creates an initial administrator only if the users table is empty and the legacy environment values are present:

```env
PULSE_ADMIN_NAME=Administrator name
PULSE_ADMIN_EMAIL=admin@example.com
PULSE_ADMIN_PASSWORD=<long-unique-password>
PULSE_SECRET_KEY=<long-random-secret>
PULSE_SECURE_COOKIES=1
```

For existing installations, `PULSE_ADMIN_USERNAME` is accepted as the initial email/login value when `PULSE_ADMIN_EMAIL` is not set. If it contains a legacy non-email username, sign in with that value once, then edit the account on **Users** to use its email address. Bootstrap environment credentials are ignored after an administrator record exists; changes to users are made in Pulse.

The session cookie is HttpOnly and SameSite=Strict. Set `PULSE_SECURE_COOKIES=1` when Pulse is accessed over HTTPS. Keep `PULSE_SECRET_KEY` private and stable across restarts; rotating it signs out all sessions.

## Public client reports

Administrator sign-in does not change client report access. Published reports retain their existing public report-link behavior and optional per-domain password policy. The public report routes remain separate from administrator sessions. Public report availability can be disabled with:

```env
PULSE_PUBLIC_REPORTS_ENABLED=0
```

Individual report links can be revoked with:

```env
PULSE_REVOKED_REPORT_IDS=id1,id2,id3
```

Disabled or revoked report IDs return HTTP 404. If a domain has report password protection enabled, the report, PDF, exports, and report discussion use the existing password policy.

## CSRF protection

All state-changing browser requests using `POST`, `PUT`, `PATCH`, or `DELETE` require a per-session CSRF token. Pulse supplies it to forms as `_csrf_token` and to same-origin `fetch()` mutations as `X-CSRF-Token`.

## Deployment

Use HTTPS for remote administrator access. A reverse proxy may terminate TLS and forward requests, but it does not replace Pulse administrator sign-in. Keep the application port private to the trusted deployment network where practical. CIDR values do not grant administrator access.
