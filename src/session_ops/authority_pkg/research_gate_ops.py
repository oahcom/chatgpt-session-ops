"""Extracted ResearchGateOpsMixin implementation."""

from __future__ import annotations

from .models_authz import *


class ResearchGateOpsMixin:
    def save_research_gate(self, work_item_id: str, decision: Any, *, evidence_dossier: Optional[Mapping[str, Any]] = None, research_brief: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Persist a scoped research decision; a scope change can only upgrade it."""
        from src.session_ops.research_gate import validate_research_artifacts, validate_research_decision
        validate_work_item_id(work_item_id)
        validate_research_decision(decision)
        status, dossier_ref, brief_json = validate_research_artifacts(
            decision.classification, evidence_dossier=evidence_dossier,
            research_brief=research_brief, scope_hash=decision.scope_digest,
            work_item_id=work_item_id, decision=decision,
        )
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM work_items WHERE work_item_id=?", (work_item_id,)).fetchone() is None:
                raise NotAuthorized()
            item = conn.execute(
                "SELECT work_item_id,github_repository_full_name,github_issue_number,github_issue_url,github_ref_state,kind FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            spec = conn.execute(
                "SELECT * FROM work_item_specs WHERE work_item_id=? ORDER BY spec_version DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            current_scope = {"work_item": dict(item), "spec": None}
            if spec is not None:
                spec_data = dict(spec)
                for field in ("non_goals", "acceptance_criteria", "dependency_work_item_ids"):
                    spec_data[field] = json.loads(spec_data[field])
                current_scope["spec"] = spec_data
            from src.session_ops.research_gate import scope_digest
            current_digest = scope_digest(current_scope)
            old = conn.execute("SELECT classification, score, scope_digest, decision_status FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
            rank = {"SKIP_RESEARCH": 0, "LIGHT_RESEARCH": 1, "DEEP_RESEARCH": 2}
            classification = decision.classification
            persisted_scope_digest = current_digest
            persisted_skip_justification = decision.skip_justification
            scope_override_reasons = list(decision.override_reasons)
            if decision.scope_digest != current_digest or (old and old["scope_digest"] != current_digest):
                # Decisions must be scored against the authoritative immutable
                # WorkItem/Spec scope read under this same BEGIN IMMEDIATE lock.
                classification = "DEEP_RESEARCH"
                status, dossier_ref, brief_json = "BLOCKED", None, None
                persisted_skip_justification = None
                reason = "scope_changed" if old else "scope_mismatch_on_save"
                if reason not in scope_override_reasons:
                    scope_override_reasons.append(reason)
            elif old and rank[classification] < rank[old["classification"]]:
                classification = old["classification"]
                status, dossier_ref, brief_json = "BLOCKED", None, None
                persisted_skip_justification = None
            conn.execute("""INSERT INTO work_item_research_gates
                (work_item_id,classification,score,override_reasons_json,evidence_dossier_ref,research_brief_json,decision_status,scope_digest,scores_json,skip_justification,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(work_item_id) DO UPDATE SET
                classification=excluded.classification,score=excluded.score,override_reasons_json=excluded.override_reasons_json,
                evidence_dossier_ref=excluded.evidence_dossier_ref,research_brief_json=excluded.research_brief_json,
                decision_status=excluded.decision_status,scope_digest=excluded.scope_digest,scores_json=excluded.scores_json,
                skip_justification=excluded.skip_justification,updated_at=excluded.updated_at""",
                (work_item_id, classification, decision.score, json.dumps(scope_override_reasons), dossier_ref, brief_json, status, persisted_scope_digest, json.dumps(decision.scores, sort_keys=True), persisted_skip_justification, _utc_now()))
            row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
            conn.execute("COMMIT")
            return dict(row)
        except BaseException:
            if conn.in_transaction: conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def get_current_research_scope(self, work_item_id: str) -> Dict[str, Any]:
        """Return the authoritative WorkItem record and latest immutable Spec scope."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            item = conn.execute(
                "SELECT work_item_id,github_repository_full_name,github_issue_number,github_issue_url,github_ref_state,kind FROM work_items WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if item is None:
                raise NotAuthorized()
            spec = conn.execute(
                "SELECT * FROM work_item_specs WHERE work_item_id=? ORDER BY spec_version DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if spec is None:
                return {"work_item": dict(item), "spec": None}
            spec_data = dict(spec)
            for field in ("non_goals", "acceptance_criteria", "dependency_work_item_ids"):
                spec_data[field] = json.loads(spec_data[field])
            return {"work_item": dict(item), "spec": spec_data}
        finally:
            conn.close()


    @staticmethod
    def get_research_gate_for_current_scope_on_connection(conn: sqlite3.Connection, work_item_id: str) -> Optional[Dict[str, Any]]:
        """Read/invalidate using the caller's transaction and WorkItem DB connection."""
        from src.session_ops.research_gate import scope_digest
        validate_work_item_id(work_item_id)
        item = conn.execute(
            "SELECT work_item_id,github_repository_full_name,github_issue_number,github_issue_url,github_ref_state,kind FROM work_items WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        if item is None:
            raise NotAuthorized()
        spec = conn.execute(
            "SELECT * FROM work_item_specs WHERE work_item_id=? ORDER BY spec_version DESC LIMIT 1",
            (work_item_id,),
        ).fetchone()
        current_scope = {"work_item": dict(item), "spec": None}
        if spec is not None:
            spec_data = dict(spec)
            for field in ("non_goals", "acceptance_criteria", "dependency_work_item_ids"):
                spec_data[field] = json.loads(spec_data[field])
            current_scope["spec"] = spec_data
        current_digest = scope_digest(current_scope)
        row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
        if row is not None and row["scope_digest"] != current_digest:
            reasons = json.loads(row["override_reasons_json"])
            if "scope_changed" not in reasons:
                reasons.append("scope_changed")
            conn.execute(
                """UPDATE work_item_research_gates
                   SET classification='DEEP_RESEARCH', decision_status='BLOCKED',
                       evidence_dossier_ref=NULL, research_brief_json=NULL,
                       scope_digest=?, override_reasons_json=?, skip_justification=NULL,
                       updated_at=? WHERE work_item_id=?""",
                (current_digest, json.dumps(reasons), _utc_now(), work_item_id),
            )
        row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["override_reasons"] = json.loads(result["override_reasons_json"])
        result["scores"] = json.loads(result["scores_json"])
        result["research_brief"] = json.loads(result["research_brief_json"]) if result["research_brief_json"] else None
        return result


    def get_research_gate_for_current_scope(self, work_item_id: str) -> Optional[Dict[str, Any]]:
        """Read gate and authoritative WorkItem/Spec scope under one write lock."""
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = self.get_research_gate_for_current_scope_on_connection(conn, work_item_id)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def get_research_gate(self, work_item_id: str, *, current_scope: Any = None) -> Optional[Dict[str, Any]]:
        from src.session_ops.research_gate import scope_digest
        validate_work_item_id(work_item_id)
        conn = self._connect()
        try:
            if current_scope is not None:
                current_digest = scope_digest(current_scope)
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
                if row is not None and row["scope_digest"] != current_digest:
                    reasons = json.loads(row["override_reasons_json"])
                    if "scope_changed" not in reasons:
                        reasons.append("scope_changed")
                    conn.execute(
                        """UPDATE work_item_research_gates
                           SET classification='DEEP_RESEARCH', decision_status='BLOCKED',
                               evidence_dossier_ref=NULL, research_brief_json=NULL,
                               scope_digest=?, override_reasons_json=?,
                               skip_justification=NULL, updated_at=?
                           WHERE work_item_id=?""",
                        (current_digest, json.dumps(reasons), _utc_now(), work_item_id),
                    )
                conn.execute("COMMIT")
            row = conn.execute("SELECT * FROM work_item_research_gates WHERE work_item_id=?", (work_item_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["override_reasons"] = json.loads(result["override_reasons_json"])
            result["scores"] = json.loads(result["scores_json"])
            result["research_brief"] = json.loads(result["research_brief_json"]) if result["research_brief_json"] else None
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


    def require_research_ready(self, work_item_id: str, *, current_scope: Any = None) -> Dict[str, Any]:
        gate = self.get_research_gate(work_item_id, current_scope=current_scope)
        if gate is None or gate["decision_status"] != "READY":
            raise AuthorityError("research gate is missing, stale, or BLOCKED")
        return gate
