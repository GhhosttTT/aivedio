"""Persistence rules for the current production run, independent of the worker.

The caller owns the transaction: claim and artifact publication must commit
together, and a guarded project-state transition must never update a newer run.
"""

from src.database.models import Project, ProjectStatus, Task as TaskModel, TaskStatus


def update_current_project_state(db, record, project_status, *, require_missing_final=False):
    """An old task callback must never release or fail a newer project run."""

    newer_task = db.query(TaskModel.id).filter(
        TaskModel.project_id == record.project_id,
        TaskModel.id > record.id,
    ).exists()
    query = db.query(Project).filter(
        Project.id == record.project_id,
        Project.status == ProjectStatus.IN_PRODUCTION,
        ~newer_task,
    )
    if require_missing_final:
        query = query.filter((Project.final_video_path.is_(None)) | (Project.final_video_path == ""))
    query.update({Project.status: project_status}, synchronize_session=False)


def reserve_task_completion(db, project_id, task_id):
    """Return the exact task and whether it was atomically reserved for publication."""
    newer_task = db.query(TaskModel.id).filter(
        TaskModel.project_id == project_id, TaskModel.id > task_id,
    ).exists()
    producing_project = db.query(Project.id).filter(
        Project.id == project_id, Project.status == ProjectStatus.IN_PRODUCTION,
    ).exists()
    claimed = db.query(TaskModel).filter(
        TaskModel.id == task_id, TaskModel.project_id == project_id,
        TaskModel.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
        ~newer_task, producing_project,
    ).update({TaskModel.status: TaskStatus.COMPLETED}, synchronize_session=False)
    record = db.query(TaskModel).filter(
        TaskModel.id == task_id, TaskModel.project_id == project_id,
    ).populate_existing().first()
    if record is None:
        raise ValueError("Finalization requires the exact project task record")
    return record, bool(claimed)
