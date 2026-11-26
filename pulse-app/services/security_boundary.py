from __future__ import annotations

import hmac
import os
import secrets
from datetime import timedelta

from flask import abort, current_app, g, redirect, request, session, url_for
from services.admin_users import get_admin_user
from services.public_report_access import access_state_for_report


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
PUBLIC_ENDPOINTS = frozenset(
    {
        "public_report",
        "public_report_access",
        "public_report_export",
        "public_report_pdf",
        "public_report_static",
        "public_report_note_reply",
        "domain_skin",
    }
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _constant_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(
        left.encode("utf-8", errors="surrogatepass"),
        right.encode("utf-8", errors="surrogatepass"),
    )


def _csrf_token() -> str:
    token = session.get("_pulse_csrf_token")
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
        session["_pulse_csrf_token"] = token
    return token


def _validate_csrf():
    expected = session.get("_pulse_csrf_token")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("_csrf_token") or ""
    if (
        not isinstance(expected, str)
        or not supplied
        or not hmac.compare_digest(expected, supplied)
    ):
        abort(403, description="CSRF validation failed.")


def _public_report_id() -> str | None:
    if request.endpoint not in {
        "public_report",
        "public_report_access",
        "public_report_export",
        "public_report_pdf",
        "public_report_note_reply",
    }:
        return None
    value = request.view_args.get("report_id") if request.view_args else None
    return str(value) if value else None


def _enforce_public_report_capability(config: dict[str, object]):
    report_id = _public_report_id()
    if report_id is None:
        return
    if (
        not config["public_reports_enabled"]
        or report_id in config["revoked_report_ids"]
    ):
        abort(404)


def _require_public_report_password(report_id: str):
    try:
        state = access_state_for_report(
            current_app.config.get(
                "RESEARCH_DB", os.environ.get("RESEARCH_DB", "/data/audit/research.db")
            ),
            report_id,
        )
    except Exception:
        current_app.logger.exception("Public report password policy lookup failed")
        return ("Client report temporarily unavailable.", 503)
    if state is None or not state["enabled"]:
        return None
    authorised = session.get("_pulse_client_report_ids") or {}
    if isinstance(authorised, dict) and authorised.get(report_id) == state["policy_version"]:
        return None
    if request.endpoint == "public_report_access":
        return None
    if request.method in SAFE_METHODS:
        return redirect(url_for("public_report_access", report_id=report_id))
    return ("Password required for this client report.", 401)


def configure_security(app):
    config = {
        "public_reports_enabled": _env_bool("PULSE_PUBLIC_REPORTS_ENABLED", True),
        "revoked_report_ids": frozenset(
            item.strip()
            for item in os.environ.get("PULSE_REVOKED_REPORT_IDS", "").split(",")
            if item.strip()
        ),
    }
    app.config["PULSE_SECURITY"] = config
    app.secret_key = os.environ.get("PULSE_SECRET_KEY") or secrets.token_hex(32)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=_env_bool("PULSE_SECURE_COOKIES", False),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        SESSION_REFRESH_EACH_REQUEST=False,
    )

    @app.context_processor
    def pulse_security_context():
        return {
            "csrf_token": _csrf_token,
            "current_admin_user": getattr(g, "current_admin_user", None),
        }

    @app.before_request
    def pulse_security_boundary():
        _csrf_token()
        endpoint = request.endpoint or ""

        if endpoint in PUBLIC_ENDPOINTS:
            _enforce_public_report_capability(config)
            report_id = _public_report_id()
            if report_id:
                password_response = _require_public_report_password(report_id)
                if password_response is not None:
                    return password_response
            if request.method not in SAFE_METHODS:
                _validate_csrf()
            return None

        if endpoint in {"static", "admin_login"}:
            if request.method not in SAFE_METHODS:
                _validate_csrf()
            return None

        user_id = session.get("_pulse_admin_user_id")
        auth_version = session.get("_pulse_admin_auth_version")
        user = None
        try:
            if user_id is not None:
                user = get_admin_user(
                    current_app.config.get(
                        "RESEARCH_DB", os.environ.get("RESEARCH_DB", "/data/audit/research.db")
                    ),
                    int(user_id),
                )
        except Exception:
            current_app.logger.exception("Administrator session lookup failed")
            return ("Pulse sign-in is temporarily unavailable.", 503)

        if (
            not user
            or int(user["auth_version"]) != auth_version
        ):
            session.pop("_pulse_admin_user_id", None)
            session.pop("_pulse_admin_auth_version", None)
            return redirect(url_for("admin_login", next=request.path))

        g.current_admin_user = user
        if request.method not in SAFE_METHODS:
            _validate_csrf()
        return None

    return config
