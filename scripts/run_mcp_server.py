"""Production entry point for the Session Ops MCP service.

The MCP SDK is imported only inside build_mcp_server(), preserving the
repository's SDK isolation boundary.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import re
import shutil
import stat
import sys
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import uvicorn

from src.session_ops.authority import (
    PRINCIPAL_ID_RE,
    NotAuthorized,
    Principal,
    PrincipalRecord,
    SecureWorkItemStore,
    authorize_event_resources,
    StaticPrincipalDirectory,
)
from src.session_ops.mcp_auth import JWTVerifier
from src.session_ops.mcp_server import MCPToolService, build_mcp_server
from src.session_ops.scopes import SUPPORTED_SCOPES
from src.session_ops.chatgpt_direct_client import ChatGPTDirectClient
from src.session_ops.mcp_events import MCPEventsStore
from src.session_ops.github_webhook_ingress import GitHubWebhookIngress
from src.session_ops.mcp_event_dispatcher import MCPEventDispatcher
from src.session_ops.terminal_predicate import (
    ExecutionReconcileSweeper,
    ExecutionUnknownReconciler,
)
from src.session_ops.event_consumer import DEFAULT_CONSUMER_ID

from src.session_ops import server_config as _server_config
from src.session_ops import deployment_asgi as _deployment_asgi


def _reexport(_target, _modules, _skip):
    for _mod in _modules:
        for _name, _value in list(vars(_mod).items()):
            if _name.startswith('__') or _name in _skip:
                continue
            _target[_name] = _value

_reexport(globals(), (_server_config, _deployment_asgi,), {'_deployment_asgi', '_server_config'})
del _reexport

def _cleanup_event_consumer_prompt_paths(client, conn, prompt_paths: list[str]) -> None:
    """Delete only unreferenced prompt files created by a rolled-back admission."""
    for prompt_path in prompt_paths:
        referenced = conn.execute(
            "SELECT 1 FROM chatgpt_jobs WHERE prompt_path=? LIMIT 1",
            (prompt_path,),
        ).fetchone()
        if referenced is None and not client._cleanup_prompt_file(prompt_path):
            raise OSError("secure prompt cleanup failed")


def _rollback_event_consumer_prompt_paths(client, prompt_paths: list[str]) -> None:
    """Run rollback cleanup with a short DB reference check under the client lock."""
    if not prompt_paths:
        return
    with client._db_lock, client._connect() as conn:
        _cleanup_event_consumer_prompt_paths(client, conn, prompt_paths)


def create_application(
    config: dict[str, Any],
    *,
    session_ops: Any = None,
) -> Any:
    """Initialize the canonical DB, direct ChatGPT client, and optional Events."""
    role = load_service_role(config.get("role"))
    if role == "worker":
        raise RuntimeError(
            "create_application cannot be called with role='worker'; use run_worker()"
        )
    database_value = str(config["database_path"])
    events_key_file = os.environ.get(EVENTS_KEY_FILE_ENV, "").strip()
    events_db_path = os.environ.get(EVENTS_DB_ENV, "").strip()
    if events_db_path and not events_key_file:
        raise RuntimeError(EVENTS_DB_ENV + " requires " + EVENTS_KEY_FILE_ENV)
    if database_value == ":memory:" and events_key_file:
        raise RuntimeError("MCP Events requires a file-backed WorkItem database")
    database_path = (
        Path(database_value)
        if database_value == ":memory:"
        else Path(os.path.abspath(os.path.expanduser(database_value)))
    )
    if events_db_path and not Path(events_db_path).is_absolute():
        raise RuntimeError(EVENTS_DB_ENV + " must be an absolute path")

    events_store = None
    github_webhook_ingress = None
    if events_key_file:
        encryption_key = _load_events_encryption_key(events_key_file)
        if (
            events_db_path
            and Path(os.path.abspath(os.path.expanduser(events_db_path)))
            != database_path
        ):
            raise RuntimeError(
                EVENTS_DB_ENV
                + " must use the WorkItem database for atomic completion events"
            )
        if role == "gateway":
            events_store = MCPEventsStore(
                str(database_path),
                encryption_key=encryption_key,
                recover_inflight=False,
            )
        else:
            events_store = MCPEventsStore(
                str(database_path),
                encryption_key=encryption_key,
            )

    secret_file = (
        config.get("github_webhook_secret_file")
        or os.environ.get("SO_MCP_GITHUB_WEBHOOK_SECRET_FILE")
    )
    if secret_file:
        if events_store is None:
            raise RuntimeError(
                "SO_MCP_GITHUB_WEBHOOK_SECRET_FILE requires SO_MCP_EVENTS_KEY_FILE"
            )
        secret = _load_github_webhook_secret(str(secret_file))
        github_webhook_ingress = GitHubWebhookIngress(events_store, secret)

    store = SecureWorkItemStore(
        database_path,
        principal_directory=config.get("principal_directory"),
        completion_event_publisher=(
            events_store.publish_work_item_terminal_in_transaction
            if events_store is not None
            else None
        ),
        completion_event_notifier=(
            events_store.notify_dispatcher if events_store is not None else None
        ),
    )
    store.initialize()

    verifier = JWTVerifier(
        issuer=config["issuer"],
        audience=config["audience"],
        realm_namespace=config["realm_namespace"],
        tenant_claim=config["tenant_claim"],
        discovery_url=config["discovery_url"],
    )

    if session_ops is None:
        session_ops = ChatGPTDirectClient.from_env(
            store.database_path,
            events_store=events_store,
            execution_mode=role,
        )
    logging.getLogger("so-mcp").info(
        "ChatGPT session engine: in-process repository adapter"
    )

    service = MCPToolService(
        store,
        memory_adapter=config.get("memory_adapter_command"),
        session_ops=session_ops,
        events_store=events_store,
    )

    background_tasks: list[Any] = []
    if isinstance(session_ops, ChatGPTDirectClient):
        background_tasks.append(session_ops)

    readiness_snapshot = None
    reconciler = None
    reconcile_sweeper = None

    if role == "all":
        reconciler = ExecutionUnknownReconciler(store.connection_factory())
        reconcile_sweeper = ExecutionReconcileSweeper(reconciler)
        background_tasks.append(reconcile_sweeper)

    if role == "gateway" and (events_store is not None or isinstance(session_ops, ChatGPTDirectClient)):
        def _gateway_readiness_snapshot() -> dict[str, Any]:
            snapshot: dict[str, Any] = {"role": "gateway"}
            if events_store is not None:
                snapshot["store"] = events_store.health_snapshot()
            if isinstance(session_ops, ChatGPTDirectClient):
                snapshot["worker"] = session_ops.worker_heartbeat_snapshot()
            return snapshot

        readiness_snapshot = _gateway_readiness_snapshot

    if events_store is not None and role == "all":

        def authorize_event(
            *,
            tenant_id: str,
            principal_id: str,
            event_name: str,
            job_id: str | None,
            work_item_id: str | None,
            event_data: dict[str, Any],
        ) -> bool:
            return _authorize_event_resource(
                store,
                tenant_id=tenant_id,
                principal_id=principal_id,
                event_name=event_name,
                job_id=job_id,
                work_item_id=work_item_id,
                event_data=event_data,
            )

        consumer = None
        reconciler = None
        if isinstance(session_ops, ChatGPTDirectClient):
            from src.session_ops.event_reconciler import EventReconciler

            class _WorkItemEnqueueBridge:
                def __init__(self, client: ChatGPTDirectClient) -> None:
                    self.client = client

                def enqueue_locked(
                    self, conn, *, created_prompt_paths, **kwargs
                ):
                    with self.client._db_lock:
                        return self.client._enqueue_locked(
                            conn,
                            created_prompt_paths=created_prompt_paths,
                            **kwargs,
                        )

                def on_commit(self, job_ids: list[str]) -> None:
                    for job_id in job_ids:
                        try:
                            self.client._executor.submit(
                                self.client._execute_job, job_id
                            )
                        except RuntimeError:
                            # Durable queued jobs are recovered on restart.
                            pass
                    if job_ids:
                        self.client._notify_job_waiters()

                def cleanup_prompt_paths(self, conn, prompt_paths: list[str]) -> None:
                    _cleanup_event_consumer_prompt_paths(self.client, conn, prompt_paths)

                def on_rollback(self, prompt_paths: list[str]) -> None:
                    try:
                        # Same committed-job reference check as caught failures.
                        _rollback_event_consumer_prompt_paths(self.client, prompt_paths)
                    except Exception as exc:
                        logging.getLogger("so-mcp").error(
                            "event_consumer_rollback_prompt_cleanup_failed error=%s",
                            type(exc).__name__,
                        )

            events_store.set_enqueue_bridge(
                _WorkItemEnqueueBridge(session_ops)
            )
            consumer = events_store.consume_pending
            reconciler = EventReconciler(
                session_ops
            ).reconcile_pending

        dispatcher = MCPEventDispatcher(
            events_store,
            authorize=authorize_event,
            retention_seconds=config.get("events_retention_seconds"),
            consumer=consumer,
            reconciler=reconciler,
        )
        background_tasks.append(dispatcher)

        def readiness_snapshot() -> dict[str, Any]:
            return {
                "store": events_store.health_snapshot(),
                "dispatcher": dispatcher.health_snapshot(),
                "reconcile_sweeper": reconcile_sweeper.health_snapshot(),
            }

    mcp_app = build_mcp_server(
        service,
        verifier,
        events_store=events_store,
        stateless_http=bool(config.get("stateless_http", False)),
    )
    return DeploymentASGI(
        mcp_app,
        issuer=config["issuer"],
        audience=config["audience"],
        background_tasks=background_tasks,
        readiness_snapshot=readiness_snapshot,
        shutdown_wait_timeout=DEFAULT_SHUTDOWN_WAIT_TIMEOUT_SEC,
        github_webhook_ingress=github_webhook_ingress,
    )


def run_worker(
    config: dict[str, Any],
    *,
    stop_event: Any = None,
    session_ops: Any = None,
) -> bool:
    import signal
    import threading

    role = load_service_role(config.get("role", "worker"))
    if role != "worker":
        raise RuntimeError("run_worker requires role='worker'")

    if stop_event is None:
        stop_event = threading.Event()

        def request_stop(signum, frame):
            stop_event.set()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)

    database_value = str(config["database_path"])
    events_key_file = os.environ.get(EVENTS_KEY_FILE_ENV, "").strip()
    events_db_path = os.environ.get(EVENTS_DB_ENV, "").strip()
    if events_db_path and not events_key_file:
        raise RuntimeError(EVENTS_DB_ENV + " requires " + EVENTS_KEY_FILE_ENV)
    if database_value == ":memory:" and events_key_file:
        raise RuntimeError("MCP Events requires a file-backed WorkItem database")
    database_path = (
        Path(database_value)
        if database_value == ":memory:"
        else Path(os.path.abspath(os.path.expanduser(database_value)))
    )
    if events_db_path and not Path(events_db_path).is_absolute():
        raise RuntimeError(EVENTS_DB_ENV + " must be an absolute path")

    events_store = None
    if events_key_file:
        encryption_key = _load_events_encryption_key(events_key_file)
        if (
            events_db_path
            and Path(os.path.abspath(os.path.expanduser(events_db_path)))
            != database_path
        ):
            raise RuntimeError(
                EVENTS_DB_ENV
                + " must use the WorkItem database for atomic completion events"
            )
        events_store = MCPEventsStore(
            str(database_path),
            encryption_key=encryption_key,
        )

    store = SecureWorkItemStore(
        database_path,
        principal_directory=config.get("principal_directory"),
        completion_event_publisher=(
            events_store.publish_work_item_terminal_in_transaction
            if events_store is not None
            else None
        ),
        completion_event_notifier=(
            events_store.notify_dispatcher if events_store is not None else None
        ),
    )
    store.initialize()

    if session_ops is None:
        session_ops = ChatGPTDirectClient.from_env(
            store.database_path,
            events_store=events_store,
            execution_mode="worker",
            memory_adapter_command=config.get("memory_adapter_command"),
        )

    reconcile_sweeper = ExecutionReconcileSweeper(
        ExecutionUnknownReconciler(store.connection_factory())
    )
    tasks: list[Any] = []
    if isinstance(session_ops, ChatGPTDirectClient):
        tasks.append(session_ops)
    tasks.append(reconcile_sweeper)

    if events_store is not None:
        def authorize_event(
            *,
            tenant_id: str,
            principal_id: str,
            event_name: str,
            job_id: str | None,
            work_item_id: str | None,
            event_data: dict[str, Any],
        ) -> bool:
            return _authorize_event_resource(
                store,
                tenant_id=tenant_id,
                principal_id=principal_id,
                event_name=event_name,
                job_id=job_id,
                work_item_id=work_item_id,
                event_data=event_data,
            )

        consumer = None
        event_reconciler = None
        if isinstance(session_ops, ChatGPTDirectClient):
            from src.session_ops.event_reconciler import EventReconciler

            class _WorkerEnqueueBridge:
                def __init__(self, client: ChatGPTDirectClient) -> None:
                    self.client = client

                def enqueue_locked(self, conn, *, created_prompt_paths, **kwargs):
                    with self.client._db_lock:
                        return self.client._enqueue_locked(
                            conn,
                            created_prompt_paths=created_prompt_paths,
                            **kwargs,
                        )

                def on_commit(self, job_ids: list[str]) -> None:
                    for job_id in job_ids:
                        self.client._dispatch_queued_work_item_job(job_id)
                    if job_ids:
                        self.client._notify_job_waiters()

                def cleanup_prompt_paths(self, conn, prompt_paths: list[str]) -> None:
                    _cleanup_event_consumer_prompt_paths(self.client, conn, prompt_paths)

                def on_rollback(self, prompt_paths: list[str]) -> None:
                    try:
                        _rollback_event_consumer_prompt_paths(self.client, prompt_paths)
                    except Exception as exc:
                        logging.getLogger("so-mcp").error(
                            "event_consumer_rollback_prompt_cleanup_failed error=%s",
                            type(exc).__name__,
                        )

            events_store.set_enqueue_bridge(_WorkerEnqueueBridge(session_ops))
            consumer = events_store.consume_pending
            event_reconciler = EventReconciler(session_ops).reconcile_pending

        dispatcher = MCPEventDispatcher(
            events_store,
            authorize=authorize_event,
            retention_seconds=config.get("events_retention_seconds"),
            consumer=consumer,
            reconciler=event_reconciler,
        )
        tasks.append(dispatcher)

    worker_shutdown_timeout = _load_worker_shutdown_wait_timeout()
    started_tasks: list[Any] = []
    try:
        for task in tasks:
            task.start()
            started_tasks.append(task)
        stop_event.wait()
    finally:
        stop_failed = False
        for task in reversed(started_tasks):
            try:
                try:
                    stop_parameters = inspect.signature(task.stop).parameters
                except (TypeError, ValueError):
                    stop_parameters = {}
                if "wait_timeout" in stop_parameters:
                    task.stop(wait_timeout=worker_shutdown_timeout)
                else:
                    task.stop()
            except Exception:
                logging.getLogger("so-mcp").exception(
                    "worker_task_stop_failed task=%s", type(task).__name__
                )
                stop_failed = True

    return stop_failed or any(
        getattr(task, "_shutdown_timed_out", False)
        for task in started_tasks
    )


def _has_pinned_timed_out_resources() -> bool:
    try:
        from src.session_ops.direct_client_pkg.lifecycle_runtime import (
            _PINNED_TIMED_OUT_RESOURCES,
            _PINNED_TIMED_OUT_RESOURCES_LOCK,
        )
    except Exception:
        return False
    with _PINNED_TIMED_OUT_RESOURCES_LOCK:
        return bool(_PINNED_TIMED_OUT_RESOURCES)


def _reclaim_active_child_process_groups() -> int:
    try:
        from src.session_ops.memory_adapter_process import (
            reclaim_active_child_process_groups,
        )
    except Exception:
        return 0
    try:
        return int(reclaim_active_child_process_groups())
    except Exception:
        return 0


def main() -> None:
    import argparse

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    logger = logging.getLogger("so-mcp")

    try:
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--role",
            choices=("all", "gateway", "worker"),
            default=None,
        )
        args, _ = parser.parse_known_args()
        config = load_config()
        role = load_service_role(
            args.role if args.role is not None else config.get("role")
        )
        if args.role is not None:
            config["role"] = role

        if role == "worker":
            worker_timed_out = run_worker(config)
            if worker_timed_out or _has_pinned_timed_out_resources():
                logger.warning(
                    "Worker shutdown timed out; exiting immediately so "
                    "the OS releases the process lock and in-flight work "
                    "can be recovered on next startup"
                )
                logging.shutdown()
                sys.stdout.flush()
                sys.stderr.flush()
                _reclaim_active_child_process_groups()
                os._exit(0)
            return

        app = create_application(config)
    except Exception:
        logger.exception("Session Ops MCP startup failed")
        if _has_pinned_timed_out_resources():
            logger.warning(
                "Startup failed with timed-out background threads still running; "
                "exiting immediately to avoid blocking atexit"
            )
            logging.shutdown()
            sys.stdout.flush()
            sys.stderr.flush()
            _reclaim_active_child_process_groups()
            os._exit(1)
        raise

    logger.info(
        "Starting Session Ops MCP: issuer=%s audience=%s host=%s port=%d "
        "internal_discovery=%s timeout_keep_alive=%d stateless_http=%s",
        config["issuer"],
        config["audience"],
        config["host"],
        config["port"],
        bool(config["discovery_url"]),
        config.get("timeout_keep_alive", DEFAULT_UVICORN_KEEP_ALIVE_SEC),
        bool(config.get("stateless_http", False)),
    )

    logger.info(
        "Memory adapter command: %s",
        _redact_memory_command(config["memory_adapter_command"]),
    )

    uvicorn.run(
        app,
        host=config["host"],
        port=config["port"],
        log_level=config["log_level"],
        access_log=True,
        timeout_graceful_shutdown=5,
        timeout_keep_alive=config.get(
            "timeout_keep_alive", DEFAULT_UVICORN_KEEP_ALIVE_SEC
        ),
    )
    if getattr(app, "shutdown_timed_out", False) or _has_pinned_timed_out_resources():
        logger.warning(
            "Exiting immediately after bounded shutdown timeout; "
            "in-flight jobs will be reconciled on next startup"
        )
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
        _reclaim_active_child_process_groups()
        os._exit(0)


if __name__ == "__main__":
    main()
