"""Transactional, idempotent persistence for final watcher jobs."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend.app.dedupe import (
    icims_linked,
    icims_posting,
    posting_specific_url_key,
    source_number,
    stable_requisition_key,
)
from backend.app.posting_identity import SAME, compare

from internship_signal.domain.roles import EXPANDED_ROLE_ID, current_tracks

from .career_level import NEW_GRAD_JUNIOR
from .catalog import CompanyCatalog
from .catch_up import resolve_import_catch_ups
from .database import HostedDatabase
from .identity_shadow import (
    IdentityResolutionReport,
    IdentityShadowReport,
    ImportedJob,
    ResolutionPlan,
    SourceEvidence,
    plan_identity_resolution,
    record_import_identities,
    row_source_key,
    run_identity_shadow,
)
from .job_mapper import (
    FinalJobsStructureError,
    MappedJob,
    MappedJobs,
    ReportedClosure,
    fits_source_metadata,
    map_final_jobs,
)
from .location_holds import record_location_holds, release_location_holds
from .match_service import reconcile_jobs
from .models import HostedJob, HostedJobImportAttempt, HostedJobImportRun
from .notification_enqueue import enqueue_import_notifications
from .notification_guard import MODE_OFF, NotificationGuard, NotificationGuardReport
from .row_ownership import (
    Incoming,
    OwnershipReport,
    Placement,
    batch_non_specific_urls,
    load_postings,
    load_rows,
    location_unstated,
    new_watcher_job_id,
    plan_placements,
    unproven_targets,
    stored_evidence,
)
from .services import utc_now
from .settings import stage_alerts_from
from .source_recovery import (
    FRESH_FOR,
    baseline_sources,
    carry_history,
    hold_alerts,
    mark_history,
    read_whole,
)
from .timing import HostedTiming, stage

_FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
_SOURCE_TYPE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Serializes imports: which row a posting belongs to is decided from the rows of
# other postings. The wait is bounded so an overlapping run fails cleanly
# instead of queueing indefinitely.
IMPORT_LOCK_KEY = "hosted-job-import"
_IMPORT_LOCK_TIMEOUT = "300s"
_LOCK_NOT_AVAILABLE = "55P03"


class JobImportError(RuntimeError):
    code = "job_import_failed"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.code)


class ImportAlreadyRunning(JobImportError):
    code = "source_import_already_running"


class FailedImportRetryRequired(JobImportError):
    code = "failed_source_requires_explicit_retry"


class InvalidImportSource(JobImportError):
    code = "invalid_import_source"


class InvalidFinalJobs(JobImportError):
    code = "invalid_final_jobs"


class JobUpsertFailed(JobImportError):
    code = "job_upsert_failed"


class ImportLockUnavailable(JobImportError):
    code = "hosted_import_lock_unavailable"


@dataclass(frozen=True)
class ImportCounters:
    jobs_received: int
    jobs_inserted: int
    jobs_updated: int
    jobs_unchanged: int
    jobs_skipped: int
    matches_created: int = 0


@dataclass(frozen=True)
class JobImportResult:
    run_id: uuid.UUID
    source_fingerprint: str
    outcome: str
    counters: ImportCounters
    skipped_reasons: dict[str, int]
    # This run's newly inserted match rows and their new-opening subset, kept
    # in memory only for the post-import audit (``app.hosted.import_audit``).
    # They are excluded from equality and repr, and an already-imported
    # result carries none.
    created_match_ids: tuple[uuid.UUID, ...] = field(
        default=(), compare=False, repr=False
    )
    new_opening_match_ids: tuple[uuid.UUID, ...] = field(
        default=(), compare=False, repr=False
    )
    # Phase 2 shadow tracking outcome; ``None`` whenever it is disabled or
    # the import did not run. It never affects the import's own result.
    identity_shadow: IdentityShadowReport | None = field(
        default=None, compare=False, repr=False
    )
    # Phase 3 resolution outcome: enforced decisions, or shadow diagnostics
    # when only shadow tracking is on; ``None`` when shadow tracking is off.
    identity_resolution: IdentityResolutionReport | None = field(
        default=None, compare=False, repr=False
    )
    # Duplicate-notification guard outcome; ``None`` whenever the guard is off
    # or the import did not run. The IDs are the matches it withheld alerts
    # from, so the post-import audit does not report those alerts as missing.
    notification_guard: NotificationGuardReport | None = field(
        default=None, compare=False, repr=False
    )
    # How often a posting's row differed from the one its ID names; ``None``
    # when the import did not run.
    ownership: OwnershipReport | None = field(
        default=None, compare=False, repr=False
    )
    notification_guard_suppressed_match_ids: tuple[uuid.UUID, ...] = field(
        default=(), compare=False, repr=False
    )

    @property
    def already_imported(self) -> bool:
        return self.outcome == "already_imported"


@dataclass(frozen=True)
class _Claim:
    run_id: uuid.UUID
    attempt_id: uuid.UUID | None
    existing_result: JobImportResult | None = None


class JobImportService:
    def __init__(
        self,
        database: HostedDatabase,
        catalog: CompanyCatalog,
        *,
        clock: Callable[[], datetime] = utc_now,
        identity_shadow: bool = False,
        identity_resolution: bool = False,
        notification_guard: str = MODE_OFF,
        expanded_roles: bool = False,
    ) -> None:
        self.database = database
        self.catalog = catalog
        self.clock = clock
        # Also store postings under the role tracks beyond the legacy roles.
        self.expanded_roles = expanded_roles
        # Phase 2 shadow tracking of stable identities and source evidence.
        # Off by default; see ``app.hosted.identity_shadow``.
        self.identity_shadow = identity_shadow
        # Phase 3 enforced resolution. Off by default, and never on without
        # shadow tracking, whose ownership records it relies on.
        self.identity_resolution = identity_resolution and identity_shadow
        # Off by default; see ``app.hosted.notification_guard``.
        self.notification_guard = notification_guard

    def import_jobs(
        self,
        final_jobs: Sequence[Mapping[str, object]],
        *,
        source_fingerprint: str,
        source_identifier: str,
        source_type: str,
        retry_failed: bool = False,
        backfill: bool = False,
        timing: HostedTiming | None = None,
        source_evidence: SourceEvidence | None = None,
    ) -> JobImportResult:
        """Persist one final-job sequence, reconcile matches, and enqueue alerts.

        ``backfill`` marks an explicit, operator-requested controlled import,
        such as the first import after a new career stage becomes storable.
        Its matches still reconcile so stored state is accurate, but it creates
        no notification work, and the jobs it first stores are marked so their
        new ``first_seen_at`` never makes them look newly posted later. It is
        never inferred from dates. ``timing`` only records stage durations.

        When the service was built with ``identity_shadow``, a separate
        transaction after the import commits records identity and source
        evidence (``source_evidence``). It never changes the import, and its
        failure is only reported in ``JobImportResult.identity_shadow``.

        With ``identity_resolution`` as well, the import transaction first
        takes the import advisory lock, then updates the existing job a row's
        strong identities unambiguously single out instead of the legacy
        ``watcher_job_id`` target, and writes identity ownership before it
        commits. Without it, the shadow pass only reports what would have
        resolved.
        """

        fingerprint = _validated_fingerprint(source_fingerprint)
        identifier = _validated_source_identifier(source_identifier)
        import_source_type = _validated_source_type(source_type)
        observed_at = _observation_time(self.clock())
        claim = self._claim_source(
            fingerprint=fingerprint,
            identifier=identifier,
            source_type=import_source_type,
            observed_at=observed_at,
            retry_failed=retry_failed,
        )
        if claim.existing_result is not None:
            return claim.existing_result
        assert claim.attempt_id is not None

        mapped: MappedJobs | None = None
        shadow_jobs: list[ImportedJob] | None = [] if self.identity_shadow else None
        resolution: ResolutionPlan | None = None
        guard = (
            NotificationGuard(self.notification_guard)
            if self.notification_guard != MODE_OFF
            else None
        )
        try:
            with stage(timing, "job_mapping"):
                mapped = map_final_jobs(
                    final_jobs, self.catalog, expanded_roles=self.expanded_roles
                )
            inserted = 0
            updated = 0
            unchanged = 0
            with self.database.session_factory.begin() as db:
                _acquire_import_lock(db)
                run = db.scalar(
                    select(HostedJobImportRun)
                    .where(HostedJobImportRun.id == claim.run_id)
                    .with_for_update()
                )
                attempt = db.scalar(
                    select(HostedJobImportAttempt)
                    .where(HostedJobImportAttempt.id == claim.attempt_id)
                    .with_for_update()
                )
                if (
                    run is None
                    or attempt is None
                    or run.status != "running"
                    or attempt.status != "running"
                ):
                    raise ImportAlreadyRunning()
                affected_job_ids: list[uuid.UUID] = []
                with stage(timing, "job_upsert"):
                    if self.identity_resolution:
                        resolution = plan_identity_resolution(
                            db, final_jobs, mapped.jobs
                        )
                    non_specific = batch_non_specific_urls(final_jobs)
                    every_posting = load_postings(
                        final_jobs, mapped.jobs, non_specific_urls=non_specific
                    )
                    if resolution is not None:
                        resolution = resolution.refusing(
                            unproven_targets(
                                db,
                                every_posting,
                                resolution.targets,
                                use_records=self.identity_shadow,
                                non_specific_urls=non_specific,
                            )
                        )
                    targets = (
                        resolution.targets
                        if resolution is not None
                        else (None,) * len(mapped.jobs)
                    )
                    unresolved = [
                        index for index, target in enumerate(targets) if target is None
                    ]
                    postings = [every_posting[index] for index in unresolved]
                    planned, ownership = plan_placements(
                        postings,
                        load_rows(
                            db,
                            postings,
                            use_records=self.identity_shadow,
                            non_specific_urls=non_specific,
                        ),
                        reserved={target for target in targets if target is not None},
                    )
                    placements = dict(
                        zip(unresolved, zip(postings, planned), strict=True)
                    )
                    # Observations are written only while the shadow is on, so
                    # without it there is no current history to judge by.
                    baseline_rows = (
                        _baseline_rows(
                            db, final_jobs, mapped.jobs, source_evidence, observed_at
                        )
                        if self.identity_shadow
                        else frozenset()
                    )
                    recovering: list[uuid.UUID] = []
                    new_rows: list[uuid.UUID] = []
                    # Postings only the wider stage wording recognises: nothing
                    # is announced before the configured date, and afterwards
                    # only what is shown not to be backlog.
                    alerts_from = stage_alerts_from()
                    stage_quiet = alerts_from is None or observed_at.date() < alerts_from
                    held: list[uuid.UUID] = []
                    unproven_rows = (
                        frozenset()
                        if stage_quiet
                        else _unproven_rows(
                            db,
                            final_jobs,
                            mapped.jobs,
                            source_evidence,
                            since=alerts_from,
                            now=observed_at,
                        )
                    )
                    for index, mapped_job in enumerate(mapped.jobs):
                        target_id = targets[index]
                        quiet_stage = mapped_job.newly_recognized and stage_quiet
                        # Old by the source's own statement, or from a job list
                        # newly read that does not say when.
                        age = _stated_age(mapped_job, observed_at.date())
                        old_listing = mapped_job.posting_date is None and (
                            mapped_job.listed_backlog
                            if age is None
                            else age > FRESH_FOR.days
                            and (mapped_job.newly_recognized or mapped_job.listed_backlog)
                        )
                        unproven = index in unproven_rows
                        stored_quietly = (
                            backfill
                            or index in baseline_rows
                            or quiet_stage
                            or unproven
                            or old_listing
                        )
                        if target_id is None:
                            posting, placement = placements[index]
                            outcome, job_id = self._upsert_job(
                                db,
                                mapped_job,
                                observed_at,
                                backfill=stored_quietly,
                                posting=posting,
                                placement=placement,
                                non_specific_urls=non_specific,
                            )
                        else:
                            outcome, job_id = self._update_resolved(
                                db,
                                target_id,
                                mapped_job,
                                observed_at,
                                backfill=stored_quietly,
                            )
                        if index in baseline_rows or (
                            (mapped_job.newly_recognized or mapped_job.listed_backlog)
                            and outcome == "inserted"
                        ):
                            recovering.append(job_id)
                        if quiet_stage or (
                            (unproven or old_listing) and outcome == "inserted"
                        ):
                            held.append(job_id)
                        if shadow_jobs is not None:
                            shadow_jobs.append(
                                ImportedJob(mapped_job, job_id, outcome)
                            )
                        if outcome == "inserted":
                            inserted += 1
                            affected_job_ids.append(job_id)
                            new_rows.append(job_id)
                        elif outcome == "updated":
                            updated += 1
                            affected_job_ids.append(job_id)
                        else:
                            unchanged += 1
                    if recovering:
                        # Before reconciliation, which reads the mark.
                        marked = mark_history(db, recovering, now=observed_at)
                        print(f"HOSTED-RECOVERY history_marked={marked}")
                    if held and (marked := hold_alerts(db, held, now=observed_at)):
                        print(f"HOSTED-STAGE-WORDING alerts_held={marked}")
                    if new_rows and (carried := carry_history(db, new_rows, now=observed_at)):
                        print(f"HOSTED-RECOVERY history_carried={carried}")
                    closed_ids = self._close_reported(db, mapped.closures, observed_at)
                    updated += len(closed_ids)
                    affected_job_ids.extend(closed_ids)
                    if resolution is not None and shadow_jobs is not None:
                        resolution = resolution.with_outcomes(
                            [job.outcome for job in shadow_jobs]
                        )
                        # The ownership that justified a resolution commits or
                        # rolls back with it.
                        record_import_identities(
                            db,
                            final_jobs=final_jobs,
                            imported=shadow_jobs,
                            evidence=source_evidence,
                            observed_at=observed_at,
                        )

                # Reconciliation shares the job-persistence transaction, so a
                # succeeded run can never report partially applied matches.
                with stage(timing, "match_reconciliation"):
                    reconciliation = reconcile_jobs(
                        db, affected_job_ids, now=observed_at
                    )
                # Only genuinely new openings notify. Recent-opening catch-up
                # and every match an explicit backfill creates stay silent.
                if not backfill:
                    with stage(timing, "notification_enqueue"):
                        enqueue_import_notifications(
                            db,
                            reconciliation.new_opening_match_ids,
                            import_run_id=run.id,
                            now=observed_at,
                            guard=guard,
                        )
                        record_location_holds(
                            db, reconciliation.location_held_match_ids, now=observed_at
                        )
                        # A watchlist activated before its companies were
                        # collected completes its one catch-up here instead.
                        resolve_import_catch_ups(
                            db, affected_job_ids, now=observed_at, guard=guard
                        )
                        released = release_location_holds(
                            db,
                            affected_job_ids,
                            import_run_id=run.id,
                            now=observed_at,
                            guard=guard,
                        )
                        if released:
                            print(f"HOSTED-LOCATION alerts_released={released}")

                run.status = "succeeded"
                run.completed_at = observed_at
                run.jobs_received = mapped.jobs_received
                run.jobs_inserted = inserted
                run.jobs_updated = updated
                run.jobs_unchanged = unchanged
                run.jobs_skipped = mapped.jobs_skipped
                run.matches_created = reconciliation.created
                run.failure_summary = None
                run.updated_at = observed_at
                attempt.status = "succeeded"
                attempt.completed_at = observed_at
                attempt.failure_summary = None

            result = JobImportResult(
                run_id=claim.run_id,
                source_fingerprint=fingerprint,
                outcome="imported",
                counters=ImportCounters(
                    jobs_received=mapped.jobs_received,
                    jobs_inserted=inserted,
                    jobs_updated=updated,
                    jobs_unchanged=unchanged,
                    jobs_skipped=mapped.jobs_skipped,
                    matches_created=reconciliation.created,
                ),
                skipped_reasons=mapped.skipped_reasons,
                created_match_ids=reconciliation.created_match_ids,
                new_opening_match_ids=reconciliation.new_opening_match_ids,
                notification_guard=guard.report() if guard is not None else None,
                ownership=ownership,
                notification_guard_suppressed_match_ids=(
                    tuple(guard.suppressed_match_ids) if guard is not None else ()
                ),
            )
        except Exception as exc:
            received = mapped.jobs_received if mapped is not None else _safe_length(final_jobs)
            skipped = mapped.jobs_skipped if mapped is not None else 0
            failure = _failure_code(exc)
            self._record_failure(
                claim,
                observed_at=observed_at,
                jobs_received=received,
                jobs_skipped=skipped,
                failure_summary=failure,
            )
            if isinstance(exc, FinalJobsStructureError):
                raise InvalidFinalJobs() from exc
            if isinstance(exc, JobImportError):
                raise
            raise JobUpsertFailed() from exc

        # Outside the import's failure handling on purpose: the import has
        # committed, and shadow tracking reports its own failures and never
        # raises, so it can neither fail nor mark failed a committed run.
        if shadow_jobs is not None:
            with stage(timing, "identity_shadow"):
                report = run_identity_shadow(
                    self.database,
                    import_run_id=claim.run_id,
                    observed_at=observed_at,
                    final_jobs=final_jobs,
                    imported=shadow_jobs,
                    evidence=source_evidence,
                    resolution_diagnostics=resolution is None,
                )
            result = replace(
                result,
                identity_shadow=report,
                identity_resolution=(
                    resolution.report if resolution is not None else report.resolution
                ),
            )
        return result

    def _claim_source(
        self,
        *,
        fingerprint: str,
        identifier: str,
        source_type: str,
        observed_at: datetime,
        retry_failed: bool,
    ) -> _Claim:
        try:
            with self.database.session_factory.begin() as db:
                run = db.scalar(
                    select(HostedJobImportRun).where(
                        HostedJobImportRun.source_fingerprint == fingerprint
                    )
                )
                if run is not None:
                    if run.status == "succeeded":
                        return _Claim(
                            run_id=run.id,
                            attempt_id=None,
                            existing_result=_result_from_run(run),
                        )
                    if run.status == "running":
                        raise ImportAlreadyRunning()
                    if not retry_failed:
                        raise FailedImportRetryRequired()
                    run = db.scalar(
                        select(HostedJobImportRun)
                        .where(HostedJobImportRun.id == run.id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    assert run is not None
                    return self._claim_existing(
                        db,
                        run,
                        observed_at=observed_at,
                        retry_failed=retry_failed,
                    )
                run = HostedJobImportRun(
                    source_fingerprint=fingerprint,
                    source_identifier=identifier,
                    source_type=source_type,
                    started_at=observed_at,
                    status="running",
                    jobs_received=0,
                    jobs_inserted=0,
                    jobs_updated=0,
                    jobs_unchanged=0,
                    jobs_skipped=0,
                    matches_created=0,
                    created_at=observed_at,
                    updated_at=observed_at,
                )
                db.add(run)
                db.flush()
                attempt = HostedJobImportAttempt(
                    import_run_id=run.id,
                    attempt_number=1,
                    started_at=observed_at,
                    status="running",
                )
                db.add(attempt)
                db.flush()
                return _Claim(run_id=run.id, attempt_id=attempt.id)
        except IntegrityError:
            # A concurrent creator won the unique-fingerprint claim. Re-read
            # its committed state rather than weakening the database guard.
            with self.database.session_factory() as db:
                run = db.scalar(
                    select(HostedJobImportRun).where(
                        HostedJobImportRun.source_fingerprint == fingerprint
                    )
                )
                if run is None:
                    raise JobUpsertFailed() from None
                if run.status == "succeeded":
                    return _Claim(
                        run_id=run.id,
                        attempt_id=None,
                        existing_result=_result_from_run(run),
                    )
                if run.status == "running":
                    raise ImportAlreadyRunning() from None
                raise FailedImportRetryRequired() from None

    def _claim_existing(
        self,
        db: Session,
        run: HostedJobImportRun,
        *,
        observed_at: datetime,
        retry_failed: bool,
    ) -> _Claim:
        if run.status == "succeeded":
            return _Claim(
                run_id=run.id,
                attempt_id=None,
                existing_result=_result_from_run(run),
            )
        if run.status == "running":
            raise ImportAlreadyRunning()
        if not retry_failed:
            raise FailedImportRetryRequired()
        attempt_number = (
            db.scalar(
                select(func.max(HostedJobImportAttempt.attempt_number)).where(
                    HostedJobImportAttempt.import_run_id == run.id
                )
            )
            or 0
        ) + 1
        run.status = "running"
        run.started_at = observed_at
        run.completed_at = None
        run.jobs_received = 0
        run.jobs_inserted = 0
        run.jobs_updated = 0
        run.jobs_unchanged = 0
        run.jobs_skipped = 0
        run.matches_created = 0
        run.failure_summary = None
        run.updated_at = observed_at
        attempt = HostedJobImportAttempt(
            import_run_id=run.id,
            attempt_number=attempt_number,
            started_at=observed_at,
            status="running",
        )
        db.add(attempt)
        db.flush()
        return _Claim(run_id=run.id, attempt_id=attempt.id)

    def _upsert_job(
        self,
        db: Session,
        mapped: MappedJob,
        observed_at: datetime,
        *,
        backfill: bool,
        posting: Incoming,
        placement: Placement,
        non_specific_urls: frozenset[str],
    ) -> tuple[str, uuid.UUID]:
        """Update the planned row, or insert under the planned ID.

        The plan is rechecked against the locked row, so a writer without this
        rule (an older version of the service during a deploy) cannot make one
        opening take over another's row.
        """

        if placement.row_id is not None:
            existing = db.scalar(
                select(HostedJob)
                .where(HostedJob.id == placement.row_id)
                .with_for_update()
            )
            if existing is not None:
                current = _row_evidence(existing, non_specific_urls)
                # Unchanged since it was chosen, or provably this posting anyway.
                if current == placement.seen or compare(posting.evidence, current) == SAME:
                    return self._update_existing(
                        db, existing, mapped, observed_at, backfill=backfill
                    )
        watcher_job_id = placement.watcher_job_id
        taken: set[str] = set()
        while True:
            inserted_id = self._insert_job(
                db, mapped, watcher_job_id, observed_at, backfill=backfill
            )
            if inserted_id is not None:
                return "inserted", inserted_id
            existing = db.scalar(
                select(HostedJob)
                .where(HostedJob.watcher_job_id == watcher_job_id)
                .with_for_update()
            )
            if existing is None:
                raise JobUpsertFailed()
            current = _row_evidence(existing, non_specific_urls)
            if current == posting.stored or compare(posting.evidence, current) == SAME:
                return self._update_existing(
                    db, existing, mapped, observed_at, backfill=backfill
                )
            taken.add(watcher_job_id)
            watcher_job_id = new_watcher_job_id(posting, taken)

    @staticmethod
    def _insert_job(
        db: Session,
        mapped: MappedJob,
        watcher_job_id: str,
        observed_at: datetime,
        *,
        backfill: bool,
    ) -> uuid.UUID | None:
        return db.scalar(
            postgresql_insert(HostedJob)
            .values(
                watcher_job_id=watcher_job_id,
                **mapped.business_values(),
                first_seen_at=observed_at,
                last_seen_at=observed_at,
                closed_at=None if mapped.is_open else observed_at,
                first_seen_in_backfill=backfill,
                created_at=observed_at,
                updated_at=observed_at,
            )
            .on_conflict_do_nothing(index_elements=[HostedJob.watcher_job_id])
            .returning(HostedJob.id)
        )

    def _update_resolved(
        self,
        db: Session,
        target_id: uuid.UUID,
        mapped: MappedJob,
        observed_at: datetime,
        *,
        backfill: bool = False,
    ) -> tuple[str, uuid.UUID]:
        """Apply a row to the existing job its identities resolved to.

        The target keeps its ``id`` and ``watcher_job_id``; every ordinary
        update, source-precedence, and open/close rule applies unchanged.
        """

        existing = db.scalar(
            select(HostedJob).where(HostedJob.id == target_id).with_for_update()
        )
        if existing is None:
            raise JobUpsertFailed()
        return self._update_existing(
            db, existing, mapped, observed_at, backfill=backfill
        )

    def _update_existing(
        self,
        db: Session,
        existing: HostedJob,
        mapped: MappedJob,
        observed_at: datetime,
        *,
        backfill: bool = False,
    ) -> tuple[str, uuid.UUID]:
        if existing.role_id == EXPANDED_ROLE_ID:
            if mapped.role_tracks is None:
                # Without the taxonomy a tracks-only row stays one: the title
                # check may have moved it out of a category, and moving it back
                # would alert everyone who chose that category.
                mapped = replace(mapped, role_id=existing.role_id)
        elif _same_title(existing.title, mapped.title):
            # A legacy category is decided once per title: deciding again, under
            # another setting or release, would alert everyone who chose the
            # new one about a posting already passed over.
            mapped = replace(mapped, role_id=existing.role_id)
        values = mapped.business_values()
        # A sighting with no text says nothing about the degree asked for, so
        # the one already read stands.
        if (
            mapped.career_level == NEW_GRAD_JUNIOR
            and not (mapped.requirements or mapped.description)
            and _same_title(existing.title, mapped.title)
            and (existing.student_eligibility or {}).get("exclusion_reason")
            and not (mapped.student_eligibility or {}).get("exclusion_reason")
        ):
            values["student_eligibility"] = existing.student_eligibility
        relabelled = mapped.newly_recognized and existing.career_level != mapped.career_level
        if observed_at < existing.last_seen_at:
            raise InvalidImportSource("observation_before_last_seen")
        # Lifecycle columns are only read with tracking on.
        if self.identity_shadow and existing.superseded_by_job_id is not None:
            # Hidden as another row's duplicate: the sighting is recorded, and
            # nothing reopens or rewrites it.
            existing.last_seen_at = observed_at
            existing.updated_at = observed_at
            return "unchanged", existing.id
        if _is_backstop_over_direct(existing, mapped):
            return self._observe_backstop_of_direct(db, existing, mapped, observed_at)
        stored_as_legacy = existing.role_id != EXPANDED_ROLE_ID
        if stored_as_legacy and mapped.role_id == EXPANDED_ROLE_ID:
            # The tracks never take a category away. As without them, a row the
            # legacy rules no longer place leaves the stored posting alone.
            return "unchanged", existing.id
        _keep_identity(existing, mapped, values)
        _keep_stated_location(existing, values)
        if not stored_as_legacy and mapped.role_id != EXPANDED_ROLE_ID:
            # Without the taxonomy this is the first time the posting could be
            # stored, so for legacy categories it is first seen now. For the
            # tracks it keeps the date it was stored.
            existing.legacy_first_seen_at = observed_at
            existing.legacy_first_seen_in_backfill = backfill
        if mapped.role_tracks is None and existing.title != values.get("title"):
            values["role_tracks"] = list(
                current_tracks(existing.role_tracks, values.get("title"))
            )

        # Whatever the alert date, a stored posting the wider wording gives a
        # new stage is not a new opening for the people who chose that stage.
        if relabelled and existing.recovery_history_at is None:
            existing.recovery_history_at = observed_at
        changed = any(getattr(existing, field) != value for field, value in values.items())
        was_open = existing.is_open
        for field, value in values.items():
            setattr(existing, field, value)
        if was_open and not mapped.is_open:
            if existing.closed_at is None:
                existing.closed_at = observed_at
        elif not was_open and mapped.is_open:
            existing.closed_at = None
        elif not mapped.is_open and existing.closed_at is None:
            existing.closed_at = observed_at
            changed = True
        existing.last_seen_at = observed_at
        existing.updated_at = observed_at
        return ("updated" if changed else "unchanged"), existing.id

    @staticmethod
    def _close_reported(
        db: Session,
        closures: Sequence[ReportedClosure],
        observed_at: datetime,
    ) -> list[uuid.UUID]:
        """Close taxonomy-only postings their source reports inactive.

        The mapper stores no such row while the taxonomy is off, or once the
        title stops naming a track. The address must match exactly, and so
        must the ID or the title (an opening with the same ID as another is
        stored under a suffixed one): closing cancels pending alerts for good.
        Legacy postings are not touched.
        """

        closed: list[uuid.UUID] = []
        for closure in closures:
            for existing in db.scalars(
                select(HostedJob)
                .where(
                    HostedJob.role_id == EXPANDED_ROLE_ID,
                    HostedJob.company_id == closure.company_id,
                    HostedJob.application_url == closure.application_url,
                    or_(
                        HostedJob.watcher_job_id == closure.watcher_job_id,
                        func.lower(HostedJob.title) == closure.title.lower(),
                    ),
                    HostedJob.is_open.is_(True),
                    HostedJob.last_seen_at <= observed_at,
                )
                .order_by(HostedJob.id)
                .with_for_update()
            ):
                existing.is_open = False
                existing.closed_at = observed_at
                # An older observation must not reopen it.
                existing.last_seen_at = observed_at
                existing.updated_at = observed_at
                closed.append(existing.id)
        return closed

    @staticmethod
    def _observe_backstop_of_direct(
        db: Session,
        existing: HostedJob,
        mapped: MappedJob,
        observed_at: datetime,
    ) -> tuple[str, uuid.UUID]:
        """Record a backstop sighting without touching direct-source content.

        Dedupe keeps the direct row whenever both are collected, so a backstop
        row arrives alone only when the direct source failed or no longer
        lists the posting. It confirms the posting is still listed, but it
        never rewrites or reopens a direct-source record. It closes one only
        when the listing explicitly reports the posting closed and is verified
        to be the same posting: the two may otherwise share only the legacy
        company/title/city ID, and closing cancels pending alerts for good.
        """

        changed = False
        if (
            existing.is_open
            and mapped.explicitly_closed
            and _verified_same_posting(db, existing, mapped)
        ):
            existing.is_open = False
            existing.closed_at = observed_at
            changed = True
        existing.last_seen_at = observed_at
        existing.updated_at = observed_at
        return ("updated" if changed else "unchanged"), existing.id

    def _record_failure(
        self,
        claim: _Claim,
        *,
        observed_at: datetime,
        jobs_received: int,
        jobs_skipped: int,
        failure_summary: str,
    ) -> None:
        with self.database.session_factory.begin() as db:
            run = db.scalar(
                select(HostedJobImportRun)
                .where(HostedJobImportRun.id == claim.run_id)
                .with_for_update()
            )
            attempt = db.scalar(
                select(HostedJobImportAttempt)
                .where(HostedJobImportAttempt.id == claim.attempt_id)
                .with_for_update()
            )
            if run is None or attempt is None:
                return
            run.status = "failed"
            run.completed_at = observed_at
            run.jobs_received = max(0, jobs_received)
            run.jobs_inserted = 0
            run.jobs_updated = 0
            run.jobs_unchanged = 0
            run.jobs_skipped = max(0, jobs_skipped)
            run.matches_created = 0
            run.failure_summary = failure_summary[:400]
            run.updated_at = observed_at
            attempt.status = "failed"
            attempt.completed_at = observed_at
            attempt.failure_summary = failure_summary[:400]


def _stated_age(mapped: MappedJob, today: date) -> int | None:
    """Days old by the source's word, for a posting with no date."""

    if mapped.posted_days_ago is not None:
        return mapped.posted_days_ago
    return None if mapped.listed_on is None else (today - mapped.listed_on).days


