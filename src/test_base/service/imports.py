"""Importing a report file — the path shared by the CLI, the REST API and the SDK.

``test-base ingest results.xml``, ``POST /api/v1/imports`` and
``test-base publish`` all end up here, and all of them get the same
:class:`~test_base.domain.models.ImportResult` back. That is not a coincidence,
it is the point: a format that works locally works over HTTP, and a warning you
see in the terminal is the same warning the API returns.

The sequence is always the same:

1. Read the upload into a bounded, seekable buffer — bounded because
   auto-detection needs to rewind, and a stream we cannot rewind would force us
   to hold the whole file in memory anyway. The limit is
   ``Settings.max_report_bytes`` and it is enforced while reading, not after.
2. Pick an adapter — ``--format`` if the caller named one, otherwise scored
   detection across every installed adapter.
3. Parse to domain events. The adapter never touches the database.
4. Apply the events in one transaction, idempotently.
5. Optionally keep the original file as a ``raw_report`` artifact, so a parser
   bug can be re-run against the exact bytes that caused it.
6. Publish what was applied to the live bus.
"""

from __future__ import annotations

import hashlib
import io
import uuid
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import IO, Any

from test_base.adapters import select_adapter
from test_base.adapters.base import ParseContext
from test_base.domain.access import AuditAction, Caller, Role
from test_base.domain.events import DomainEvent, EventType
from test_base.domain.identity import run_id_for_key
from test_base.domain.models import (
    Artifact,
    ArtifactKind,
    ImportedFile,
    ImportResult,
    ParserWarning,
    RunContext,
    RunCounts,
    ShardRef,
    TestType,
    TriggerType,
    utcnow,
)
from test_base.errors import AdapterError, PayloadTooLargeError, TestBaseError, ValidationError
from test_base.logging import get_logger
from test_base.service.access import require_role
from test_base.service.audit import cli_caller, record
from test_base.service.runtime import AppContext
from test_base.storage.base import WriteResult

__all__ = [
    "ImportRequest",
    "ImportService",
    "ImportUpload",
    "decompress_bounded",
    "read_bounded",
]

#: The run events a shard's identity is stamped onto.
_RUN_EVENTS = frozenset({EventType.RUN_QUEUED, EventType.RUN_STARTED, EventType.RUN_FINISHED})

logger = get_logger(__name__)

_CHUNK = 256 * 1024

#: gzip's magic number. CI systems gzip their artifacts routinely, so a
#: `results.xml.gz` arriving at the import endpoint is ordinary rather than
#: exotic.
_GZIP_MAGIC = b"\x1f\x8b"


def read_bounded(stream: IO[bytes], max_bytes: int, *, what: str = "report") -> io.BytesIO:
    """Read at most ``max_bytes`` into memory, refusing anything larger.

    Refusing *while* reading matters: checking a Content-Length header is
    advisory, and reading first and measuring afterwards is exactly the denial
    of service the limit exists to prevent.
    """
    buffer = io.BytesIO()
    total = 0
    while True:
        chunk = stream.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(
                f"{what} exceeds the {max_bytes} byte limit "
                f"(TEST_BASE_MAX_REPORT_BYTES); split the upload or raise the limit",
                detail={"limit_bytes": max_bytes},
            )
        buffer.write(chunk)
    buffer.seek(0)
    return buffer


