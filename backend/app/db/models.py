from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    # Empty for OIDC-managed users (identity lives at the auth center, no local
    # password). Local email/password users always have a bcrypt hash here.
    password_hash: Mapped[str] = mapped_column(String(255), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # Stable cross-product subject from the auth center's id_token (OIDC `sub`).
    # NULL for local accounts; set when a user is provisioned/linked via OIDC.
    oidc_sub: Mapped[Optional[str]] = mapped_column(String(255), unique=True, index=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    # User-scoped LLM overrides (BYOK + per-user provider switching).
    # When set, these take precedence over the server-side .env values, so a
    # user can swap DeepSeek <-> Qwen <-> OpenAI without a redeploy.
    llm_api_key: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    llm_base_url: Mapped[Optional[str]] = mapped_column(String(512), default=None)
    llm_model: Mapped[Optional[str]] = mapped_column(String(120), default=None)


class Dataset(Base):
    __tablename__ = "datasets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    filename: Mapped[str] = mapped_column(String(512))
    storage_path: Mapped[str] = mapped_column(String(1024))
    file_format: Mapped[str] = mapped_column(String(32))  # csv, parquet, xlsx, json
    rows: Mapped[int] = mapped_column(Integer, default=0)
    columns: Mapped[int] = mapped_column(Integer, default=0)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    schema_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    # Derived-dataset lineage: a dataset produced by an algorithm step carries
    # kind="derived", its parent id, and the op that made it. Lets users inspect
    # every pipeline stage, branch from it, and compare (e.g. 原始 vs 去噪后).
    kind: Mapped[str] = mapped_column(String(16), default="source")  # source | derived
    derived_from: Mapped[Optional[int]] = mapped_column(
        ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True
    )
    lineage: Mapped[dict] = mapped_column(JSON, default=dict)  # {from, from_name, op:{slug,label,params}}
    # Auto-GC pin: a derived dataset is reclaimable by the garbage collector
    # unless the user has KEPT it (in place, without promoting to source — which
    # would lose its tree position). Source datasets and kept derived ones are
    # never swept. See services.datasets.gc_derived_datasets.
    kept: Mapped[bool] = mapped_column(Boolean, default=False)

    # ── provenance & retention (改进清单-3 · 第 3 步) ──
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)   # the run that produced it
    # Un-kept intermediates expire (default 20 days after creation). The user is
    # reminded 3 days ahead; deletion requires that reminder to have been seen
    # (notice_acked_at, per item) — or the 60-day backstop.
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    extended: Mapped[bool] = mapped_column(Boolean, default=False)       # user postponed → no 60-day backstop
    notice_acked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[str] = mapped_column(String(16), default="active")     # active | cleaned
    cleaned_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    clean_error: Mapped[str] = mapped_column(Text, default="")


class Algorithm(Base):
    """A callable tool — built-in, user-uploaded, or LLM-generated."""

    __tablename__ = "algorithms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    slug: Mapped[str] = mapped_column(String(120), index=True)  # e.g. "savgol_filter"
    name: Mapped[str] = mapped_column(String(255))
    category: Mapped[str] = mapped_column(String(64), index=True)  # e.g. "filter", "regression"
    description: Mapped[str] = mapped_column(Text, default="")

    source: Mapped[str] = mapped_column(String(32))  # "builtin" | "user" | "ai"
    language: Mapped[str] = mapped_column(String(32), default="python")
    code: Mapped[str] = mapped_column(Text, default="")  # for user / ai algorithms
    builtin_ref: Mapped[Optional[str]] = mapped_column(String(255), default=None)  # for builtin

    params_schema: Mapped[dict] = mapped_column(JSON, default=dict)  # JSON-Schema-ish
    returns: Mapped[str] = mapped_column(String(32), default="dataframe")

    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)  # passed test
    test_report: Mapped[dict] = mapped_column(JSON, default=dict)

    version: Mapped[int] = mapped_column(Integer, default=1)
    # Soft delete: the row and its version history stay (so past results remain
    # reproducible); the slug is renamed so slug lookups no longer find it.
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, default=None)
    original_slug: Mapped[Optional[str]] = mapped_column(String(120), nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class AlgorithmVersion(Base):
    """Immutable snapshot of a user / AI algorithm at one version. The live row in
    `algorithms` is always the CURRENT version (one row per owner+slug); every
    save appends a snapshot here so the editor can show / restore history."""

    __tablename__ = "algorithm_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    algorithm_id: Mapped[int] = mapped_column(
        ForeignKey("algorithms.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer)
    code: Mapped[str] = mapped_column(Text, default="")
    name: Mapped[str] = mapped_column(String(255), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(64), default="custom")
    params_schema: Mapped[dict] = mapped_column(JSON, default=dict)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    test_report: Mapped[dict] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Skill(Base):
    """A user-provided skill package (SKILL.md + optional scripts / references).

    Lifecycle: imported as `draft` with an AI-drafted description card →
    the user reviews / edits the card and confirms → `active` (its scripts are
    registered as sandboxed tools) → selectable in chat. `disabled` hides it.
    """

    __tablename__ = "skills"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    slug: Mapped[str] = mapped_column(String(120), index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")      # SKILL.md frontmatter description
    instructions: Mapped[str] = mapped_column(Text, default="")     # SKILL.md body
    # The reviewed description / configuration card (summary, when_to_use,
    # inputs, steps, outputs, cautions, tools). What the user confirms.
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    references: Mapped[list] = mapped_column(JSON, default=list)    # [{path, chars}]
    scripts: Mapped[list] = mapped_column(JSON, default=list)       # [{path, ok, errors, tool_slug}]
    files_dir: Mapped[str] = mapped_column(String(1024), default="")
    source_filename: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | active | disabled
    # Platform-provided skill (app/skills_builtin): seeded for every user, can be
    # disabled but not deleted, instructions follow the shipped package.
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class RunGroup(Base):
    """A batch of runs started by ONE user action: one chat turn, one flow run,
    one library execution. Shown as R-<seq_no>; its runs are R-<seq_no>.<seq>."""

    __tablename__ = "run_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    seq_no: Mapped[int] = mapped_column(Integer)                        # per-user, 1, 2, 3 …
    entry: Mapped[str] = mapped_column(String(16))                      # chat | library | flow
    target: Mapped[str] = mapped_column(String(16), default="algorithm")  # algorithm | flow
    conversation_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    template_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | ok | error | partial | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Run(Base):
    """One algorithm execution (改进清单-3 · D1). Kept ≥ 180 days as the
    provenance record even after its data is cleaned up."""

    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("run_groups.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=1)                # order inside the group
    # what ran — algorithm_id survives a (soft) delete; slug+version keep it readable
    algorithm_id: Mapped[Optional[int]] = mapped_column(ForeignKey("algorithms.id", ondelete="SET NULL"), nullable=True)
    algorithm_slug: Mapped[str] = mapped_column(String(120), default="")
    algorithm_source: Mapped[str] = mapped_column(String(16), default="builtin")
    algorithm_version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    app_version: Mapped[str] = mapped_column(String(32), default="")
    label: Mapped[str] = mapped_column(String(255), default="")
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    # what it ran on: {"kind": "dataset", "dataset_id": …} | {"kind": "run", "run_id": …}
    input_ref: Mapped[dict] = mapped_column(JSON, default=dict)
    dataset_id: Mapped[Optional[int]] = mapped_column(ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True)
    result_dataset_id: Mapped[Optional[int]] = mapped_column(ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True)
    artifact_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    output_role: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="ok")      # ok | error | cancelled
    error: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    result_summary: Mapped[dict] = mapped_column(JSON, default=dict)   # ≤ 20 preview rows
    data_cleaned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AppSetting(Base):
    """Admin-tunable key/value settings (e.g. retention days)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Artifact(Base):
    """A result file produced by running an algorithm (a parquet the UI can
    preview / chart / export). Files are only ever served BY ID through
    /api/artifacts/{id}/… after an owner check — never by a client-supplied
    path. `rel_path` is relative to the upload root (POSIX separators)."""

    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    rel_path: Mapped[str] = mapped_column(String(1024))
    kind: Mapped[str] = mapped_column(String(32), default="result")  # result
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    rows: Mapped[int] = mapped_column(Integer, default=0)
    dataset_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True
    )
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # active | cleaned  (cleaned = file removed, row kept for provenance)
    state: Mapped[str] = mapped_column(String(16), default="active")
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class FormatAdapter(Base):
    """An LLM-generated (or user-uploaded) parser for a file format the
    built-in pandas readers don't understand. Looked up by file extension
    on subsequent uploads so the user only has to teach RLab Cortex a format
    once."""

    __tablename__ = "format_adapters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    extension: Mapped[str] = mapped_column(String(32), index=True)  # ".ndax" (with dot, lowercase)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    code: Mapped[str] = mapped_column(Text)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    test_report: Mapped[dict] = mapped_column(JSON, default=dict)
    sample_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class FlowTemplate(Base):
    """A reusable multi-step pipeline — the ordered tool chain captured from a
    conversation's flow graph, replayable on new data. Bridges the chat
    orchestration and the manual run side."""

    __tablename__ = "flow_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    # steps: [{ "action": "run_tool", "slug": "...", "params": {...}, "label": "..." }, ...]
    # — the LINEAR execution order used by replay (derived from `graph` topo-sort
    # when edited on the free-form canvas).
    steps: Mapped[list] = mapped_column(JSON, default=list)
    # Free-form React-Flow layout: { nodes: [{id, slug, params, label, position}],
    # edges: [{source, target}] }. Purely for the visual canvas; replay still
    # uses `steps`. Empty for templates created before the canvas (the canvas
    # synthesizes a linear layout from `steps` in that case).
    graph: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255), default="New session")
    dataset_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("datasets.id", ondelete="SET NULL"), nullable=True
    )
    # Cross-turn pipeline state: maps str(source_dataset_id) -> {head_id,
    # head_name, steps}. The "head" is the latest derived dataset a prior turn
    # produced for that source; the next turn SEEDS its working copy from it so
    # a pipeline (去噪 → 检测 → 插值 …) keeps composing across messages instead of
    # resetting every turn. Cleared by /reset-pipeline.
    pipeline_state: Mapped[dict] = mapped_column(JSON, default=dict)
    # Where the conversation came from: "" (web) | "a2a" (another agent via A2A).
    source: Mapped[str] = mapped_column(String(16), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan", order_by="Message.id"
    )


class Feedback(Base):
    """An in-the-moment note dropped by a user while using the product — the
    seed of the knowledge flywheel. The whole point is to capture the THOUGHT
    together with the CONTEXT it happened in (which view / conversation /
    dataset / run the user was looking at), so a vague "this was wrong somewhere"
    becomes an actionable, replayable record.

    `kind` splits feedback into the three buckets that route to different fixes
    (don't pour them into one box — they go to different places):
      - "cannot"   能力缺口:想做但做不到      → 需要新工件
      - "wrong"    正确性:它做错了我得手动改  → 真值 / 纠正
      - "distrust" 信任:结果对但我不敢信      → 解释 / 验证 UX
      - "idea"     想法 / 其它

    `status` lets you triage later (new → triaged → done). When this fills up
    with real usage it grows into the 渊-style candidate→review→promote loop.
    """

    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="idea", index=True)
    text: Mapped[str] = mapped_column(Text, default="")

    # Context the note was dropped in. The ids are stored WITHOUT FK constraints
    # on purpose: a referenced conversation/dataset/run may later be deleted, but
    # the feedback (and the fact it pointed at id N) must survive regardless.
    view: Mapped[str] = mapped_column(String(32), default="")  # chat|datasets|algorithms|...
    conversation_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    dataset_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    context: Mapped[dict] = mapped_column(JSON, default=dict)  # url, ua, anything extra

    # An optional screenshot of exactly what the user was looking at — for "this
    # part, what does it mean?" the picture pins the referent far better than
    # words. Stored as a file under <upload>/feedback/; this holds its path.
    screenshot: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)

    status: Mapped[str] = mapped_column(String(16), default="new", index=True)  # new|triaged|done
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class MappingRule(Base):
    """Sedimented EXPERT JUDGMENT about what a column MEANS — the first carrier
    of the "judgment layer" of domain knowledge.

    A correction the expert makes ("this `U(V)` column is voltage") is promoted
    into one of these rules. Thereafter the system CONSULTS these rules at
    decision time (dataset profiling / column picking) and applies the expert's
    meaning automatically — so the next (non-expert) user gets it for free. That
    consult-before-decide step is the whole point: a rule that's stored but never
    read back changes nothing.

    `is_public` defaults True because inheritance across users IS the value:
    one expert correction → everyone benefits.
    """

    __tablename__ = "mapping_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)

    # What to match a column name against, and how.
    pattern: Mapped[str] = mapped_column(String(255), index=True)  # e.g. "U(V)"
    match_type: Mapped[str] = mapped_column(String(16), default="normalized")  # normalized|exact|contains|regex

    # The meaning to assign when it matches.
    role: Mapped[str] = mapped_column(String(64))                  # e.g. "voltage" (machine key)
    label: Mapped[str] = mapped_column(String(120), default="")    # e.g. "电压 Voltage" (display)
    note: Mapped[str] = mapped_column(Text, default="")

    # Provenance + sharing.
    source: Mapped[str] = mapped_column(String(16), default="manual")  # feedback|manual
    feedback_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user|assistant|tool|system
    content: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


# ── A2A (Agent2Agent) 对外访问 ──────────────────────────────────────────────
# 其他智能体通过 A2A 协议调用本智能体。钥匙绑定一个后台账号；任务和会话
# 一一记录，结束后仍可查询（见 pk/claude/A2A适配方案-1.md）。

class A2AKey(Base):
    """发给调用方智能体的访问钥匙。只存哈希，明文只在创建时显示一次。"""
    __tablename__ = "a2a_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    prefix: Mapped[str] = mapped_column(String(16))                 # 明文前几位，便于辨认
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class A2AContext(Base):
    """A2A contextId ↔ 会话。同一 contextId 的任务进同一个会话、排队执行。"""
    __tablename__ = "a2a_contexts"

    context_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class A2ATask(Base):
    """一次 A2A 任务 = 会话里的一轮。输入落库，服务重启后可自动重跑。"""
    __tablename__ = "a2a_tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    context_id: Mapped[str] = mapped_column(String(64), index=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    key_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # submitted | working | completed | failed | canceled | rejected
    state: Mapped[str] = mapped_column(String(16), default="submitted", index=True)
    status_text: Mapped[str] = mapped_column(Text, default="")
    protocol: Mapped[str] = mapped_column(String(8), default="1.0")   # 调用方用的协议版本
    base_url: Mapped[str] = mapped_column(String(512), default="")
    input: Mapped[dict] = mapped_column(JSON, default=dict)           # 问题、文件、数据集、技能
    artifacts: Mapped[list] = mapped_column(JSON, default=list)       # 结束时的交付物（A2A 1.0 格式）
    meta: Mapped[dict] = mapped_column(JSON, default=dict)            # partial / unfinished / 重跑说明
    user_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