def _unproven_rows(
    db: Session,
    final_jobs: Sequence[Mapping[str, object]],
    mapped_jobs: Sequence[MappedJob],
    evidence: SourceEvidence | None,
    *,
    since: date,
    now: datetime,
) -> frozenset[int]:
    """Positions of undated, newly recognised postings that may be backlog.

    One is news only when its source says it is fresh, or when that source has
    been read whole since the alert date: a partial reading shows nothing about
    what it did not reach. Without recorded readings nothing is shown.
    """

    doubtful = [
        index
        for index, mapped in enumerate(mapped_jobs)
        if mapped.newly_recognized
        and mapped.posting_date is None
        and not (
            mapped.posted_days_ago is not None
            and mapped.posted_days_ago <= FRESH_FOR.days
        )
    ]
    if not doubtful or evidence is None:
        return frozenset(doubtful)
    attempted = frozenset(attempt.health_key for attempt in evidence.attempts)
    raw = {
        str(job.get("id") or "").strip(): job
        for job in final_jobs
        if isinstance(job, Mapping)
    }
    sources = {
        index: row_source_key(
            raw.get(mapped_jobs[index].watcher_job_id, {}), mapped_jobs[index], attempted
        )
        for index in doubtful
    }
    whole = read_whole(
        db, filter(None, sources.values()), since=since, before=now
    )
    return frozenset(index for index, source in sources.items() if source not in whole)