def decompress_bounded(buffer: io.BytesIO, max_bytes: int) -> io.BytesIO:
    """Transparently gunzip an upload, refusing one that expands too far.

    A gzip stream can be a decompression bomb: a few kilobytes on the wire that
    become gigabytes in memory, which is why the ceiling
    (``TEST_BASE_MAX_DECOMPRESSED_BYTES``) is enforced *during* the expansion and
    not after it. Anything that is not gzip is returned untouched.

    Only gzip is handled, deliberately. A zip or a tar is an archive of many
    files, and "which of these is the report?" is a question with no good
    default; those are rejected as unknown formats instead of guessed at.
    """
    head = buffer.read(2)
    buffer.seek(0)
    if head != _GZIP_MAGIC:
        return buffer

    decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
    out = io.BytesIO()
    total = 0
    try:
        while True:
            chunk = buffer.read(_CHUNK)
            if not chunk:
                break
            expanded = decompressor.decompress(chunk, max_bytes - total + 1)
            total += len(expanded)
            if total > max_bytes:
                raise PayloadTooLargeError(
                    f"the gzipped report expands past the {max_bytes} byte limit "
                    f"(TEST_BASE_MAX_DECOMPRESSED_BYTES); it may be a decompression bomb",
                    detail={"limit_bytes": max_bytes},
                )
            out.write(expanded)
        tail = decompressor.flush()
        total += len(tail)
        if total > max_bytes:
            raise PayloadTooLargeError(
                f"the gzipped report expands past the {max_bytes} byte limit "
                f"(TEST_BASE_MAX_DECOMPRESSED_BYTES); it may be a decompression bomb",
                detail={"limit_bytes": max_bytes},
            )
        out.write(tail)
    except zlib.error as exc:
        raise AdapterError(f"this file begins as gzip but does not decompress: {exc}") from exc

    # zlib does not treat a truncated stream as an error — it returns whatever it
    # managed to inflate and stops. Left unchecked, half a report would reach the
    # adapter and fail as an unrecognised format, sending whoever uploaded it
    # looking in entirely the wrong place.
    if not decompressor.eof:
        raise AdapterError(
            "this gzip stream ends early — the upload was truncated or the file is corrupt"
        )

    logger.debug("gunzipped %s bytes into %s", buffer.getbuffer().nbytes, total)
    out.seek(0)
    buffer.seek(0)
    return out


@dataclass(slots=True)
class ImportRequest:
    """Everything a caller can say about a report beyond its bytes."""

    project_key: str
    run_id: uuid.UUID | None = None
    name: str | None = None
    team: str | None = None
    component: str | None = None
    test_type: TestType = TestType.OTHER
    trigger: TriggerType = TriggerType.UNKNOWN
    context: RunContext | None = None
    tags: list[str] | None = None
    metadata: dict[str, Any] | None = None
    explicit_format: str | None = None
    filename: str | None = None
    content_type: str | None = None
    source: str = "urn:test-base:import"
    idempotency_key: str | None = None
    store_raw: bool | None = None
    #: Names the CI run instead of ``run_id`` — ``$GITHUB_RUN_ID``, say — so
    #: every shard derives the same run id without being handed one.
    run_key: str | None = None
    #: Which slice of a sharded run these files are.
    shard: ShardRef | None = None


@dataclass(slots=True)
class ImportUpload:
    """One file of an import, as it arrived."""

    stream: IO[bytes]
    filename: str | None = None
    content_type: str | None = None


@dataclass(slots=True)
class _ParsedFile:
    """A file read, detected and parsed — everything short of being applied."""

    upload: ImportUpload
    adapter: str
    confidence: float
    buffer: io.BytesIO
    raw_size: int
    digest: str
    events: list[DomainEvent]
    warnings: list[ParserWarning] = field(default_factory=list)

    @property
    def run_id(self) -> uuid.UUID:
        return self.events[0].run_id


