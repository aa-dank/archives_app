# archives_application/models.py

from archives_application import db, login_manager
from datetime import datetime
from flask_login import UserMixin
from pgvector.sqlalchemy import Vector
from sqlalchemy import Double, func, CheckConstraint, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID


@login_manager.user_loader
def load_user(user_id):
    return UserModel.query.get(int(user_id))


class UserModel(db.Model, UserMixin):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String, unique=True, nullable=False)
    first_name = db.Column(db.String)
    last_name = db.Column(db.String)
    roles = db.Column(db.String)
    password = db.Column(db.String(60))
    active = db.Column(db.Boolean, default=True, nullable=False)
    archived_files = db.relationship('ArchivedFileModel', backref='archivist', lazy=True)

    def __repr__(self):
        return f"User('{self.email}')"


class ArchivedFileModel(db.Model):
    __tablename__ = 'archived_files'
    id = db.Column(db.Integer, primary_key=True)
    file_id = db.Column(db.Integer, db.ForeignKey('files.id'))
    destination_path = db.Column(db.String, nullable=False)
    project_number = db.Column(db.String)
    document_date = db.Column(db.String)
    destination_directory = db.Column(db.String)
    file_code = db.Column(db.String)
    file_size = db.Column(db.Float, nullable=False)
    date_archived = db.Column(db.DateTime, nullable=False)
    archivist_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    notes = db.Column(db.String)
    filename = db.Column(db.String)

    def __repr__(self):
        return f"Archived File('{self.destination_path}', '{self.project_number}', '{self.file_size}')"


class ServerChangeModel(db.Model):
    __tablename__ = 'server_changes'
    id = db.Column(db.Integer, primary_key=True)
    old_path = db.Column(db.String)
    new_path = db.Column(db.String)
    change_type = db.Column(db.String, nullable=False)
    files_effected = db.Column(db.Integer)
    data_effected = db.Column(db.Numeric)
    date = db.Column(db.DateTime, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)

    def __repr__(self):
        return f"Server Change('{self.change_type}', '{self.old_path}', '{self.new_path}')"


class TimekeeperEventModel(db.Model):
    __tablename__ = 'timekeeper'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    datetime = db.Column(db.DateTime, nullable=False)
    clock_in_event = db.Column(db.Boolean, default=False, nullable=False)
    journal = db.Column(db.Text)

    def __repr__(self):
        return f"Timekeeper event: ('{self.change_type}', '{self.old_path}', '{self.new_path}')"


class FileModel(db.Model):
    __tablename__ = "files"
    __table_args__ = (
        db.Index("ix_files_size_lower_extension", "size", text("lower(extension)")),
    )
    id = db.Column(db.Integer, primary_key=True)
    hash = db.Column(db.String, unique=True, index=True, nullable=False)
    size = db.Column(db.BigInteger, nullable=False)
    extension = db.Column(db.String)
    content_restricted_at = db.Column(
        db.DateTime(timezone=True),
        nullable=True,
        comment=(
            "Time the active content restriction was applied. "
            "NULL means no active restriction is recorded."
        ),
    )
    restriction_reason = db.Column(
        db.Text,
        nullable=True,
        comment=(
            "Optional reason for the content restriction. "
            "Record a category or rationale without sensitive values."
        ),
    )
    content = db.relationship(
        "FileContentModel",
        back_populates="file",
        uselist=False,
        passive_deletes=True,   # let postgres on-delete-cascade do its job
        cascade="all, delete-orphan",  # optional but sane
    )
    content_failure = db.relationship(
        "FileContentFailureModel",
        back_populates="file",
        uselist=False,
        passive_deletes=True,
        cascade="all, delete-orphan",
    )
    date_mentions = db.relationship(
        "FileDateMentionModel",
        back_populates="file",
        passive_deletes=True,
        cascade="all, delete-orphan",
    )

    def cleanup_if_unlocated(self):
        """Clean one unlocated identity, retaining active suppression; never commit.

        The caller owns this transaction. App jobs run through a single worker;
        coordination with concurrent external writers is outside this policy.
        Explicit child deletes support historical constraints without cascades.
        """
        outcome = {"file_removed": False, "restricted_file_retained": False}
        # Refresh a previously loaded identity so a completed SQL flag change
        # is respected; pending changes in this session autoflush first.
        current = FileModel.query.filter_by(id=self.id).populate_existing().first()
        if current is None:
            return outcome
        if db.session.query(FileLocationModel.id).filter_by(file_id=current.id).first() is not None:
            return outcome
        # Chunks reference content; delete them first even without DB cascades.
        for model in (FileContentFtsChunkModel, FileDateMentionModel,
                      FileContentFailureModel, FileContentModel):
            model.query.filter_by(file_hash=current.hash).delete(synchronize_session="fetch")
        if current.content_restricted_at is not None:
            outcome["restricted_file_retained"] = True
        else:
            ArchivedFileModel.query.filter_by(file_id=current.id).update({"file_id": None})
            # Bulk deletion avoids ORM loading source text/embeddings to cascade.
            FileModel.query.filter_by(id=current.id).delete(synchronize_session="fetch")
            outcome["file_removed"] = True
        return outcome

    def __repr__(self):
        return f"file: {self.id}, {self.hash}, {self.size}, {self.extension}"