def _baseline_rows(
    db: Session,
    final_jobs: Sequence[Mapping[str, object]],
    mapped_jobs: Sequence[MappedJob],
    evidence: SourceEvidence | None,
    now: datetime,
) -> frozenset[int]:
    """Positions of the rows read from an employer board that is a baseline."""

    if evidence is None:
        return frozenset()
    sources = baseline_sources(db, evidence.attempts, now=now)
    if not sources:
        return frozenset()
    raw = {
        str(job.get("id") or "").strip(): job
        for job in final_jobs
        if isinstance(job, Mapping)
    }
    found = frozenset(
        index
        for index, mapped in enumerate(mapped_jobs)
        if row_source_key(raw.get(mapped.watcher_job_id, {}), mapped, sources)
        is not None
    )
    print(f"HOSTED-RECOVERY baseline_sources={len(sources)} rows={len(found)}")
    return found


def _acquire_import_lock(db: Session) -> None:
    """Take the import advisory lock as the transaction's first statements.

    Waits at most ``_IMPORT_LOCK_TIMEOUT``, then restores the session's lock
    timeout so the rest of the import behaves exactly as before.
    """

    previous = db.scalar(text("SELECT current_setting('lock_timeout')"))
    db.execute(
        text("SELECT set_config('lock_timeout', :value, true)"),
        {"value": _IMPORT_LOCK_TIMEOUT},
    )
    try:
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": IMPORT_LOCK_KEY},
        )
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            raise ImportLockUnavailable() from None
        raise
    db.execute(
        text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous}
    )


