"""Project and workstream registry CLI adapters."""

from __future__ import annotations

from typing import Any, Callable

import typer

from ..errors import ValidationError
from ..project_models import (
    ProjectApprovalInput,
    ProjectMergeInput,
    ProposalRejectionInput,
    ProjectProposalInput,
    ProjectRegistrationInput,
    ProjectResolveInput,
    ProjectUpdateInput,
    WorkstreamApprovalInput,
    WorkstreamMergeInput,
    WorkstreamProposalInput,
    WorkstreamRegistrationInput,
    WorkstreamResolveInput,
    WorkstreamUpdateInput,
)
from ..public_api import page_envelope
from .common import (
    bounded_limit,
    cursor_offset,
    next_offset_cursor,
    read_object,
    run,
    runtime,
)


def _page(
    operation: str,
    *,
    items: list[dict[str, Any]],
    limit: int,
    offset: int,
    has_more: bool,
    fingerprint: str,
) -> dict[str, Any]:
    return page_envelope(
        items,
        limit=limit,
        next_cursor=next_offset_cursor(
            operation,
            offset,
            len(items),
            has_more=has_more,
            fingerprint=fingerprint,
        ),
    )


def project_show(ctx: typer.Context, project_id: str = typer.Argument(...)) -> None:
    run("project.show", lambda: runtime(ctx).service(read_only=True).get_project(project_id))


def project_resolve(
    ctx: typer.Context,
    project_id: str | None = typer.Option(None, "--id"),
    name: str | None = typer.Option(None, "--name"),
    locator_type: str | None = typer.Option(None, "--locator-type"),
    locator: str | None = typer.Option(None, "--locator"),
) -> None:
    run(
        "project.resolve",
        lambda: runtime(ctx).service(read_only=True).resolve_project(
            ProjectResolveInput(
                project_id=project_id,
                name_or_alias=name,
                locator_type=locator_type,
                locator=locator,
            )
        ),
    )