class FileLocationModel(db.Model):

    __tablename__ = "file_locations"
    __table_args__ = (
        db.Index(
            "uq_file_locations_path_ci",
            text("lower(file_server_directories)"),
            text("lower(filename)"),
            unique=True,
            postgresql_using="btree",
        ),
        db.Index(
            "ix_file_locations_file_id",
            "file_id",
            unique=False,
            postgresql_using="btree",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    file_id = db.Column(db.Integer, db.ForeignKey('files.id'), nullable=False)
    file = db.relationship('FileModel', backref=db.backref('locations', lazy=True))
    file_server_directories = db.Column("file_server_directories", db.String)
    filename = db.Column("filename", db.String)
    existence_confirmed = db.Column("existence_confirmed", db.DateTime)
    hash_confirmed = db.Column("hash_confirmed", db.DateTime)

    def remove_from_db(self):
        """Remove this location and clean its parent atomically, without commit.

        Repeated removal is a no-op. Flush the removal before checking whether
        the parent still has any indexed copies.
        """
        outcome = {"location_removed": False, "file_removed": False,
                   "restricted_file_retained": False}
        location_id = self.id
        current = FileLocationModel.query.filter_by(id=location_id).populate_existing().first()
        if current is None:
            return outcome
        parent = db.session.get(FileModel, current.file_id)
        db.session.delete(current)
        db.session.flush()
        outcome["location_removed"] = True
        if parent is not None:
            outcome.update(parent.cleanup_if_unlocated())
        return outcome

    def __repr__(self):
        return f"File Location: {self.id}, {self.file_id}, {self.file_server_directories}, {self.filename}, {self.existence_confirmed}, {self.hash_confirmed}"
    
class WorkerTaskModel(db.Model):
    __tablename__ = 'worker_tasks'
    
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.String(255), nullable=False)
    time_enqueued = db.Column(db.DateTime, nullable=False)
    time_started = db.Column(db.DateTime)
    time_updated = db.Column(db.DateTime)
    time_completed = db.Column(db.DateTime)
    origin = db.Column(db.String(255), nullable=False)
    function_name = db.Column(db.String(255))
    status = db.Column(db.String)
    status_details = db.Column(db.JSON)

    def __repr__(self):
        return f"Enqueued Task: {self.id}, {self.task_id}, {self.time_enqueued}, {self.origin}, {self.function_name}, {self.time_completed}, {self.status}, {self.status_details}"


class ArchiveSearchRunModel(db.Model):
    """Persisted execution metadata for a single archives search."""

    __tablename__ = "archive_search_runs"

    id = db.Column(db.BigInteger, primary_key=True)
    search_timestamp = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    duration_ms = db.Column(db.BigInteger)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
    )
    query_text = db.Column(db.Text, nullable=False)
    search_mode = db.Column(db.String(32), nullable=False)
    requested_scope_type = db.Column(db.String(20), nullable=False)
    requested_scope_value = db.Column(db.Text)
    extension_filters = db.Column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    status = db.Column(
        db.String(20),
        nullable=False,
        default="incomplete",
        server_default=text("'incomplete'::character varying"),
    )
    request_source = db.Column(
        db.String(32),
        nullable=False,
        server_default=text("'web'::character varying"),
    )
    returned_result_count = db.Column(db.Integer)
    coverage_summary = db.Column(JSONB)
    application_version = db.Column(db.String(50), nullable=False)

    user = db.relationship("UserModel")

    __table_args__ = (
        CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="ck_archive_search_runs_duration_nonnegative",
        ),
        CheckConstraint(
            "returned_result_count IS NULL OR returned_result_count >= 0",
            name="ck_archive_search_runs_result_count_nonnegative",
        ),
        CheckConstraint(
            "search_mode IN ('combined', 'filename_only', 'filepath', 'content')",
            name="ck_archive_search_runs_search_mode",
        ),
        CheckConstraint(
            "requested_scope_type IN ('all', 'location', 'project', 'caan')",
            name="ck_archive_search_runs_scope_type",
        ),
        CheckConstraint(
            "status IN ('successful', 'failed', 'incomplete')",
            name="ck_archive_search_runs_status",
        ),
        CheckConstraint(
            "jsonb_typeof(extension_filters) = 'array'",
            name="ck_archive_search_runs_extension_filters_json",
        ),
        CheckConstraint(
            "coverage_summary IS NULL OR jsonb_typeof(coverage_summary) = 'object'",
            name="ck_archive_search_runs_coverage_summary_json",
        ),
        db.Index(
            "ix_archive_search_runs_timestamp",
            search_timestamp.desc(),
        ),
        db.Index(
            "ix_archive_search_runs_user_timestamp",
            user_id,
            search_timestamp.desc(),
        ),
        db.Index(
            "ix_archive_search_runs_status_timestamp",
            status,
            search_timestamp.desc(),
        ),
    )

    def __repr__(self):
        return (
            f"Archive Search Run: {self.id}, {self.search_timestamp}, "
            f"{self.search_mode}, {self.status}"
        )