def _row_evidence(
    job: HostedJob | MappedJob, non_specific_urls: frozenset[str] = frozenset()
):
    return stored_evidence(
        company_id=job.company_id,
        company_name=job.company_name,
        title=job.title,
        location=job.location,
        application_url=job.application_url,
        source_metadata=job.source_metadata,
        non_specific_urls=non_specific_urls,
    )


def _same_title(stored: str, incoming: str) -> bool:
    return " ".join(stored.split()).casefold() == " ".join(incoming.split()).casefold()


def _keep_identity(
    existing: HostedJob, mapped: MappedJob, values: dict[str, object]
) -> None:
    """Never let a sighting that omits identity evidence erase what a row has.

    A later posting could no longer be told apart from this one. What a sighting
    states replaces what is stored; what it leaves out does not.
    """

    row, sighting = _row_evidence(existing), _row_evidence(mapped)
    # A link is replaced by a link to a posting, or else only if none was stored.
    if not values["application_url"] or (
        (row.url or row.linked) and not (sighting.url or sighting.linked)
    ):
        values["application_url"] = existing.application_url
    stored = existing.source_metadata
    if not isinstance(stored, Mapping):
        return
    incoming = dict(mapped.source_metadata)
    metadata = dict(incoming)
    if stored.get("source_type") == "direct" and stored.get("requisition_id"):
        number = metadata.get("requisition_id")
        if not number and metadata.get("adapter") in (None, stored.get("adapter")):
            # Another adapter is another numbering, not a sighting that lost one.
            # A source's number means nothing without what it is a number of.
            metadata.update(
                (name, stored[name])
                for name in (
                    "source_type",
                    "adapter",
                    "merged_adapters",
                    "requisition_id",
                    "source_scope",
                )
                if stored.get(name)
            )
        elif (
            source_number(number) == source_number(stored["requisition_id"])
            and metadata.get("source_type") == "direct"
            and metadata.get("adapter") == stored.get("adapter")
            and not metadata.get("source_scope")
        ):
            # The same number from the same adapter is the same numbering, however
            # it is now written: a sighting that no longer states its scope has
            # not changed it. The row keeps the number as it first had it.
            metadata["requisition_id"] = stored["requisition_id"]
            if stored.get("source_scope"):
                metadata["source_scope"] = stored["source_scope"]
    # What was restored takes the room that other places and pages would use.
    while not fits_source_metadata(metadata) and metadata.get("alternate_postings"):
        metadata["alternate_postings"] = list(metadata["alternate_postings"])[:-1]
        if not metadata["alternate_postings"]:
            del metadata["alternate_postings"]
    if not fits_source_metadata(metadata):
        metadata = dict(incoming)
    _keep_icims_copies(stored, str(values["application_url"] or ""), metadata)
    values["source_metadata"] = metadata


