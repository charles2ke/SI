"""Create and list projects. Projects are isolation boundaries, so only operators add them.

``python -m si.projects create NAME [--admin-email EMAIL]`` prints the new project's ID and
an admin API key once. ``python -m si.projects list`` shows every project.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from si.auth import audit, hash_key, issue_key
from si.db import APIKey, Project, SessionLocal
from si.members import ensure_user, set_member


def create(session: Session, name: str, admin_email: str | None = None) -> dict[str, Any]:
    project = Project(name=name)
    session.add(project)
    session.flush()
    raw = issue_key()
    key = APIKey(project_id=project.id, name="Project admin", role="admin", key_hash=hash_key(raw))
    session.add(key)
    session.flush()
    if admin_email:
        set_member(session, project.id, ensure_user(session, admin_email), "admin")
    audit(session, key, "project.create", project.id)
    session.commit()
    return {"project_id": project.id, "name": project.name, "api_key": raw}


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("create")
    new.add_argument("name")
    new.add_argument("--admin-email")
    commands.add_parser("list")
    options = parser.parse_args(arguments)
    with SessionLocal() as session:
        if options.command == "create":
            print(json.dumps(create(session, options.name, options.admin_email)))
        else:
            for project in session.scalars(select(Project).order_by(Project.name)):
                print(json.dumps({"project_id": project.id, "name": project.name}))


if __name__ == "__main__":
    main()