class ProjectCaanModel(db.Model):
    __tablename__ = 'project_caans'
    __table_args__ = (
        db.Index(
            "ix_project_caans_caan_id_project_id",
            "caan_id",
            "project_id",
            unique=False,
            postgresql_using="btree",
        ),
    )
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), primary_key=True)
    caan_id = db.Column(db.Integer, db.ForeignKey('caans.id'), primary_key=True)
    project = db.relationship('ProjectModel', back_populates='project_caans', overlaps="caans,project_caans,projects")
    caan = db.relationship('CAANModel', back_populates='project_caans', overlaps="caans,project_caans,projects")


class ProjectModel(db.Model):
    __tablename__ = "projects"
    __table_args__ = (
        db.Index(
            "ix_projects_number_normalized",
            text("lower(btrim(number))"),
            unique=False,
            postgresql_using="btree",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String, nullable=False)
    name = db.Column(db.String, nullable=False)
    file_server_location = db.Column(db.String)
    drawings = db.Column(db.Boolean)
    fmp_id_primary = db.Column(db.Integer, unique=True)
    closed = db.Column(db.Boolean)
    campus_client = db.Column(db.String)
    notes = db.Column(db.Text)
    inspector_fmp_id = db.Column(db.Integer)
    inspector_name = db.Column(db.String)
    project_manager_fmp_id = db.Column(db.Integer)
    project_manager_name = db.Column(db.String)
    last_synced_at = db.Column(db.DateTime(timezone=True))
    caans = db.relationship('CAANModel', secondary=ProjectCaanModel.__table__, back_populates='projects', overlaps="project_caans,project,caan")
    contracts = db.relationship('ContractModel', backref='project', lazy=True)
    project_caans = db.relationship('ProjectCaanModel', back_populates='project', overlaps="caans,projects")

    def __repr__(self):
        return f"project: {self.id}, {self.number}, {self.name}, {self.file_server_location}, {self.drawings}"
    

class CAANModel(db.Model):
    __tablename__ = "caans"
    __table_args__ = (
        CheckConstraint(
            "(latitude IS NULL) = (longitude IS NULL)",
            name="ck_caans_coordinates_both_or_neither",
        ),
        CheckConstraint(
            "latitude BETWEEN -90 AND 90",
            name="ck_caans_latitude_range",
        ),
        CheckConstraint(
            "longitude BETWEEN -180 AND 180",
            name="ck_caans_longitude_range",
        ),
    )
    id = db.Column(db.Integer, primary_key=True)
    caan = db.Column(db.String, nullable=False, unique=True)
    name = db.Column(db.String)
    description = db.Column(db.String)
    fmp_id_primary = db.Column(PGUUID(as_uuid=True), unique=True)
    latitude = db.Column(Double)
    longitude = db.Column(Double)
    address_street = db.Column(db.String)
    address_city = db.Column(db.String)
    address_zip = db.Column(db.String)
    area = db.Column(db.String)
    last_synced_at = db.Column(db.DateTime(timezone=True))
    projects = db.relationship('ProjectModel', secondary=ProjectCaanModel.__table__, back_populates='caans', overlaps="project_caans,project,caan")
    project_caans = db.relationship('ProjectCaanModel', back_populates='caan', overlaps="caans,projects")
    
    def __repr__(self):
        return f"caan: {self.id}, {self.caan}, {self.name}, {self.description}"

class FileContentModel(db.Model):
    __tablename__ = 'file_contents'
    __table_args__ = (
        db.Index('ix_file_contents_minilm_emb', 'minilm_emb', postgresql_using='ivfflat',
                 postgresql_ops={'minilm_emb': 'vector_cosine_ops'}, postgresql_with={'lists': 100}),
        CheckConstraint(
            "jsonb_typeof(source_metadata) = 'object'",
            name='ck_file_contents_source_metadata_object',
        ),
    )
    file_hash = db.Column(db.String,
                          db.ForeignKey("files.hash", ondelete="CASCADE"),
                          primary_key=True)
    file = db.relationship("FileModel", back_populates="content", uselist=False)
    fts_chunks = db.relationship(
        "FileContentFtsChunkModel",
        back_populates="file_content",
        passive_deletes=True,
        cascade="all, delete-orphan",
    )
    source_text = db.Column(db.Text)
    minilm_model = db.Column(db.Text, default='all-minilm-l6-v2')
    minilm_emb = db.Column(Vector(384))
    updated_at = db.Column(db.DateTime(timezone=True), server_default=func.now())
    text_length = db.Column(db.Integer)
    source_metadata = db.Column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )

    def __repr__(self):
        return f"FileContent: {self.file_hash}, text_length={self.text_length}, updated_at={self.updated_at}"