def _keep_stated_location(existing: HostedJob, values: dict[str, object]) -> None:
    """A sighting that only counts places does not replace places already named."""

    if location_unstated(values["location"]) and not location_unstated(existing.location):
        values["location"] = existing.location
        values["remote_status"] = values["remote_status"] or existing.remote_status


def _keep_icims_copies(
    stored: Mapping[str, object], application_url: str, metadata: dict[str, object]
) -> None:
    """Carry a merged copy's iCIMS number past a sighting that names none."""

    if icims_linked(application_url, metadata):
        return
    for item in stored.get("alternate_postings") or ():
        if not isinstance(item, Mapping) or not icims_posting(str(item.get("url") or "")):
            continue
        alternates = [*(metadata.get("alternate_postings") or ()), dict(item)]
        candidate = {**metadata, "alternate_postings": alternates}
        if fits_source_metadata(candidate):
            metadata["alternate_postings"] = alternates


def _is_backstop_over_direct(existing: HostedJob, mapped: MappedJob) -> bool:
    stored = existing.source_metadata if isinstance(existing.source_metadata, Mapping) else {}
    return (
        stored.get("source_type") == "direct"
        and mapped.source_metadata.get("source_type") == "backstop"
    )


def _verified_same_posting(db: Session, existing: HostedJob, mapped: MappedJob) -> bool:
    """Whether a backstop row provably names the stored job's posting.

    Only posting-specific evidence counts: equal source-scoped requisition
    identities parsed from both URLs, or the same posting-specific URL. Any
    missing, generic, conflicting, or shared URL leaves the identity unproven.
    """

    stored_url = existing.application_url or ""
    incoming_url = mapped.application_url or ""
    if not stored_url or not incoming_url:
        return False
    stored_requisition = stable_requisition_key({"source_url": stored_url})
    incoming_requisition = stable_requisition_key({"source_url": incoming_url})
    if stored_requisition and incoming_requisition:
        verified = stored_requisition == incoming_requisition
    else:
        stored_posting = posting_specific_url_key({"source_url": stored_url})
        verified = bool(stored_posting) and stored_posting == posting_specific_url_key(
            {"source_url": incoming_url}
        )
    if not verified:
        return False
    # A URL that another stored job also uses cannot single out this posting.
    shared = db.scalar(
        select(func.count())
        .select_from(HostedJob)
        .where(
            HostedJob.application_url == existing.application_url,
            HostedJob.id != existing.id,
        )
    )
    return not shared


