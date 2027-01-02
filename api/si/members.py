"""Users, project memberships, and who may sign in to which project."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from si.db import APIKey, Membership, User, now
from si.sso import SSOError, is_admin, role_for


def _begin_sqlite_transaction(session: Session) -> None:
    connection = session.connection()
    if connection.dialect.name == "sqlite":
        driver = connection.connection.driver_connection
        assert driver is not None
        if not driver.in_transaction:
            # Legacy sqlite mode does not start a DB transaction for SELECTs before SAVEPOINT.
            connection.exec_driver_sql("BEGIN")


def ensure_user(session: Session, email: str) -> User:
    email = email.strip().lower()
    statement = select(User).where(User.email == email)
    user = session.scalar(statement)
    if user is None:
        try:
            _begin_sqlite_transaction(session)
            with session.begin_nested():
                user = User(email=email)
                session.add(user)
        except IntegrityError:
            # Someone else created the same user first.
            user = session.scalars(statement).one()
    return user


def lock_membership(session: Session, project_id: str, user_id: str) -> Membership | None:
    """The membership, locked: removal and key issuance must not overlap."""
    return session.scalar(select(Membership).where(
        Membership.project_id == project_id, Membership.user_id == user_id)
        .with_for_update().execution_options(populate_existing=True))


def set_member(session: Session, project_id: str, user: User, role: str,
               source: str = "manual") -> Membership:
    """Add, reactivate or change a member; their existing keys take the new role."""
    member = lock_membership(session, project_id, user.id)
    if member is None:
        try:
            _begin_sqlite_transaction(session)
            with session.begin_nested():
                member = Membership(project_id=project_id, user_id=user.id, role=role,
                                    source=source)
                session.add(member)
        except IntegrityError:
            member = lock_membership(session, project_id, user.id)
            assert member is not None
    member.role, member.active, member.source, member.updated_at = role, True, source, now()
    session.execute(update(APIKey).where(
        APIKey.project_id == project_id, APIKey.user_id == user.id).values(role=role)
        .execution_options(synchronize_session=False))
    return member


def remove_member(session: Session, member: Membership) -> None:
    locked = lock_membership(session, member.project_id, member.user_id)
    assert locked is not None
    locked.active, locked.source, locked.updated_at = False, "manual", now()
    session.execute(update(APIKey).where(
        APIKey.project_id == member.project_id, APIKey.user_id == member.user_id)
        .values(revoked=True).execution_options(synchronize_session=False))


def projects(session: Session, user_id: str) -> list[Membership]:
    return list(session.scalars(select(Membership).where(
        Membership.user_id == user_id, Membership.active.is_(True))
        .order_by(Membership.created_at, Membership.project_id)))


def admit(session: Session, email: str, sso_project: str,
          requested: str | None = None) -> tuple[User, Membership]:
    """Decide which project a verified email signs in to, or raise ``SSOError``.

    The SI_OIDC_* settings only ever grant access to ``sso_project``. Every other project
    needs a membership that one of its admins created.
    """
    user = session.scalar(select(User).where(User.email == email))
    active = [member.project_id for member in projects(session, user.id)] if user else []
    target = requested or sso_project
    if not requested and not _open(session, email, user, sso_project):
        # Someone invited only to another project goes there.
        target = next((name for name in active if name != sso_project), sso_project)
    if target != sso_project:
        if user is None or target not in active:
            raise SSOError("You are not a member of this project")
        member = lock_membership(session, target, user.id)
        if member is None or not member.active:
            raise SSOError("You are not a member of this project")
        user.last_login_at = now()
        return user, member

    user = user or ensure_user(session, email)
    member = _admit_sso_member(session, sso_project, user, email)
    user.last_login_at = now()
    return user, member


def _admit_sso_member(session: Session, project_id: str, user: User, email: str) -> Membership:
    """Create or lock a membership, then apply SSO policy without reviving removed access."""
    member = lock_membership(session, project_id, user.id)
    if member is None:
        role = "admin" if is_admin(email) else role_for(email)
        try:
            _begin_sqlite_transaction(session)
            with session.begin_nested():
                member = Membership(project_id=project_id, user_id=user.id, role=role,
                                    source="sso")
                session.add(member)
        except IntegrityError:
            # A concurrent admin admission won the unique membership row.
            member = lock_membership(session, project_id, user.id)
            assert member is not None
    if not member.active:
        raise SSOError("Your access to this project was removed")

    if is_admin(email):
        role = "admin"
    elif member.source == "manual":
        role = member.role
    else:
        role = role_for(email)
    source = "manual" if member.source == "manual" and member.role == role else "sso"
    member.role, member.source, member.updated_at = role, source, now()
    session.execute(update(APIKey).where(
        APIKey.project_id == project_id, APIKey.user_id == user.id).values(role=role)
        .execution_options(synchronize_session=False))
    return member


def _open(session: Session, email: str, user: User | None, sso_project: str) -> bool:
    """Whether signing in to the single sign-on project would succeed."""
    member = session.scalar(select(Membership).where(
        Membership.project_id == sso_project, Membership.user_id == user.id)) if user else None
    if member is not None and (not member.active or member.source == "manual"):
        return member.active
    if is_admin(email):
        return True
    try:
        role_for(email)
    except SSOError:
        return False
    return True