class FileContentFtsChunkModel(db.Model):
    __tablename__ = "file_content_fts_chunks"
    __table_args__ = (
        UniqueConstraint(
            "file_hash",
            "chunk_index",
            "chunked_at",
            name="uq_file_content_fts_chunks_file_hash_chunk_index",
        ),
        CheckConstraint(
            "length(chunk_text) > 0",
            name="ck_file_content_fts_chunks_nonempty",
        ),
    )

    id = db.Column(db.BigInteger, primary_key=True)
    file_hash = db.Column(
        db.String,
        db.ForeignKey("file_contents.file_hash", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index = db.Column(db.Integer, nullable=False)
    chunk_text = db.Column(db.Text, nullable=False)
    chunked_at = db.Column(db.DateTime(timezone=True), nullable=False)

    file_content = db.relationship("FileContentModel", back_populates="fts_chunks")


class FileContentFailureModel(db.Model):
    __tablename__ = 'file_content_failures'
    __table_args__ = (
        CheckConstraint("stage in ('extract', 'embed')", name='file_content_failures_stage_check'),
        CheckConstraint(
            "jsonb_typeof(source_metadata) = 'object'",
            name='ck_file_content_failures_source_metadata_object',
        ),
    )

    file_hash = db.Column(
        db.String,
        db.ForeignKey("files.hash", ondelete="CASCADE"),
        primary_key=True,
    )
    file = db.relationship("FileModel", back_populates="content_failure", uselist=False)
    stage = db.Column(db.String, nullable=False)
    error = db.Column(db.Text)
    attempts = db.Column(db.Integer, nullable=False, server_default="1")
    last_failed_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=func.now())
    source_metadata = db.Column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
    )


