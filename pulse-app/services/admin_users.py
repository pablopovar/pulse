from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

from db.sqlite import connect_sqlite


class AdminUserError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _public_user(row) -> dict[str, object]:
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "email": str(row["email"]),
        "auth_version": int(row["auth_version"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _validate(name: str, email: str, password: str | None = None) -> tuple[str, str]:
    clean_name = (name or "").strip()
    clean_email = (email or "").strip().lower()
    if not clean_name or len(clean_name) > 120:
        raise AdminUserError("Enter a name of up to 120 characters.")
    if len(clean_email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", clean_email):
        raise AdminUserError("Enter a valid email address for the username.")
    if password is not None and len(password) < 12:
        raise AdminUserError("Use a password with at least 12 characters.")
    return clean_name, clean_email


def bootstrap_admin_user(db_path: Path, *, name: str, email: str, password: str) -> bool:
    """Create the initial admin from the legacy environment credentials once."""
    if not email or not password:
        return False
    with connect_sqlite(db_path) as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='admin_user'"
        ).fetchone():
            return False
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute("SELECT 1 FROM admin_user LIMIT 1").fetchone()
        if existing:
            con.rollback()
            return False
        clean_name = (name or email).strip()[:120] or email
        clean_email = email.strip().lower()
        now = _now()
        con.execute(
            """INSERT INTO admin_user(name,email,password_hash,created_at,updated_at)
               VALUES (?,?,?,?,?)""",
            (clean_name, clean_email, generate_password_hash(password), now, now),
        )
        con.commit()
        return True


def list_admin_users(db_path: Path) -> list[dict[str, object]]:
    with connect_sqlite(db_path, readonly=True) as con:
        rows = con.execute(
            """SELECT id,name,email,auth_version,created_at,updated_at
               FROM admin_user ORDER BY name COLLATE NOCASE,email COLLATE NOCASE"""
        ).fetchall()
    return [_public_user(row) for row in rows]


def admin_user_count(db_path: Path) -> int:
    with connect_sqlite(db_path, readonly=True) as con:
        return int(con.execute("SELECT COUNT(*) FROM admin_user").fetchone()[0])


def authenticate_admin(db_path: Path, email: str, password: str) -> dict[str, object] | None:
    with connect_sqlite(db_path, readonly=True) as con:
        row = con.execute(
            """SELECT id,name,email,password_hash,auth_version,created_at,updated_at
               FROM admin_user WHERE email=? COLLATE NOCASE""",
            ((email or "").strip(),),
        ).fetchone()
    if not row or not check_password_hash(row["password_hash"], password or ""):
        return None
    return _public_user(row)


def get_admin_user(db_path: Path, user_id: int) -> dict[str, object] | None:
    with connect_sqlite(db_path, readonly=True) as con:
        row = con.execute(
            """SELECT id,name,email,auth_version,created_at,updated_at
               FROM admin_user WHERE id=?""",
            (user_id,),
        ).fetchone()
    return _public_user(row) if row else None


def create_admin_user(db_path: Path, *, name: str, email: str, password: str) -> None:
    clean_name, clean_email = _validate(name, email, password)
    now = _now()
    try:
        with connect_sqlite(db_path) as con:
            con.execute(
                """INSERT INTO admin_user(name,email,password_hash,created_at,updated_at)
                   VALUES (?,?,?,?,?)""",
                (clean_name, clean_email, generate_password_hash(password), now, now),
            )
            con.commit()
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            raise AdminUserError("An administrator already uses that email address.") from exc
        raise


def update_admin_user(
    db_path: Path, user_id: int, *, name: str, email: str, password: str = ""
) -> dict[str, object]:
    clean_name, clean_email = _validate(name, email, password if password else None)
    now = _now()
    try:
        with connect_sqlite(db_path) as con:
            if password:
                con.execute(
                    """UPDATE admin_user SET name=?,email=?,password_hash=?,
                           auth_version=auth_version+1,updated_at=? WHERE id=?""",
                    (clean_name, clean_email, generate_password_hash(password), now, user_id),
                )
            else:
                con.execute(
                    "UPDATE admin_user SET name=?,email=?,updated_at=? WHERE id=?",
                    (clean_name, clean_email, now, user_id),
                )
            if con.total_changes == 0:
                raise AdminUserError("That administrator no longer exists.")
            con.commit()
    except Exception as exc:
        if "UNIQUE constraint failed" in str(exc):
            raise AdminUserError("An administrator already uses that email address.") from exc
        raise
    user = get_admin_user(db_path, user_id)
    if not user:
        raise AdminUserError("That administrator no longer exists.")
    return user


def delete_admin_user(db_path: Path, user_id: int) -> None:
    with connect_sqlite(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT id FROM admin_user WHERE id=?", (user_id,)).fetchone()
        if not row:
            con.rollback()
            raise AdminUserError("That administrator no longer exists.")
        count = int(con.execute("SELECT COUNT(*) FROM admin_user").fetchone()[0])
        if count <= 1:
            con.rollback()
            raise AdminUserError("Pulse must keep at least one administrator account.")
        con.execute("DELETE FROM admin_user WHERE id=?", (user_id,))
        con.commit()
