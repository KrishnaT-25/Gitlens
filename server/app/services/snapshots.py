from dataclasses import dataclass
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from app.config import settings
from app.errors import AppError
from app.models import Chunk, Job, Repository, Snapshot, SnapshotFile, SnapshotNode, now
from app.quotas import consume
from app.adapters.github import parse_repo_url, resolve_repo

@dataclass(frozen=True)
class Submission:
    snapshot: Snapshot
    ref: str


def has_index_content(db: Session, snapshot_id: str, version: int) -> bool:
    files = select(SnapshotFile.id).where(SnapshotFile.snapshot_id == snapshot_id,
                                         SnapshotFile.index_version == version).exists()
    chunks = select(Chunk.id).where(Chunk.snapshot_id == snapshot_id, Chunk.index_version == version).exists()
    root = select(SnapshotNode.id).where(SnapshotNode.snapshot_id == snapshot_id,
                                        SnapshotNode.index_version == version,
                                        SnapshotNode.path == "", SnapshotNode.node_type == "directory").exists()
    return bool(db.scalar(select(files & chunks & root)))


def _queue_incomplete_index(db: Session, snapshot: Snapshot) -> None:
    if snapshot.status != "ready" or has_index_content(db, snapshot.id, snapshot.index_version):
        return
    db.execute(insert(Job).values(snapshot_id=snapshot.id, status="queued")
               .on_conflict_do_nothing(index_elements=[Job.snapshot_id]))
    # The worker acquires the job lock before the snapshot lock.
    job = db.scalar(select(Job).where(Job.snapshot_id == snapshot.id)
                    .with_for_update().execution_options(populate_existing=True))
    db.refresh(snapshot, with_for_update=True)
    if snapshot.status != "ready" or has_index_content(db, snapshot.id, snapshot.index_version):
        return
    if snapshot.index_version > settings.index_schema_version:
        raise AppError("index_schema_downgrade", "This worker cannot rebuild a newer index.", 409)
    snapshot.status = "queued"
    snapshot.summary = snapshot.index_report = None
    snapshot.error_code = None
    if job.status in {"done", "failed"}:
        job.status = "queued"
        job.attempts = 0
        job.next_attempt_at = now()
        job.error_code = job.lease_until = job.lease_token = job.dispatched_at = None


def submit(db: Session, url: str, user_id: str) -> Submission:
    repo_url = parse_repo_url(url)
    resolved = resolve_repo(repo_url)
    owner, name, branch, sha = resolved.owner, resolved.name, resolved.default_branch, resolved.sha
    # Serialize submissions of the same GitHub identity, including casing variants.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
               {"identity": f"{owner}/{name}".lower()})
    repository = db.scalar(select(Repository).where(
        func.lower(Repository.owner) == owner.lower(),
        func.lower(Repository.name) == name.lower()).order_by(Repository.id).limit(1))
    if repository is None:
        repository = Repository(owner=owner, name=name,
                                canonical_url=f"https://github.com/{owner}/{name}", default_branch=branch)
        db.add(repository)
        db.flush()
    else:
        repository.default_branch = branch
    repo_id = repository.id
    snapshot_id = db.execute(insert(Snapshot).values(repository_id=repo_id, sha=sha, status="queued").on_conflict_do_nothing(index_elements=[Snapshot.repository_id, Snapshot.sha]).returning(Snapshot.id)).scalar_one_or_none()
    if snapshot_id:
        consume(db, f"user:{user_id}", "snapshots", settings.daily_user_snapshots)
        consume(db, "global", "snapshots", settings.daily_global_snapshots)
        db.execute(insert(Job).values(snapshot_id=snapshot_id, status="queued").on_conflict_do_nothing(index_elements=[Job.snapshot_id]))
    else:
        snapshot_id = db.execute(select(Snapshot.id).where(Snapshot.repository_id == repo_id, Snapshot.sha == sha)).scalar_one()
        _queue_incomplete_index(db, db.get(Snapshot, snapshot_id))
    db.commit()
    return Submission(db.get(Snapshot, snapshot_id), resolved.ref)

def get_snapshot(db: Session, snapshot_id: str) -> Snapshot:
    snapshot = db.get(Snapshot, snapshot_id)
    if not snapshot:
        raise AppError("snapshot_not_found", "Snapshot not found.", 404)
    return snapshot

def retry_snapshot(db: Session, snapshot_id: str, user_id: str) -> Snapshot:
    snapshot = db.execute(select(Snapshot).where(Snapshot.id == snapshot_id).with_for_update()).scalar_one_or_none()
    if not snapshot:
        raise AppError("snapshot_not_found", "Snapshot not found.", 404)
    if snapshot.status != "failed":
        raise AppError("retry_unavailable", "Only failed analyses can be retried.", 409)
    consume(db, f"user:{user_id}", "snapshots", settings.daily_user_snapshots)
    consume(db, "global", "snapshots", settings.daily_global_snapshots)
    job = db.execute(select(Job).where(Job.snapshot_id == snapshot_id).with_for_update()).scalar_one()
    job.attempts = 0
    job.status = "queued"
    job.error_code = None
    job.lease_until = None
    job.lease_token = None
    job.next_attempt_at = now()
    snapshot.status = "queued"
    snapshot.error_code = None
    db.commit()
    return snapshot
