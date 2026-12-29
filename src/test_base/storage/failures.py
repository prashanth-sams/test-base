"""Failure groups, read from the attempts that belong to them, and their triage.

A group's numbers are never stored. They are read from ``attempts`` for the
window and filters asked about — the same runs every other page counts — so a
group can never claim more failures than the results hold, and narrowing to
one branch narrows its counts too. What is stored is what no query can derive:
the group's name, when it was first seen, and a person's triage.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import sqlalchemy as sa
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_base.domain.failures import TriageStatus
from test_base.domain.models import (
    FailureDetail,
    FailureGroupDetail,
    FailureGroupList,
    FailureGroupSummary,
    FailureGroupTest,
    FailureOccurrence,
    FailureTriage,
    utcnow,
)
from test_base.domain.status import TestStatus
from test_base.storage.base import RunFilter
from test_base.storage.models import AttemptRow, FailureGroupRow, RunRow, TestCaseRow
from test_base.storage.repositories import (
    _LIKE_ESCAPE,
    _like,
    is_regression,
    run_conditions,
    run_started_at,
    triage_of,
)

__all__ = ["REGRESSED", "SqlFailureRepository"]

#: The one triage filter that is not a stored status: fixed, and seen since.
REGRESSED = "regressed"

#: How much of a message an occurrence row carries; the full text is one click
#: away, on the attempt.
_MESSAGE_EXCERPT = 500


def _excerpt(failure: Any) -> str | None:
    if not isinstance(failure, dict):
        return None
    message = failure.get("message") or failure.get("type")
    if not message:
        return None
    first = next((line.strip() for line in str(message).splitlines() if line.strip()), "")
    return first[:_MESSAGE_EXCERPT] or None


def _status(raw: str) -> TestStatus:
    try:
        return TestStatus(raw)
    except ValueError:
        return TestStatus.UNKNOWN


class SqlFailureRepository:
    """Lists, reads and triages failure groups."""

    def __init__(self, session: Session) -> None:
        self._session = session

    # ----------------------------------------------------------- reading

    def _stats(self, run_filter: RunFilter, fingerprint: str | None = None) -> Any:
        """Per group, inside the filter: failing attempts, tests, runs, last seen."""
        seen = run_started_at()
        stmt = (
            select(
                AttemptRow.failure_group.label("fingerprint"),
                sa.func.count().label("occurrences"),
                sa.func.count(sa.distinct(AttemptRow.test_id)).label("tests"),
                sa.func.count(sa.distinct(AttemptRow.run_id)).label("runs"),
                sa.func.max(seen).label("last_seen"),
            )
            .select_from(AttemptRow)
            .join(RunRow, RunRow.id == AttemptRow.run_id)
            .where(AttemptRow.failure_group.is_not(None), *run_conditions(run_filter))
            .group_by(AttemptRow.failure_group)
        )
        if fingerprint is not None:
            stmt = stmt.where(AttemptRow.failure_group == fingerprint)
        return stmt

    @staticmethod
    def _summary(group: FailureGroupRow, stats: Any) -> FailureGroupSummary:
        last_seen = stats.last_seen if stats is not None else None
        return FailureGroupSummary(
            fingerprint=group.fingerprint,
            project_key=group.project_key,
            title=group.title,
            exception_type=group.exception_type,
            signature=group.signature,
            location=group.location,
            triage=triage_of(group),
            regressed=is_regression(group, last_seen),
            first_seen_at=group.first_seen_at,
            first_seen_run_id=group.first_seen_run_id,
            last_seen_at=last_seen,
            occurrences=int(stats.occurrences or 0) if stats is not None else 0,
            tests=int(stats.tests or 0) if stats is not None else 0,
            runs=int(stats.runs or 0) if stats is not None else 0,
        )

    def list_groups(
        self,
        run_filter: RunFilter,
        *,
        triage: Sequence[str] = (),
        search: str | None = None,
        sort: str = "recent",
    ) -> FailureGroupList:
        """The groups that failed inside the filter, newest or most frequent first."""
        stats = self._stats(run_filter).subquery()
        stmt = select(FailureGroupRow, stats).join(
            stats, stats.c.fingerprint == FailureGroupRow.fingerprint
        )
        conditions: list[Any] = []
        if run_filter.workspace_id is not None:
            conditions.append(FailureGroupRow.workspace_id == run_filter.workspace_id)
        wanted = set(triage)
        if wanted:
            clauses: list[Any] = []
            plain = sorted(wanted - {REGRESSED})
            if plain:
                clauses.append(FailureGroupRow.status.in_(plain))
            if REGRESSED in wanted:
                # Stored timestamps are fixed-width UTC strings: comparing them
                # compares the moments, on SQLite and PostgreSQL alike.
                clauses.append(
                    sa.and_(
                        FailureGroupRow.status == TriageStatus.FIXED.value,
                        FailureGroupRow.resolved_at.is_not(None),
                        stats.c.last_seen > FailureGroupRow.resolved_at,
                    )
                )
            conditions.append(sa.or_(*clauses))
        if search:
            term = _like(search)
            conditions.append(
                sa.or_(
                    FailureGroupRow.title.ilike(term, escape=_LIKE_ESCAPE),
                    FailureGroupRow.signature.ilike(term, escape=_LIKE_ESCAPE),
                    FailureGroupRow.owner.ilike(term, escape=_LIKE_ESCAPE),
                    FailureGroupRow.issue_url.ilike(term, escape=_LIKE_ESCAPE),
                )
            )
        if conditions:
            stmt = stmt.where(*conditions)

        total = self._session.execute(
            select(sa.func.count()).select_from(stmt.subquery())
        ).scalar_one()
        if sort == "occurrences":
            order = (stats.c.occurrences.desc(), stats.c.last_seen.desc())
        else:
            order = (stats.c.last_seen.desc(), stats.c.occurrences.desc())
        rows = self._session.execute(
            stmt.order_by(*order, FailureGroupRow.fingerprint.asc())
            .limit(max(0, run_filter.limit))
            .offset(max(0, run_filter.offset))
        ).all()
        return FailureGroupList(
            groups=[self._summary(row[0], row) for row in rows],
            total=int(total),
            limit=run_filter.limit,
            offset=run_filter.offset,
        )

    def get_group(
        self,
        fingerprint: str,
        run_filter: RunFilter,
        *,
        tests_limit: int = 50,
        occurrences_limit: int = 30,
    ) -> FailureGroupDetail | None:
        """One group: its triage, its newest failure, and where it struck."""
        group = self._session.get(FailureGroupRow, fingerprint)
        if group is None or (
            run_filter.workspace_id is not None and group.workspace_id != run_filter.workspace_id
        ):
            return None
        stats = self._session.execute(self._stats(run_filter, fingerprint)).first()
        seen = run_started_at()
        in_group = (AttemptRow.failure_group == fingerprint, *run_conditions(run_filter))
        same_case = sa.and_(
            TestCaseRow.run_id == AttemptRow.run_id, TestCaseRow.test_id == AttemptRow.test_id
        )

        occurrence_rows = self._session.execute(
            select(AttemptRow, RunRow, TestCaseRow.name)
            .join(RunRow, RunRow.id == AttemptRow.run_id)
            .outerjoin(TestCaseRow, same_case)
            .where(*in_group)
            .order_by(seen.desc(), AttemptRow.attempt_number.desc())
            .limit(max(0, occurrences_limit))
        ).all()
        occurrences = [
            FailureOccurrence(
                run_id=run.id,
                run_name=run.name,
                project_key=run.project_key,
                branch=run.branch,
                environment=run.environment,
                started_at=run.started_at or run.created_at,
                test_id=attempt.test_id,
                test_name=name or "(unnamed test)",
                attempt_number=attempt.attempt_number,
                status=_status(attempt.status),
                message=_excerpt(attempt.failure),
            )
            for attempt, run, name in occurrence_rows
        ]
        latest: FailureDetail | None = None
        if occurrence_rows and isinstance(occurrence_rows[0][0].failure, dict):
            try:
                latest = FailureDetail.model_validate(occurrence_rows[0][0].failure)
            except PydanticValidationError:
                latest = None

        # One row per test: its latest failure's run and name, and its count —
        # in one pass, rather than a query per test.
        ranked = (
            select(
                AttemptRow.test_id.label("test_id"),
                RunRow.id.label("run_id"),
                seen.label("seen"),
                TestCaseRow.name.label("name"),
                TestCaseRow.suite_path.label("suite_path"),
                sa.func.row_number()
                .over(partition_by=AttemptRow.test_id, order_by=seen.desc())
                .label("rank"),
                sa.func.count().over(partition_by=AttemptRow.test_id).label("occurrences"),
            )
            .select_from(AttemptRow)
            .join(RunRow, RunRow.id == AttemptRow.run_id)
            .outerjoin(TestCaseRow, same_case)
            .where(*in_group)
        ).subquery()
        test_rows = self._session.execute(
            select(ranked)
            .where(ranked.c.rank == 1)
            .order_by(ranked.c.occurrences.desc(), ranked.c.seen.desc())
            .limit(max(0, tests_limit))
        ).all()
        tests = [
            FailureGroupTest(
                test_id=row.test_id,
                name=row.name or "(unnamed test)",
                suite_path=row.suite_path,
                occurrences=int(row.occurrences or 0),
                last_seen_at=row.seen,
                last_run_id=row.run_id,
            )
            for row in test_rows
        ]
        return FailureGroupDetail(
            group=self._summary(group, stats),
            latest=latest,
            tests=tests,
            occurrences=occurrences,
        )

    # ------------------------------------------------------------ triage

    def triage(
        self, fingerprint: str, workspace_id: uuid.UUID, changes: Mapping[str, Any]
    ) -> FailureGroupSummary | None:
        """Apply a person's verdict. Only the keys present in ``changes`` move.

        Marking a group fixed starts its regression clock — from now — when it
        was not fixed before, or when it was and has failed again since: that
        is "fixed, again". Saving a fixed group's note or owner leaves the
        clock alone, so editing the ticket link can never hide a regression.
        """
        group = self._session.get(FailureGroupRow, fingerprint)
        if group is None or group.workspace_id != workspace_id:
            return None
        now = utcnow()
        if changes.get("status") is not None:
            status = TriageStatus(changes["status"])
            if status is TriageStatus.FIXED:
                if group.status != TriageStatus.FIXED.value or is_regression(
                    group, self._last_seen(fingerprint)
                ):
                    group.resolved_at = now
            else:
                group.resolved_at = None
            group.status = status.value
        for field in ("owner", "issue_url", "note"):
            if field in changes:
                setattr(group, field, changes[field] or None)
        group.triaged_at = now
        group.updated_at = now
        self._session.flush()
        stats = self._session.execute(
            self._stats(RunFilter(workspace_id=workspace_id, limit=1), fingerprint)
        ).first()
        return self._summary(group, stats)

    def current_triage(
        self, fingerprint: str, workspace_id: uuid.UUID
    ) -> tuple[str, FailureTriage] | None:
        """A group's project and its triage as it stands — what the audit log compares with."""
        group = self._session.get(FailureGroupRow, fingerprint)
        if group is None or group.workspace_id != workspace_id:
            return None
        return group.project_key, triage_of(group)

    def _last_seen(self, fingerprint: str) -> Any:
        return self._session.execute(
            select(sa.func.max(run_started_at()))
            .select_from(AttemptRow)
            .join(RunRow, RunRow.id == AttemptRow.run_id)
            .where(AttemptRow.failure_group == fingerprint)
        ).scalar_one_or_none()
