"""Export and import a project's definitions as one JSON document.

A bundle holds agents with their releases, prompts, datasets and collection metadata. It never
holds API keys, webhook secrets, members, runs, traces or document contents.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from si import releases
from si.db import (
    Agent,
    AgentLabel,
    AgentRelease,
    Collection,
    Dataset,
    DatasetVersion,
    Document,
    Project,
    PromptLabel,
    PromptVersion,
    now,
)
from si.schemas import (
    LABEL_PATTERN,
    AgentCreate,
    CollectionCreate,
    DatasetCreate,
    Input,
    PromptCreate,
)

FORMAT_VERSION = 1


class Label(Input):
    label: str = Field(pattern=LABEL_PATTERN)
    version: int = Field(ge=1)


class DocumentInfo(Input):
    name: str
    source: str
    bytes: int
    chunks: int


class CollectionEntry(CollectionCreate):
    id: str = Field(max_length=36)
    # What to upload again; the bundle does not contain the documents themselves.
    documents: list[DocumentInfo] = Field(default_factory=list)


class ReleaseEntry(Input):
    version: int = Field(ge=1)
    config: AgentCreate
    notes: str = Field(default="", max_length=10000)


class AgentEntry(Input):
    config: AgentCreate
    releases: list[ReleaseEntry] = Field(default_factory=list)
    labels: list[Label] = Field(default_factory=list)


class PromptEntry(PromptCreate):
    version: int = Field(ge=1)


class PromptLabelEntry(Label):
    name: str = Field(min_length=1, max_length=200)


class Bundle(Input):
    format: Literal["si-project"]
    version: Literal[1]
    exported_at: str = ""
    project_name: str = ""
    collections: list[CollectionEntry] = Field(default_factory=list)
    agents: list[AgentEntry] = Field(default_factory=list)
    prompts: list[PromptEntry] = Field(default_factory=list)
    prompt_labels: list[PromptLabelEntry] = Field(default_factory=list)
    datasets: list[DatasetCreate] = Field(default_factory=list)


class Conflict(Exception):
    """The project already has something with the same name."""


def export(session: Session, project: Project) -> dict[str, Any]:
    def rows(model: Any, *order: Any) -> list[Any]:
        return list(session.scalars(
            select(model).where(model.project_id == project.id).order_by(*order, model.id)))

    documents = rows(Document, Document.name)
    agent_releases = rows(AgentRelease, AgentRelease.version)
    agent_labels = rows(AgentLabel, AgentLabel.label)
    return {
        "format": "si-project", "version": FORMAT_VERSION, "exported_at": now().isoformat(),
        "project_name": project.name,
        "collections": [{"id": item.id, "name": item.name, "documents": [
            {"name": "[URL document]" if document.source == "url" else document.name,
             "source": document.source, "bytes": document.bytes,
             "chunks": document.chunks}
            for document in documents if document.collection_id == item.id]}
            for item in rows(Collection, Collection.name)],
        "agents": [{"config": releases.config(item), "releases": [
            {"version": release.version, "config": release.config, "notes": release.notes}
            for release in agent_releases if release.agent_id == item.id],
            "labels": [{"label": label.label, "version": label.version}
                       for label in agent_labels if label.agent_id == item.id]}
            for item in rows(Agent, Agent.name)],
        "prompts": [{"name": item.name, "version": item.version, "template": item.template}
                    for item in rows(PromptVersion, PromptVersion.name, PromptVersion.version)],
        "prompt_labels": [{"name": item.name, "label": item.label, "version": item.version}
                          for item in rows(PromptLabel, PromptLabel.name, PromptLabel.label)],
        "datasets": [{"name": item.name, "description": item.description, "items": item.items}
                     for item in rows(Dataset, Dataset.name)],
    }


def export_snapshot(session: Session, project_id: str) -> dict[str, Any]:
    """Export on a dedicated session whose first PostgreSQL snapshot precedes every export read."""
    bind = session.get_bind()
    with Session(bind=bind, expire_on_commit=False) as snapshot:
        if bind.dialect.name == "postgresql":
            snapshot.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        elif bind.dialect.name == "sqlite":
            snapshot.connection().exec_driver_sql("BEGIN")
        project = snapshot.get(Project, project_id)
        if project is None:
            raise ValueError("Project not found")
        return export(snapshot, project)


def _unique(what: str, values: list[Any]) -> None:
    if len(values) != len(set(values)):
        raise ValueError(f"The bundle repeats a {what}")


def _check(bundle: Bundle) -> None:
    _unique("collection ID", [item.id for item in bundle.collections])
    known = {item.id for item in bundle.collections}
    for agent in bundle.agents:
        name = agent.config.name
        by_version = {release.version: release.config for release in agent.releases}
        _unique("release of " + name, [release.version for release in agent.releases])
        _unique("label of " + name, [label.label for label in agent.labels])
        if any(label.version not in by_version for label in agent.labels):
            raise ValueError(f"A label of agent {name} points at a missing release")
        # Unlabelled history may refer to collections that were deleted since.
        for config in (agent.config, *(by_version[label.version] for label in agent.labels)):
            if not known.issuperset(config.collection_ids):
                raise ValueError(f"Agent {name} uses a collection that is not in the bundle")
    versions = [(item.name, item.version) for item in bundle.prompts]
    _unique("prompt version", versions)
    _unique("prompt label", [(item.name, item.label) for item in bundle.prompt_labels])
    if any((item.name, item.version) not in versions for item in bundle.prompt_labels):
        raise ValueError("A prompt label points at a missing version")
    if any(item.label == "latest" for item in
           [*bundle.prompt_labels, *(label for agent in bundle.agents for label in agent.labels)]):
        raise ValueError('"latest" always means the newest version')


def load(session: Session, project_id: str, bundle: Bundle, *, skip: bool) -> dict[str, Any]:
    """Add the bundle's contents to the session under new IDs; the caller commits."""
    _check(bundle)
    names: dict[str, list[str]] = {
        "collections": [item.name for item in bundle.collections],
        "agents": [item.config.name for item in bundle.agents],
        "prompts": list(dict.fromkeys(item.name for item in bundle.prompts)),
        "datasets": [item.name for item in bundle.datasets],
    }
    existing: dict[str, dict[str, str]] = {}
    models: dict[str, Any] = {"collections": Collection, "agents": Agent,
                              "prompts": PromptVersion, "datasets": Dataset}
    for kind, model in models.items():
        existing[kind] = {}
        for row in session.execute(select(model.name, model.id).where(
                model.project_id == project_id, model.name.in_(names[kind]))):
            if skip and kind == "collections" and row.name in existing[kind]:
                raise Conflict(f"Multiple collections in this project are named: {row.name}")
            existing[kind][row.name] = row.id
    skipped = {kind: [name for name in names[kind] if name in existing[kind]] for kind in names}
    if not skip and any(skipped.values()):
        raise Conflict("Already in this project: " + "; ".join(
            f"{kind}: {', '.join(found[:10])}" for kind, found in skipped.items() if found))
    if skip:
        seen: set[str] = set()
        for name in names["collections"]:
            if name in seen and name in existing["collections"]:
                raise Conflict(f"Multiple collections in the bundle are named: {name}")
            seen.add(name)

    reused_ids = sorted({
        existing["collections"][name]
        for name in names["collections"]
        if name in existing["collections"]
    })
    if reused_ids:
        if not releases.lock_collections(session, project_id, reused_ids):
            raise Conflict("A collection used by this import was deleted")
        locked = dict(session.execute(
            select(Collection.id, Collection.name)
            .where(Collection.project_id == project_id, Collection.id.in_(reused_ids))
            .order_by(Collection.id)
            .with_for_update()
        ).all())
        for name in names["collections"]:
            if name in existing["collections"]:
                target_id = existing["collections"][name]
                if locked.get(target_id) != name:
                    raise Conflict(f"Collection changed while importing: {name}")

    ids: dict[str, str] = {}
    for entry in bundle.collections:
        if entry.name in existing["collections"]:
            ids[entry.id] = existing["collections"][entry.name]
            continue
        collection = Collection(project_id=project_id, name=entry.name)
        session.add(collection)
        session.flush()
        ids[entry.id] = collection.id

    def config(value: AgentCreate) -> dict[str, Any]:
        return {**value.model_dump(),
                "collection_ids": [ids.get(item, item) for item in value.collection_ids]}

    for agent_entry in bundle.agents:
        if agent_entry.config.name in existing["agents"]:
            continue
        agent = Agent(project_id=project_id, **config(agent_entry.config))
        session.add(agent)
        session.flush()
        session.add_all(AgentRelease(
            project_id=project_id, agent_id=agent.id, version=release.version,
            config=config(release.config), notes=release.notes)
            for release in agent_entry.releases)
        session.add_all(AgentLabel(project_id=project_id, agent_id=agent.id, label=label.label,
                                   version=label.version) for label in agent_entry.labels)
    session.add_all(PromptVersion(project_id=project_id, **prompt.model_dump())
                    for prompt in bundle.prompts if prompt.name not in existing["prompts"])
    session.add_all(PromptLabel(project_id=project_id, **label.model_dump())
                    for label in bundle.prompt_labels if label.name not in existing["prompts"])
    for data in bundle.datasets:
        if data.name in existing["datasets"]:
            continue
        cases = [case.model_dump() for case in data.items]
        dataset = Dataset(project_id=project_id, name=data.name, description=data.description,
                          items=cases, version=1)
        session.add(dataset)
        session.flush()
        session.add(DatasetVersion(project_id=project_id, dataset_id=dataset.id, version=1,
                                   items=cases))
    session.flush()
    return {
        "created": {kind: len(names[kind]) - len(skipped[kind]) for kind in names},
        "skipped": skipped,
        # Knowledge bases arrive empty: these documents have to be uploaded again.
        "documents_to_upload": [
            {"collection_id": ids[entry.id], "collection": entry.name,
             "documents": [document.name for document in entry.documents]}
            for entry in bundle.collections
            if entry.documents and entry.name not in existing["collections"]],
    }