def _validated_fingerprint(value: str) -> str:
    fingerprint = str(value or "").strip()
    if not _FINGERPRINT_RE.fullmatch(fingerprint):
        raise InvalidImportSource("invalid_source_fingerprint")
    return fingerprint


def _validated_source_identifier(value: str) -> str:
    identifier = str(value or "").strip()
    if (
        not identifier
        or len(identifier) > 200
        or _CONTROL_RE.search(identifier)
        or "/" in identifier
        or "\\" in identifier
        or re.match(r"^[A-Za-z]:", identifier)
    ):
        raise InvalidImportSource("invalid_source_identifier")
    return identifier


def _validated_source_type(value: str) -> str:
    source_type = str(value or "").strip()
    if not _SOURCE_TYPE_RE.fullmatch(source_type):
        raise InvalidImportSource("invalid_source_type")
    return source_type


def _observation_time(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise InvalidImportSource("invalid_observation_time")
    return value.astimezone(UTC)


def _result_from_run(run: HostedJobImportRun) -> JobImportResult:
    return JobImportResult(
        run_id=run.id,
        source_fingerprint=run.source_fingerprint,
        outcome="already_imported",
        counters=ImportCounters(
            jobs_received=run.jobs_received,
            jobs_inserted=run.jobs_inserted,
            jobs_updated=run.jobs_updated,
            jobs_unchanged=run.jobs_unchanged,
            jobs_skipped=run.jobs_skipped,
            matches_created=run.matches_created,
        ),
        skipped_reasons={},
    )


def _safe_length(value: object) -> int:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return len(value)
    return 0


def _failure_code(exc: Exception) -> str:
    if isinstance(exc, FinalJobsStructureError):
        return f"invalid_final_jobs:{exc.reason}"
    if isinstance(exc, JobImportError):
        return exc.code
    return "job_upsert_failed"
