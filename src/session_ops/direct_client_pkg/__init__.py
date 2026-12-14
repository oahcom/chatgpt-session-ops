"""Composable ChatGPT direct-client implementation package."""

from __future__ import annotations
from . import common as _common
from .common import *  # noqa: F401,F403
from .lifecycle_runtime import LifecycleRuntimeMixin
from .database_schema import DatabaseSchemaMixin
from .account_health_rotation import AccountHealthRotationMixin
from .job_queue_recovery import JobQueueRecoveryMixin
from .work_item_intents_evidence import WorkItemIntentsEvidenceMixin
from .job_execution import JobExecutionMixin
from .work_item_submit import WorkItemSubmitMixin
from .session_create_reconciliation import SessionCreateReconciliationMixin
from .harvest_pacing_executor import HarvestPacingExecutorMixin
from .reconciliation_engine import ReconciliationEngineMixin
from .harvest_worker_recovery import HarvestWorkerRecoveryMixin
from .harvest_memory import HarvestMemoryMixin
from .operation_runner import OperationRunnerMixin
from .gemini_execution import GeminiExecutionMixin
from .job_queries_wait import JobQueriesWaitMixin
from .snapshot_sessions import SnapshotSessionsMixin


class ChatGPTDirectClient(
    SnapshotSessionsMixin,
    JobQueriesWaitMixin,
    GeminiExecutionMixin,
    OperationRunnerMixin,
    HarvestMemoryMixin,
    HarvestWorkerRecoveryMixin,
    ReconciliationEngineMixin,
    HarvestPacingExecutorMixin,
    SessionCreateReconciliationMixin,
    WorkItemSubmitMixin,
    JobExecutionMixin,
    WorkItemIntentsEvidenceMixin,
    JobQueueRecoveryMixin,
    AccountHealthRotationMixin,
    DatabaseSchemaMixin,
    LifecycleRuntimeMixin,
):
    """Compatibility class assembled from the domain mixins."""
    pass

_common.ChatGPTDirectClient = ChatGPTDirectClient

__all__ = ['ChatGPTDirectClient', 'fcntl', 'hashlib', 'importlib', 'json', 'logging', 'math', 'os', 'random', 're', 'sqlite3', 'stat', 'sys', 'threading', 'weakref', 'time', 'uuid', 'nullcontext', 'ThreadPoolExecutor', 'datetime', 'timedelta', 'timezone', 'Path', 'Any', 'prepare_private_sqlite_path', 'secure_sqlite_artifacts', 'AccountReconcileLease', 'ensure_reconciliation_schema', 'reconcile_max_age_seconds', 'reconcile_max_attempts', '_LOGGER', 'CHATGPT_CREATE_RECONCILE_TRANSIENT_MAX_ATTEMPTS', 'CHATGPT_AUTH_RECOVERY_SCAN_INTERVAL_SECONDS', 'CHATGPT_AUTH_RECOVERY_PROBE_COOLDOWN_SECONDS', 'CHATGPT_AUTH_RECOVERY_PROBE_TIMEOUT_SECONDS', 'VALID_EXECUTION_MODES', 'CHATGPT_WORKER_QUEUED_POLL_INTERVAL_SECONDS', 'CHATGPT_WORKER_HEARTBEAT_INTERVAL_SECONDS', 'CHATGPT_WORKER_HEARTBEAT_STALE_SECONDS', 'CHATGPT_WORKER_HEARTBEAT_MAX_FUTURE_SKEW_SECONDS', 'CHATGPT_SNAPSHOT_SCHEMA_VERSION', 'CHATGPT_SNAPSHOT_MAX_BYTES', 'CHATGPT_SNAPSHOT_REFRESH_LEASE_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_DEFAULT_TIMEOUT_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_POLL_INTERVAL_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_POLL_MAX_INTERVAL_SECONDS', 'CHATGPT_SNAPSHOT_REFRESH_HEARTBEAT_CHECK_INTERVAL_SECONDS', 'CHATGPT_SNAPSHOT_TTL_DAYS', 'CHATGPT_SNAPSHOT_MAX_TOTAL_BYTES', 'CHATGPT_SNAPSHOT_EVICT_INTERVAL_SECONDS', 'CHATGPT_STALL_QUEUED_THRESHOLD_SECONDS', 'CHATGPT_STALL_RUNNING_THRESHOLD_SECONDS', 'SESSION_READ_CONTENT_BUDGET_BYTES', 'PER_MESSAGE_METADATA_OVERHEAD_BYTES', '_message_metadata_budget_bytes', '_utf8_prefix_by_budget', 'SessionOpsError', '_AccountSubmitLock', '_require_secure_runtime_directory_support', '_open_private_runtime_directory', '_PROCESS_CLI_OWNER_LOCK', '_ACTIVE_DIRECT_CLIENTS', '_CLI_GLOBAL_STATE_LOCK', '_release_process_lock_files', '_finalize_process_cli_owner', '_ClosingSQLiteConnection', 'logger', 'CHATGPT_READ_HTTP_TIMEOUT_SECONDS', '_DEFAULT_ACCOUNT_HEALTH', 'MAX_PROMPT_CHARS', '_prepend_turn1_baseline', '_now']