class FileDateMentionModel(db.Model):
    __tablename__ = 'file_date_mentions'

    file_hash = db.Column(
        db.String,
        db.ForeignKey("files.hash", ondelete="CASCADE"),
        primary_key=True,
    )
    mention_date = db.Column(db.Date, nullable=False, primary_key=True)
    granularity = db.Column(db.Text, nullable=False, primary_key=True, default='day')
    mentions_count = db.Column(db.Integer, nullable=False, server_default="1")
    extractor = db.Column(db.Text)
    extracted_at = db.Column(db.DateTime(timezone=True), nullable=False, server_default=func.now())

    file = db.relationship("FileModel", back_populates="date_mentions")

    __table_args__ = (
        db.Index('ix_fdm_date', 'mention_date'),
        db.Index('ix_fdm_date_gran', 'mention_date', 'granularity'),
        db.Index('ix_fdm_file', 'file_hash'),
    )

    def __repr__(self):
        return f"FileDateMention: {self.file_hash}, {self.mention_date}, granularity={self.granularity}, count={self.mentions_count}"


class ContractModel(db.Model):
    __tablename__ = 'contracts'

    id = db.Column(db.Integer, primary_key=True)
    fmp_id_primary = db.Column(db.Integer, unique=True)
    contract_number = db.Column(db.String)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'))
    # Dates
    contract_date = db.Column(db.Date)
    ntp_start_date = db.Column(db.Date)
    beneficial_occupancy_date = db.Column(db.Date)
    substantial_completion_date = db.Column(db.Date)
    certificate_of_occupancy_date = db.Column(db.Date)
    noc_completion_date = db.Column(db.Date)
    noc_recorded_date = db.Column(db.Date)
    termination_date = db.Column(db.Date)
    bid_date = db.Column(db.Date)
    change_order_revised_expected_end = db.Column(db.Date)
    # Financial
    cost_estimate = db.Column(db.Numeric(14, 2))
    original_contract_cost = db.Column(db.Numeric(14, 2))
    change_order_total = db.Column(db.Numeric(14, 2))
    change_order_revised_cost = db.Column(db.Numeric(14, 2))
    account_number = db.Column(db.String)
    funding_number = db.Column(db.String)
    # Duration (days)
    original_project_duration = db.Column(db.Integer)
    change_order_time_total = db.Column(db.Integer)
    change_order_revised_duration = db.Column(db.Integer)
    # Parties & description
    contractor_org_name = db.Column(db.String)
    executive_design_org_name = db.Column(db.String)
    scope_description = db.Column(db.Text)
    # Sync metadata
    last_synced_at = db.Column(db.DateTime(timezone=True), server_default=func.now())

    def __repr__(self):
        return f"Contract: {self.id}, project_id={self.project_id}, contractor={self.contractor_org_name}"