class ImportService:
    """Turns uploaded reports into a stored run.

    An import that writes anything is audited as ``import.created``, in the
    import's own transaction (ADR-0006 D5); a replay that changes nothing is not.
    """

    def __init__(self, context: AppContext, caller: Caller | None = None) -> None:
        self._context = context
        self._settings = context.settings
        self._caller = caller or cli_caller()

    def import_stream(self, stream: IO[bytes], request: ImportRequest) -> ImportResult:
        """Import one report: :meth:`import_files` with a single file."""
        upload = ImportUpload(stream, filename=request.filename, content_type=request.content_type)
        return self.import_files([upload], request)

    def import_files(self, uploads: Sequence[ImportUpload], request: ImportRequest) -> ImportResult:
        """Import one or more reports into one run — all of them, or none.

        Every file is read, detected and parsed before anything is written, so
        one file that cannot be parsed fails the whole import, nothing lands,
        and retrying is safe. Then each file is applied as its own batch, all in
        one transaction:

        * its events' source names the upload's content digest, so two
          *different* files can never be mistaken for each other's duplicates,
          while the *same* file uploaded again still changes nothing;
        * its sequence numbers continue the run's instead of restarting at 1;
        * a result that disagrees with what an earlier upload recorded for the
          same test becomes that test's next attempt instead of overwriting it.
        """
        started = utcnow()
        require_role(self._context, self._caller, Role.PUBLISH, request.project_key)
        if not uploads:
            raise ValidationError("no report file was uploaded")
        if len(uploads) > self._settings.max_import_files:
            raise PayloadTooLargeError(
                f"{len(uploads)} files in one import exceeds the limit of "
                f"{self._settings.max_import_files} (TEST_BASE_MAX_IMPORT_FILES); "
                "split them across imports",
                detail={"limit_files": self._settings.max_import_files},
            )
        suggested = self._suggested_run_id(request)

        budget = self._settings.max_decompressed_bytes
        parsed: list[_ParsedFile] = []
        for upload in uploads:
            file = self._parse(upload, request, suggested, budget)
            budget -= file.buffer.getbuffer().nbytes
            parsed.append(file)

        # An adapter may pick its own run id (a Test Base JSON report can carry
        # one), so take the id the events agreed on — and refuse files that
        # disagree, rather than quietly splitting one import across two runs.
        run_ids = {file.run_id for file in parsed}
        if len(run_ids) > 1:
            raise ValidationError(
                "these files belong to different runs; import them separately",
                detail={
                    "runs": {
                        file.upload.filename or f"file {index + 1}": str(file.run_id)
                        for index, file in enumerate(parsed)
                    }
                },
            )
        run_id = parsed[0].run_id
        many = len(parsed) > 1
        warnings = [
            warning
            for file in parsed
            for warning in (self._locate(file, w) if many else w for w in file.warnings)
        ]
        label = ", ".join(dict.fromkeys(file.adapter for file in parsed))

        # A run id an upload reuses may belong to another project; writing into
        # it needs that project too (ADR-0006 D7). Read before the write lock.
        with self._context.uow_factory(read_only=True) as uow:
            existing = uow.runs.get_run(run_id)
        if existing is not None and existing.project_key != request.project_key:
            require_role(self._context, self._caller, Role.PUBLISH, existing.project_key)

        with self._context.uow_factory() as uow:
            if request.idempotency_key:
                total = sum(len(file.events) for file in parsed)
                replayed = uow.events.replay(request.idempotency_key, total)
                if replayed is not None:
                    return self._replayed(replayed, parsed, request, label, started)

            batches = [
                uow.events.apply_events(file.events, merge=True, rebase=True, refold=False)
                for file in parsed
            ]
            uow.events.refold(run_id)
            uow.runs.annotate_run(run_id, source_adapter=label, warnings=warnings)
            for file in parsed:
                self._maybe_store_raw(uow, run_id, file, request)
            combined = WriteResult(
                run_id=run_id,
                applied=sum(batch.applied for batch in batches),
                ignored=sum(batch.ignored for batch in batches),
                created_run=any(batch.created_run for batch in batches),
                suites_touched=sum(batch.suites_touched for batch in batches),
                tests_touched=sum(batch.tests_touched for batch in batches),
                attempts_created=sum(batch.attempts_created for batch in batches),
                emitted=[event for batch in batches for event in batch.emitted],
            )
            if request.idempotency_key:
                uow.events.remember(request.idempotency_key, combined)
            audited = bool(combined.applied or combined.created_run)
            if audited:
                record(
                    uow,
                    self._context.workspace_id,
                    self._caller,
                    AuditAction.IMPORT_CREATED,
                    project_key=request.project_key,
                    target_type="run",
                    target_id=str(run_id),
                    changes={
                        key: value
                        for key, value in {
                            "files": [file.upload.filename or "<stream>" for file in parsed],
                            "adapter": label,
                            "events": combined.applied,
                            "created_run": combined.created_run,
                            "run_key": request.run_key,
                            "shard": str(request.shard) if request.shard else None,
                        }.items()
                        if value is not None
                    },
                )
            uow.commit()
        if audited:
            self._context.publish_memo.add((str(run_id), self._caller.principal.id))

        self._context.bus.publish_nowait(self._context.workspace_id, combined.emitted)

        with self._context.uow_factory(read_only=True) as uow:
            run = uow.runs.get_run(run_id)

        logger.info(
            "imported %s with %s: %s events applied, %s ignored, run %s%s",
            ", ".join(file.upload.filename or "<stream>" for file in parsed),
            label,
            combined.applied,
            combined.ignored,
            run_id,
            f", shard {request.shard}" if request.shard else "",
        )
        return ImportResult(
            run_id=run_id,
            project_key=request.project_key,
            adapter=label,
            format=label,
            detection_confidence=round(min(file.confidence for file in parsed), 3),
            created=combined.created_run,
            counts=run.counts if run else RunCounts(),
            suites_imported=combined.suites_touched,
            tests_imported=combined.tests_touched,
            attempts_imported=combined.attempts_created,
            events_applied=combined.applied,
            events_ignored=combined.ignored,
            warnings=warnings,
            duration_ms=int((utcnow() - started).total_seconds() * 1000),
            shard=request.shard,
            files=[
                ImportedFile(
                    filename=file.upload.filename,
                    adapter=file.adapter,
                    detection_confidence=round(file.confidence, 3),
                    tests_imported=batch.tests_touched,
                    events_applied=batch.applied,
                    events_ignored=batch.ignored,
                )
                for file, batch in zip(parsed, batches, strict=True)
            ],
        )

    # ----------------------------------------------------------- helpers

    def _suggested_run_id(self, request: ImportRequest) -> uuid.UUID:
        """The run these files go into, unless a file names its own."""
        run_key = request.run_key.strip() if request.run_key is not None else None
        if request.run_key is not None and not run_key:
            raise ValidationError("the run key is empty")
        if run_key and len(run_key) > 512:
            raise ValidationError("the run key is longer than 512 characters")
        if run_key and request.run_id is not None:
            raise ValidationError("give a run id or a run key, not both")
        if run_key:
            return run_id_for_key(
                workspace=self._context.workspace_id,
                project=request.project_key,
                run_key=run_key,
            )
        return request.run_id or uuid.uuid4()

    def _parse(
        self,
        upload: ImportUpload,
        request: ImportRequest,
        run_id: uuid.UUID,
        budget: int,
    ) -> _ParsedFile:
        """Read, decompress, detect and parse one file. Writes nothing."""
        uploaded = read_bounded(upload.stream, self._settings.max_report_bytes)
        raw_size = uploaded.getbuffer().nbytes
        if raw_size == 0:
            raise AdapterError("the uploaded report is empty", detail={"filename": upload.filename})

        # Adapters see plain bytes; whether the upload arrived compressed is this
        # layer's problem, not theirs. The expansion ceiling is shared by every
        # file of the import, so many small bombs are no better than one big one.
        buffer = decompress_bounded(uploaded, max(budget, 0))
        if buffer is not uploaded:
            logger.debug("import %s arrived gzipped", upload.filename)
        elif raw_size > budget:
            raise PayloadTooLargeError(
                f"these files add up to more than {self._settings.max_decompressed_bytes} "
                "bytes (TEST_BASE_MAX_DECOMPRESSED_BYTES); split them across imports",
                detail={"limit_bytes": self._settings.max_decompressed_bytes},
            )

        adapter, confidence = select_adapter(
            buffer,
            filename=upload.filename,
            content_type=upload.content_type,
            explicit_format=request.explicit_format,
        )
        digest = hashlib.sha256(buffer.getbuffer()).hexdigest()
        buffer.seek(0)

        parse_context = ParseContext(
            workspace_id=self._context.workspace_id,
            project_key=request.project_key,
            run_id=run_id,
            name=request.name,
            team=request.team,
            component=request.component,
            test_type=request.test_type,
            trigger=request.trigger,
            context=request.context or RunContext(),
            tags=list(request.tags or []),
            metadata=dict(request.metadata or {}),
            # Which upload an event came from is part of its identity. Adapters
            # derive event ids from (source, run, sequence, type), and every
            # file numbers its events from 1 — so without this, a second file
            # imported into a run was discarded as a duplicate of the first.
            source=f"{request.source}#{digest[:32]}",
            filename=upload.filename,
            max_text_bytes=self._settings.max_text_field_bytes,
        )

        try:
            events: list[DomainEvent] = list(adapter.parse(buffer, parse_context))
        except TestBaseError:
            raise
        except Exception as exc:  # an adapter bug must not read as a server crash
            logger.exception("adapter %s failed to parse %s", adapter.name, upload.filename)
            raise AdapterError(
                f"the {adapter.name} adapter could not parse {upload.filename or 'this file'}: "
                f"{exc}",
                detail={"adapter": adapter.name, "filename": upload.filename},
            ) from exc

        if not events:
            raise AdapterError(
                f"the {adapter.name} adapter parsed {upload.filename or 'the file'} but found "
                "no test results in it",
                detail={"adapter": adapter.name, "filename": upload.filename},
            )
        if request.shard is not None:
            events = [self._stamp_shard(event, request.shard) for event in events]

        return _ParsedFile(
            upload=upload,
            adapter=adapter.name,
            confidence=confidence,
            buffer=buffer,
            raw_size=raw_size,
            digest=digest,
            events=events,
            warnings=parse_context.warnings.to_list(),
        )

    @staticmethod
    def _stamp_shard(event: DomainEvent, shard: ShardRef) -> DomainEvent:
        """Mark a run event as this shard's. The caller's word beats the file's."""
        if event.type not in _RUN_EVENTS:
            return event
        return event.model_copy(update={"data": {**event.data, "shard": shard.model_dump()}})

    @staticmethod
    def _locate(file: _ParsedFile, warning: ParserWarning) -> ParserWarning:
        """Prefix a warning's location with its file, when an import has several."""
        name = file.upload.filename
        if not name:
            return warning
        where = f"{name}: {warning.location}" if warning.location else name
        return warning.model_copy(update={"location": where})

    def _replayed(
        self,
        replayed: WriteResult,
        parsed: list[_ParsedFile],
        request: ImportRequest,
        label: str,
        started: Any,
    ) -> ImportResult:
        """The answer to an import retried under a key that already succeeded.

        Describes the run the first attempt wrote — which, for an import that
        let the server pick the run id, is not the fresh id this attempt was
        given — and applies nothing.
        """
        with self._context.uow_factory(read_only=True) as uow:
            run = uow.runs.get_run(replayed.run_id)
        return ImportResult(
            run_id=replayed.run_id,
            project_key=request.project_key,
            adapter=label,
            format=label,
            detection_confidence=round(min(file.confidence for file in parsed), 3),
            created=replayed.created_run,
            counts=run.counts if run else RunCounts(),
            suites_imported=replayed.suites_touched,
            tests_imported=replayed.tests_touched,
            attempts_imported=replayed.attempts_created,
            events_applied=0,
            events_ignored=replayed.ignored,
            duration_ms=int((utcnow() - started).total_seconds() * 1000),
            shard=request.shard,
            files=[
                ImportedFile(
                    filename=file.upload.filename,
                    adapter=file.adapter,
                    detection_confidence=round(file.confidence, 3),
                    events_ignored=len(file.events),
                )
                for file in parsed
            ],
        )

    def _maybe_store_raw(
        self, uow: Any, run_id: uuid.UUID, file: _ParsedFile, request: ImportRequest
    ) -> Artifact | None:
        """Keep the original upload, unless the operator turned that off.

        Content-addressed, so re-importing the same file a hundred times from a
        hundred shards costs one copy on disk.
        """
        store_raw = request.store_raw
        if store_raw is None:
            store_raw = self._settings.store_raw_reports
        if not store_raw:
            return None

        buffer = file.buffer
        buffer.seek(0)
        stored = uow.artifacts.put(buffer, max_bytes=self._settings.max_report_bytes)
        buffer.seek(0)
        artifact = Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            kind=ArtifactKind.RAW_REPORT,
            name=file.upload.filename or "report",
            content_type=file.upload.content_type or "application/octet-stream",
            size_bytes=file.raw_size,
            sha256=stored.sha256 if stored else file.digest,
            metadata={"imported_at": utcnow().isoformat()},
        )
        recorded: Artifact = uow.artifacts.record(artifact)
        return recorded