def project_list(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        offset, fingerprint = cursor_offset("project.list", cursor, {"status": status})
        result = runtime(ctx).service(read_only=True).list_projects(
            status=status, limit=effective_limit, offset=offset
        )
        return _page(
            "project.list",
            items=result["projects"],
            limit=effective_limit,
            offset=offset,
            has_more=result["has_more"],
            fingerprint=fingerprint,
        )

    run("project.list", work)


def project_register(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "project.register",
        lambda: runtime(ctx).service(read_only=False).register_project(
            ProjectRegistrationInput.model_validate(read_object(input_source)),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        ),
    )


def project_update(
    ctx: typer.Context,
    project_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_object(input_source)
        if "expected_revision" not in raw:
            raise ValidationError("project update requires expected_revision")
        return runtime(ctx).service(read_only=False).update_project(
            project_id,
            ProjectUpdateInput.model_validate(raw),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    run("project.update", work)


def project_merge(
    ctx: typer.Context,
    source_project_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_object(input_source)
        if not {"expected_source_revision", "expected_target_revision"} <= raw.keys():
            raise ValidationError("project merge requires both expected revisions")
        return runtime(ctx).service(read_only=False).merge_project(
            source_project_id,
            ProjectMergeInput.model_validate(raw),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    run("project.merge", work)


def project_proposal_create(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "project.proposal.create",
        lambda: runtime(ctx).service(read_only=False).propose_project(
            ProjectProposalInput.model_validate(read_object(input_source)),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        ),
    )


def project_proposal_show(ctx: typer.Context, proposal_id: str = typer.Argument(...)) -> None:
    run(
        "project.proposal.show",
        lambda: runtime(ctx).service(read_only=True).get_project_proposal(proposal_id),
    )


def project_proposal_list(
    ctx: typer.Context,
    status: str = typer.Option("pending", "--status"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        offset, fingerprint = cursor_offset(
            "project.proposal.list", cursor, {"status": status}
        )
        result = runtime(ctx).service(read_only=True).list_project_proposals(
            status=status, limit=effective_limit, offset=offset
        )
        return _page(
            "project.proposal.list",
            items=result["proposals"],
            limit=effective_limit,
            offset=offset,
            has_more=result["has_more"],
            fingerprint=fingerprint,
        )

    run("project.proposal.list", work)


def project_proposal_approve(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "project.proposal.approve",
        lambda: runtime(ctx).service(read_only=False).approve_project_proposal(
            proposal_id,
            ProjectApprovalInput.model_validate(read_object(input_source)),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        ),
    )


def project_proposal_reject(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    def work() -> dict[str, Any]:
        rejection = ProposalRejectionInput.model_validate(read_object(input_source))
        return runtime(ctx).service(read_only=False).reject_project_proposal(
            proposal_id,
            reason=rejection.reason,
            expected_digest=rejection.expected_digest,
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    run("project.proposal.reject", work)


def workstream_show(ctx: typer.Context, workstream_id: str = typer.Argument(...)) -> None:
    run(
        "workstream.show",
        lambda: runtime(ctx).service(read_only=True).get_workstream(workstream_id),
    )


def workstream_resolve(
    ctx: typer.Context,
    workstream_id: str | None = typer.Option(None, "--id"),
    name: str | None = typer.Option(None, "--name"),
    project_id: str | None = typer.Option(None, "--project"),
) -> None:
    run(
        "workstream.resolve",
        lambda: runtime(ctx).service(read_only=True).resolve_workstream(
            WorkstreamResolveInput(
                workstream_id=workstream_id,
                name_or_alias=name,
                project_id=project_id,
            )
        ),
    )


def workstream_list(
    ctx: typer.Context,
    project_id: str | None = typer.Option(None, "--project"),
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        selectors = {"project_id": project_id, "status": status}
        offset, fingerprint = cursor_offset("workstream.list", cursor, selectors)
        result = runtime(ctx).service(read_only=True).list_workstreams(
            project_id=project_id,
            status=status,
            limit=effective_limit,
            offset=offset,
        )
        return _page(
            "workstream.list",
            items=result["workstreams"],
            limit=effective_limit,
            offset=offset,
            has_more=result["has_more"],
            fingerprint=fingerprint,
        )

    run("workstream.list", work)


def workstream_register(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "workstream.register",
        lambda: runtime(ctx).service(read_only=False).register_workstream(
            WorkstreamRegistrationInput.model_validate(read_object(input_source)),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        ),
    )


def workstream_update(
    ctx: typer.Context,
    workstream_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_object(input_source)
        if "expected_revision" not in raw:
            raise ValidationError("workstream update requires expected_revision")
        return runtime(ctx).service(read_only=False).update_workstream(
            workstream_id,
            WorkstreamUpdateInput.model_validate(raw),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    run("workstream.update", work)


def workstream_merge(
    ctx: typer.Context,
    source_workstream_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    def work() -> dict[str, Any]:
        raw = read_object(input_source)
        if not {"expected_source_revision", "expected_target_revision"} <= raw.keys():
            raise ValidationError("workstream merge requires both expected revisions")
        return runtime(ctx).service(read_only=False).merge_workstream(
            source_workstream_id,
            WorkstreamMergeInput.model_validate(raw),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    run("workstream.merge", work)


def workstream_proposal_create(
    ctx: typer.Context,
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "workstream.proposal.create",
        lambda: runtime(ctx).service(read_only=False).propose_workstream(
            WorkstreamProposalInput.model_validate(read_object(input_source)),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        ),
    )


def workstream_proposal_show(ctx: typer.Context, proposal_id: str = typer.Argument(...)) -> None:
    run(
        "workstream.proposal.show",
        lambda: runtime(ctx).service(read_only=True).get_workstream_proposal(proposal_id),
    )


def workstream_proposal_list(
    ctx: typer.Context,
    status: str = typer.Option("pending", "--status"),
    limit: int = typer.Option(20, "--limit"),
    cursor: str | None = typer.Option(None, "--cursor"),
) -> None:
    def work() -> dict[str, Any]:
        effective_limit = bounded_limit(limit)
        offset, fingerprint = cursor_offset(
            "workstream.proposal.list", cursor, {"status": status}
        )
        result = runtime(ctx).service(read_only=True).list_workstream_proposals(
            status=status, limit=effective_limit, offset=offset
        )
        return _page(
            "workstream.proposal.list",
            items=result["proposals"],
            limit=effective_limit,
            offset=offset,
            has_more=result["has_more"],
            fingerprint=fingerprint,
        )

    run("workstream.proposal.list", work)


def workstream_proposal_approve(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    run(
        "workstream.proposal.approve",
        lambda: runtime(ctx).service(read_only=False).approve_workstream_proposal(
            proposal_id,
            WorkstreamApprovalInput.model_validate(read_object(input_source)),
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        ),
    )


def workstream_proposal_reject(
    ctx: typer.Context,
    proposal_id: str = typer.Argument(...),
    input_source: str = typer.Option(..., "--input"),
    idempotency_key: str = typer.Option(..., "--idempotency-key"),
    agent: str | None = typer.Option(None, "--agent"),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    def work() -> dict[str, Any]:
        rejection = ProposalRejectionInput.model_validate(read_object(input_source))
        return runtime(ctx).service(read_only=False).reject_workstream_proposal(
            proposal_id,
            reason=rejection.reason,
            expected_digest=rejection.expected_digest,
            agent=agent,
            session_id=session_id,
            idempotency_key=idempotency_key,
        )

    run("workstream.proposal.reject", work)


HANDLERS: dict[str, Callable[..., None]] = {
    "project.show": project_show,
    "project.resolve": project_resolve,
    "project.list": project_list,
    "project.register": project_register,
    "project.update": project_update,
    "project.merge": project_merge,
    "project.proposal.create": project_proposal_create,
    "project.proposal.show": project_proposal_show,
    "project.proposal.list": project_proposal_list,
    "project.proposal.approve": project_proposal_approve,
    "project.proposal.reject": project_proposal_reject,
    "workstream.show": workstream_show,
    "workstream.resolve": workstream_resolve,
    "workstream.list": workstream_list,
    "workstream.register": workstream_register,
    "workstream.update": workstream_update,
    "workstream.merge": workstream_merge,
    "workstream.proposal.create": workstream_proposal_create,
    "workstream.proposal.show": workstream_proposal_show,
    "workstream.proposal.list": workstream_proposal_list,
    "workstream.proposal.approve": workstream_proposal_approve,
    "workstream.proposal.reject": workstream_proposal_reject,
}
