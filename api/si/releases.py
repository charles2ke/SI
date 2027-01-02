"""Versioned agent releases: frozen configurations that labels point at."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from si.db import Agent, AgentLabel, AgentRelease, Collection, Run

FIELDS = ("name", "system_prompt", "model", "tools", "collection_ids", "max_steps")


def config(agent: Agent) -> dict[str, Any]:
    return {field: getattr(agent, field) for field in FIELDS}


def lock_collections(session: Session, project_id: str, ids: list[str]) -> bool:
    """Lock existing project collections until the caller commits its reference."""
    if not ids:
        return True
    expected = set(ids)
    found = set(session.scalars(
        select(Collection.id)
        .where(Collection.project_id == project_id, Collection.id.in_(expected))
        .order_by(Collection.id)
        .with_for_update()
    ))
    return found == expected


def resolve(session: Session, agent_id: str, ref: str) -> AgentRelease | None:
    """Find a release by version number, ``latest``, or a label such as ``production``."""
    statement = select(AgentRelease).where(AgentRelease.agent_id == agent_id)
    if re.fullmatch(r"[0-9]{1,10}", ref) and int(ref) <= 2**31 - 1:
        statement = statement.where(AgentRelease.version == int(ref))
    elif ref != "latest":
        statement = statement.where(AgentRelease.version == select(AgentLabel.version).where(
            AgentLabel.agent_id == agent_id, AgentLabel.label == ref).scalar_subquery())
    return session.scalar(statement.order_by(AgentRelease.version.desc()).limit(1))


def effective_agent(session: Session, run: Run) -> Any:
    """The configuration a run must use: its release, or else the agent's draft."""
    agent = session.scalar(
        select(Agent).where(Agent.id == run.agent_id, Agent.project_id == run.project_id))
    if agent is None or run.release_version is None:
        return agent
    release = resolve(session, agent.id, str(run.release_version))
    if release is None:
        raise ValueError(f"Agent release {run.release_version} not found")
    return SimpleNamespace(id=agent.id, project_id=agent.project_id, **release.config)


def labelled_users(session: Session, project_id: str, collection_id: str) -> list[str]:
    """Labelled releases that still search a collection, as ``agent (label)``."""
    rows = session.execute(
        select(Agent.name, AgentLabel.label, AgentRelease.config)
        .join(AgentLabel, AgentLabel.agent_id == Agent.id)
        .join(AgentRelease, (AgentRelease.agent_id == Agent.id)
              & (AgentRelease.version == AgentLabel.version))
        .where(Agent.project_id == project_id))
    return sorted(f"{name} ({label})" for name, label, frozen in rows
                  if collection_id in (frozen.get("collection_ids") or []))
