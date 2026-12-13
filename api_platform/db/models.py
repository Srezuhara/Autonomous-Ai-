"""
SQLAlchemy models for the platform database (Phase B1).

These mirror the DDL `api_platform/database.py` has executed since Phase 14,
column for column, including every column that arrived later through the
hand-rolled `ALTER TABLE ... except OperationalError` block. That block is the
thing this replaces: it could add a column but never rename, drop, backfill or
re-type one, and it left no record of what a given database had been through.

One deliberate departure from what the DDL *says*.
---------------------------------------------------
`created_at`, `completed_at` and `timestamp` are declared TIMESTAMP in the
original DDL, but every writer stores `datetime.isoformat()` — a string — and
every reader, every route and the API's JSON serialisation treat them as
strings. SQLite is dynamically typed, so that has always worked.

Declaring them `DateTime` here would make SQLAlchemy parse them back into
`datetime` objects, silently changing the type every consumer receives from
`str` to `datetime`. That is a behaviour change wearing the costume of a schema
definition, and the seam this phase is built on ("reimplement the bodies, change
no call sites") would be broken by it. They are `String`, and the ISO strings
round-trip byte for byte.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column, Float, ForeignKey, Integer, String, Text, Index, UniqueConstraint,
)
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()


class Project(Base):
    __tablename__ = "projects"

    build_id = Column(String, primary_key=True)
    prompt = Column(Text, nullable=False)
    app_name = Column(String)
    app_type = Column(String)
    complexity = Column(String)
    status = Column(String, nullable=False)
    debug_score = Column(String)
    review_score = Column(Float)
    test_score = Column(String)
    output_path = Column(String)
    # ISO-8601 strings — see the module docstring.
    created_at = Column(String, nullable=False)
    completed_at = Column(String)
    duration_seconds = Column(Float)

    # Phase 17
    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    total_tokens = Column(Integer, default=0)

    # Phase 21: why a build ended as done_with_context, and how far it got.
    completion_reason = Column(Text)
    progress_percent = Column(Float)

    # Phase 23: JSON {model: tokens}. The totals above cannot say which model's
    # daily quota a build spent, which is what the token ledger needs to rebuild
    # itself after a restart instead of estimating.
    tokens_by_model = Column(Text)

    # Whether the thing that was built actually works, and how we know.
    smoke_summary = Column(Text)
    # JSON list of VerificationOutcome dicts. A NOT_RUN entry here is the record
    # that a build went unverified, which used to be indistinguishable from one
    # that passed.
    verification = Column(Text)
    build_shape = Column(String)

    # Phase 28: who may see this build. NULL means a build that predates
    # accounts; only an admin sees those until `manage create-admin
    # --claim-legacy` assigns them.
    #
    # Deliberately NOT a database-level foreign key. SQLite cannot add a
    # constrained column to an existing table without rebuilding it, so the
    # live database (migrated by 0003) and a fresh one (built by create_all)
    # would end up with different schemas. Deleting a user deletes their
    # projects in code — `database.delete_user`.
    owner_id = Column(String(32))

    # ── Phase 31: this build is one VERSION of a lineage ──────────────────────
    #
    # A build that was never refined is version 1 of a lineage containing only
    # itself; `project_id` is never NULL for a build created after 0005, and is
    # backfilled for every build that predates it. Reading these as "NULL means
    # standalone" was rejected: a nullable lineage means every consumer has to
    # re-derive the same fallback, and one of them will get it wrong.
    #
    # `parent_build_id` is the version this one was refined FROM. The parent is
    # IMMUTABLE — a refine copies its output directory and never edits in
    # place — so this points at code that still exists on disk exactly as it
    # was verified.
    project_id      = Column(String(32))
    version         = Column(Integer)
    parent_build_id = Column(String)
    #: The change request that produced this version. NULL on a version 1.
    change_request  = Column(Text)
    #: 1 when the regression gate found a check that was VERIFIED on the parent
    #: and is not VERIFIED here. The version is KEPT — the report has to be able
    #: to show what broke — but the lineage's `current_build_id` stays on the
    #: parent, so "current" never points at a regression.
    regressed       = Column(Integer, nullable=False, default=0)
    #: Phase 27.1: the prompts this build was generated with (`default`,
    #: `streamlit`, `dash`, `react`; see tools/stack_profile.py). A refine
    #: and a remix carry their source's, so a lineage never changes stack
    #: halfway.
    stack_profile   = Column(String(16), nullable=False, default="default",
                             server_default="default")
    #: Phase 27.2: the pre-build label as JSON (what the idea looked like and
    #: whether it can be verified). NULL on builds made before it existed.
    preflight       = Column(Text)
    #: Phase 33: the size of the output directory, measured once when the build
    #: finishes, so the per-account disk quota is a SQL sum rather than a walk
    #: of every directory on the request path. NULL means NEVER MEASURED — a
    #: build from before this column, or one that never produced files — which
    #: is not the same as zero and is counted as unknown, not as empty.
    disk_bytes      = Column(BigInteger)

    files = relationship(
        "ProjectFile", back_populates="project",
        cascade="all, delete-orphan", passive_deletes=True,
    )
    progress = relationship(
        "BuildProgress", back_populates="project",
        cascade="all, delete-orphan", passive_deletes=True,
    )


class ProjectFile(Base):
    __tablename__ = "files"

    id = Column(Integer, primary_key=True, autoincrement=True)
    build_id = Column(
        String, ForeignKey("projects.build_id", ondelete="CASCADE"),
        nullable=False,
    )
    file_path = Column(Text, nullable=False)
    file_type = Column(String)

    project = relationship("Project", back_populates="files")


class BuildProgress(Base):
    __tablename__ = "build_progress"

    id = Column(Integer, primary_key=True, autoincrement=True)
    build_id = Column(
        String, ForeignKey("projects.build_id", ondelete="CASCADE"),
        nullable=False,
    )
    step = Column(Integer, nullable=False)
    step_name = Column(String, nullable=False)
    status = Column(String, nullable=False)
    timestamp = Column(String, nullable=False)
    data = Column(Text)

    project = relationship("Project", back_populates="progress")


class User(Base):
    """
    A person with an account (Phase 28).

    `token_version` is the revocation switch. Every token carries the value it
    was issued under, and a token whose number no longer matches is rejected —
    so a password reset or a logout invalidates every session at once, without
    a table of issued tokens.
    """
    __tablename__ = "users"

    id = Column(String(32), primary_key=True)          # uuid4().hex
    email = Column(String(320), nullable=False, unique=True)   # lower-cased
    password_hash = Column(String(100), nullable=False)
    role = Column(String(16), nullable=False, default="user")  # user | admin
    display_name = Column(String(80))
    email_verified_at = Column(String)                  # ISO string, NULL = not yet
    disabled = Column(Integer, nullable=False, default=0)
    token_version = Column(Integer, nullable=False, default=0)
    created_at = Column(String, nullable=False)

    codes = relationship(
        "AuthCode", back_populates="user",
        cascade="all, delete-orphan", passive_deletes=True,
    )
    groq_keys = relationship(
        "UserGroqKey", back_populates="user", order_by="UserGroqKey.position",
        cascade="all, delete-orphan", passive_deletes=True,
    )


class UserGroqKey(Base):
    """
    A user's own Groq keys (Phase 29; several per user since migration 0009),
    encrypted — never on the `users` row.

    `ciphertext` is Fernet under KEY_ENCRYPTION_SECRET. `key_id` is the key's
    fingerprint, which is what the ledger and the logs carry; `last4` is all
    the UI shows. `verified_at` is cleared when Groq later refuses the key,
    which sends the user back to the key gate once no key is left working.

    `position` is the fallback order: a build spends the lowest-positioned
    verified key, and moves to the next when Groq refuses that one or it is
    out of today's quota.
    """
    __tablename__ = "user_groq_keys"
    __table_args__ = (
        UniqueConstraint("user_id", "key_id", name="uq_user_groq_keys_user_key"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    position = Column(Integer, nullable=False, default=0)
    ciphertext = Column(Text, nullable=False)
    last4 = Column(String(4), nullable=False)
    key_id = Column(String(16), nullable=False)
    verified_at = Column(String)
    created_at = Column(String)
    updated_at = Column(String, nullable=False)

    user = relationship("User", back_populates="groq_keys")


class AuthCode(Base):
    """
    A six-digit code sent by email, to verify an address or reset a password.

    Only an HMAC of the code is stored, keyed with the server secret. A plain
    hash would not do: there are only a million six-digit codes, so anyone
    holding a copy of the database could reverse one instantly.
    """
    __tablename__ = "auth_codes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(
        String(32), ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
    )
    purpose = Column(String(32), nullable=False)   # verify_email | reset_password
    code_hash = Column(String(64), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)
    created_at = Column(String, nullable=False)
    expires_at = Column(String, nullable=False)
    consumed_at = Column(String)

    user = relationship("User", back_populates="codes")


class ProjectLineage(Base):
    """
    A project across its versions (Phase 31).

    A lineage is the thing a user calls "my project". Builds are its versions.
    It exists as its own row rather than as a `MAX(version)` query for two
    reasons:

    * **`current_build_id` is a decision, not a maximum.** When a refine
      regresses, the newest version is kept and the lineage keeps pointing at
      the parent. Deriving "current" from the highest version number would make
      the regression gate's whole outcome invisible to every reader.
    * Phase 32 hangs `visibility` and `published_at` on the lineage, not on a
      build. Publishing a project is not publishing one of its versions.

    `remixed_from` is the BUILD a Phase 32 remix copied, not the lineage: it
    names the exact version that was taken, and the source lineage is one
    lookup away. Set only by a Phase 32 remix; NULL for everything else.
    """

    __tablename__ = "project_lineages"

    id = Column(String(32), primary_key=True)
    #: NULL for a lineage whose builds predate accounts, matching
    #: `projects.owner_id` — see the note there about why this is not a real
    #: foreign key.
    owner_id = Column(String(32))
    #: The version a visitor should be shown, and the one a refine builds on.
    #: Never a `regressed` build.
    current_build_id = Column(String)
    #: Version 1. Kept so a lineage can still be identified after its current
    #: version is deleted.
    root_build_id = Column(String)
    remixed_from = Column(String)
    created_at = Column(String, nullable=False)
    updated_at = Column(String, nullable=False)

    # ── Phase 32: the public gallery ──────────────────────────────────────────
    #
    # `private` | `public`. A string rather than a boolean so "unlisted" can
    # arrive later without a migration that reinterprets existing rows.
    visibility = Column(String(16), nullable=False, default="private",
                        server_default="private")
    published_at = Column(String)
    #: The build the gallery SHOWS. Pinned at publish time and deliberately not
    #: `current_build_id`: a later refine — possibly regressed, possibly never
    #: verified — must not go public until the owner republishes it.
    published_build_id = Column(String)
    title = Column(String(120))
    description = Column(Text)
    #: 1 when the pinned build's own record verified at least one EXECUTING
    #: check and failed none. Computed once at publish, because the pinned
    #: build's record never changes afterwards, and the gallery's "verified"
    #: filter has to run in SQL to return an honest total.
    published_verified = Column(Integer, nullable=False, default=0,
                                server_default="0")


class GalleryReport(Base):
    """
    A visitor's report that a published project should not be public (Phase 32).

    `lineage_id` is not a database-level foreign key, for the same reason
    `owner_id` is not one: SQLite cannot add a constraint to an existing table
    without rebuilding it. `database.delete_user` and `delete_lineage` remove
    reports explicitly.
    """

    __tablename__ = "gallery_reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    lineage_id = Column(String(32), nullable=False)
    reporter_id = Column(String(32))
    reason = Column(String(500), nullable=False)
    created_at = Column(String, nullable=False)
    resolved_at = Column(String)


# `get_build_progress` and `get_project_files` both filter on build_id and are
# on the status path every poll hits. The original schema declared no index at
# all, so both were full scans over every row of every build.
Index("ix_files_build_id", ProjectFile.build_id)
Index("ix_build_progress_build_id", BuildProgress.build_id)

# The project list is always ordered by created_at DESC.
Index("ix_projects_created_at", Project.created_at)

# Phase 28: every user-facing project query filters on its owner.
Index("ix_projects_owner_id", Project.owner_id)
Index("ix_auth_codes_user_purpose", AuthCode.user_id, AuthCode.purpose)

# Phase 31: the version timeline is "every build in this lineage, in order",
# and `/projects/{id}` resolves a lineage on every project page.
Index("ix_projects_project_id", Project.project_id)
Index("ix_project_lineages_owner_id", ProjectLineage.owner_id)

# Phase 32: the gallery is "public lineages, newest published first".
Index("ix_project_lineages_visibility_published",
      ProjectLineage.visibility, ProjectLineage.published_at)
Index("ix_gallery_reports_lineage_id", GalleryReport.lineage_id)


#: Column names a caller may set through `update_project(**fields)`. The old
#: implementation interpolated caller-supplied keys straight into an UPDATE
#: statement; restricting to the mapped columns closes that off without
#: changing any legitimate call.
PROJECT_COLUMNS = frozenset(c.name for c in Project.__table__.columns)
