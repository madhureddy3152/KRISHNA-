"""
Phase 5D Tests: Integration Duplicate Event Handling, Concurrency & Retry Verification.

Tests on isolated PostgreSQL `itsm_test` (with `uq_event_source_external_tenant` preserved):
A. First event creates 1 ticket, 1 correlation, and 1 event log (`status='success'`).
B. Duplicate events (on customer-scoped & MSP-scoped integrations, `ignore` and `comment_or_ignore`)
   must NOT create a second `integration_event_logs` row, must NOT create a duplicate incident,
   and must return the documented duplicate response cleanly (`200`).
C. Customer isolation: identical `external_id` and `source_system` under different customers remain
   strictly isolated in tickets, logs, correlations, and API access.
D. Retry after failure (`400` validation failure and simulated `500` transient runtime failure):
   transaction rolls back cleanly, error diagnostics are recorded, unprocessed events are never marked
   succeeded, and retry creates 1 ticket and transitions the single log row to `status='success'`.
E. Concurrent duplicate requests: simultaneous POST deliveries create 1 ticket, 1 event log row,
   1 correlation, and 0 unhandled `UniqueViolation` / HTTP 500 errors.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

_BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)
import tests._bootstrap  # noqa: E402, F401

from sqlalchemy import text
from app.core.security import create_access_token, get_password_hash
from app.models.category import Category, SubCategory
from app.models.customer import Customer
from app.models.msp import MSP
from app.models.ticket import Ticket, WorkNote
from app.models.user import User
from app.modules.integration.models import (
    Integration,
    IntegrationCorrelation,
    IntegrationCredential,
    IntegrationEventLog,
)
from tests._db_isolation import isolated_app_client_context


class TestPhase5DIntegrationDuplicateEvents(unittest.TestCase):
    def setUp(self):
        self.ctx = isolated_app_client_context()
        self.db, self.client = self.ctx.__enter__()
        uid = uuid4().hex[:8]
        self.uid = uid

        self.msp = MSP(
            id=uuid4(),
            name=f"IntDup MSP {uid}",
            code=f"IDUP_{uid}",
            slug=f"idup-{uid}",
            subdomain=f"idup-{uid}",
            domain=f"idup-{uid}.test",
            status="active",
        )
        self.db.add(self.msp)
        self.db.flush()

        self.cust_a = Customer(
            id=uuid4(),
            msp_id=self.msp.id,
            name=f"Customer Alpha {uid}",
            code=f"CA_{uid}",
            slug=f"ca-{uid}",
            status="active",
        )
        self.cust_b = Customer(
            id=uuid4(),
            msp_id=self.msp.id,
            name=f"Customer Beta {uid}",
            code=f"CB_{uid}",
            slug=f"cb-{uid}",
            status="active",
        )
        self.db.add_all([self.cust_a, self.cust_b])
        self.db.flush()

        self.msp_admin = User(
            id=uuid4(),
            email=f"msp-admin-{uid}@idup.test",
            full_name="MSP Admin",
            hashed_password=get_password_hash("TestPass123!"),
            role="admin",
            user_type="msp",
            msp_id=self.msp.id,
            is_active=True,
            activation_status="Active",
        )
        self.cust_a_admin = User(
            id=uuid4(),
            email=f"cust-a-admin-{uid}@idup.test",
            full_name="Customer A Admin",
            hashed_password=get_password_hash("TestPass123!"),
            role="customer_admin",
            user_type="customer",
            msp_id=self.msp.id,
            customer_id=self.cust_a.id,
            is_active=True,
            activation_status="Active",
        )
        self.cust_b_admin = User(
            id=uuid4(),
            email=f"cust-b-admin-{uid}@idup.test",
            full_name="Customer B Admin",
            hashed_password=get_password_hash("TestPass123!"),
            role="customer_admin",
            user_type="customer",
            msp_id=self.msp.id,
            customer_id=self.cust_b.id,
            is_active=True,
            activation_status="Active",
        )
        self.db.add_all([self.msp_admin, self.cust_a_admin, self.cust_b_admin])
        self.db.flush()

        # Categories + subcategories per scope (MSP, Customer A, Customer B)
        self.cat_msp = Category(id=uuid4(), msp_id=self.msp.id, name="Infrastructure")
        self.cat_a = Category(id=uuid4(), msp_id=self.msp.id, customer_id=self.cust_a.id, name="Infrastructure")
        self.cat_b = Category(id=uuid4(), msp_id=self.msp.id, customer_id=self.cust_b.id, name="Infrastructure")
        self.db.add_all([self.cat_msp, self.cat_a, self.cat_b])
        self.db.flush()

        self.sub_msp = SubCategory(
            id=uuid4(), msp_id=self.msp.id, category_id=self.cat_msp.id, name="Monitoring Alert"
        )
        self.sub_a = SubCategory(
            id=uuid4(), msp_id=self.msp.id, customer_id=self.cust_a.id, category_id=self.cat_a.id, name="Monitoring Alert"
        )
        self.sub_b = SubCategory(
            id=uuid4(), msp_id=self.msp.id, customer_id=self.cust_b.id, category_id=self.cat_b.id, name="Monitoring Alert"
        )
        self.db.add_all([self.sub_msp, self.sub_a, self.sub_b])
        self.db.commit()

    def tearDown(self):
        self.ctx.__exit__(None, None, None)

    def _auth_headers(self, user: User) -> dict:
        token = create_access_token(user.id)
        return {"Authorization": f"Bearer {token}"}

    def _create_integration_with_key(
        self,
        *,
        admin_user: User,
        name: str,
        source_name: str,
        on_duplicate: str = "ignore",
        hmac_secret: str | None = None,
    ) -> tuple[str, str, dict]:
        payload = {
            "name": f"{name} {self.uid}",
            "integration_type": "monitoring",
            "status": "active",
            "default_category": "Infrastructure",
            "default_subcategory": "Monitoring Alert",
            "default_ticket_type": "incident",
            "default_priority": "P2 - High",
            "source_name": source_name,
            "scopes": ["incidents:create", "incidents:read"],
            "mapping_config": {
                "fields": {
                    "title": {"template": "[{{alert.id}}] {{alert.summary}}"},
                    "description": {"template": "Details: {{alert.summary}}"},
                    "category": {"source_path": "category", "default": "Infrastructure"},
                    "subcategory": {"source_path": "subcategory", "default": "Monitoring Alert"},
                }
            },
            "dedupe_config": {
                "enabled": True,
                "key_source": "payload",
                "key_path": "alert.id",
                "on_duplicate": on_duplicate,
                "comment_template": "Duplicate ping {{correlation_id}}: {{alert.summary}}",
            },
        }
        if hmac_secret:
            payload["hmac_config"] = {
                "enabled": True,
                "secret": hmac_secret,
                "header_name": "X-ITSM-Signature",
                "timestamp_header": "X-ITSM-Timestamp",
                "tolerance_seconds": 300,
            }

        res = self.client.post("/api/v1/integrations", json=payload, headers=self._auth_headers(admin_user))
        self.assertEqual(res.status_code, 201, res.text)
        int_data = res.json()
        int_id = int_data["id"]

        cred_res = self.client.post(
            f"/api/v1/integrations/{int_id}/credentials",
            json={"name": f"Key {name}", "scopes": ["incidents:create", "incidents:read"]},
            headers=self._auth_headers(admin_user),
        )
        self.assertEqual(cred_res.status_code, 201, cred_res.text)
        cred_data = cred_res.json()
        return int_id, cred_data["raw_api_key"], cred_data

    def test_01_customer_and_msp_duplicate_events_ignore_and_comment(self):
        # Customer A integration (customer_id IS NOT NULL -> triggers uq_event_source_external_tenant!)
        # with HMAC enabled AND OAuth2 Client Credentials token
        hmac_secret = f"sec_{self.uid}_hmac"
        int_a_id, api_key_a, cred_a = self._create_integration_with_key(
            admin_user=self.cust_a_admin,
            name="CustA Datadog",
            source_name=f"Datadog-{self.uid}",
            on_duplicate="ignore",
            hmac_secret=hmac_secret,
        )

        # Verify OAuth2 token issuance still works cleanly alongside API key + HMAC
        tok_res = self.client.post(
            "/api/v1/integrations/oauth/token",
            json={
                "grant_type": "client_credentials",
                "client_id": cred_a["key_prefix"],
                "client_secret": api_key_a,
                "scope": "incidents:create incidents:read",
            },
        )
        self.assertEqual(tok_res.status_code, 200, tok_res.text)
        bearer_token = tok_res.json()["access_token"]

        ext_id = f"CUSTA-EVT-{self.uid}"
        body = json.dumps({"alert": {"id": ext_id, "summary": "CPU > 95%"}}).encode("utf-8")
        ts = str(int(time.time()))
        sig = hmac.new(hmac_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        signed_headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer_token}",
            "X-ITSM-Signature": f"sha256={sig}",
            "X-ITSM-Timestamp": ts,
        }

        # A. First event
        res1 = self.client.post(f"/api/v1/integrations/{int_a_id}/events", content=body, headers=signed_headers)
        self.assertEqual(res1.status_code, 200, res1.text)
        d1 = res1.json()
        self.assertEqual(d1["status"], "success")
        self.assertEqual(d1["action"], "incident_created")
        self.assertIsNotNone(d1["event_id"])
        self.assertIsNotNone(d1["incident_id"])

        # B. Duplicate event (customer_id IS NOT NULL!) -> must NOT fail with UniqueViolation or add 2nd log
        res2 = self.client.post(f"/api/v1/integrations/{int_a_id}/events", content=body, headers=signed_headers)
        self.assertEqual(res2.status_code, 200, res2.text)
        d2 = res2.json()
        self.assertEqual(d2["status"], "duplicate_ignored")
        self.assertEqual(d2["action"], "duplicate_ignored")
        self.assertEqual(d2["incident_id"], d1["incident_id"])
        self.assertEqual(d2["event_id"], d1["event_id"])

        # Third delivery also ignored cleanly
        res3 = self.client.post(f"/api/v1/integrations/{int_a_id}/events", content=body, headers=signed_headers)
        self.assertEqual(res3.status_code, 200, res3.text)
        self.assertEqual(res3.json()["event_id"], d1["event_id"])

        self.db.expire_all()
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_a_id).count(), 1)
        logs_a = self.db.query(IntegrationEventLog).filter(IntegrationEventLog.integration_id == int_a_id).all()
        self.assertEqual(len(logs_a), 1)
        self.assertEqual(logs_a[0].status, "success")
        self.assertEqual((logs_a[0].mapped_result or {}).get("_duplicate_count"), 2)

        # Comment mode (on_duplicate='comment_or_ignore') on Customer A -> adds work note, still 1 event log
        int_cmt_id, key_cmt, _ = self._create_integration_with_key(
            admin_user=self.cust_a_admin,
            name="CustA Commenter",
            source_name=f"PagerDuty-{self.uid}",
            on_duplicate="comment_or_ignore",
        )
        cmt_evt = f"CMT-{self.uid}"
        r_c1 = self.client.post(
            f"/api/v1/integrations/{int_cmt_id}/events",
            json={"alert": {"id": cmt_evt, "summary": "Disk full"}},
            headers={"X-API-Key": key_cmt},
        )
        self.assertEqual(r_c1.status_code, 200, r_c1.text)
        r_c2 = self.client.post(
            f"/api/v1/integrations/{int_cmt_id}/events",
            json={"alert": {"id": cmt_evt, "summary": "Disk 99%"}},
            headers={"X-API-Key": key_cmt},
        )
        self.assertEqual(r_c2.status_code, 200, r_c2.text)
        d_c2 = r_c2.json()
        self.assertEqual(d_c2["status"], "updated_existing")
        self.assertEqual(d_c2["action"], "work_note_added")
        self.assertEqual(d_c2["event_id"], r_c1.json()["event_id"])

        self.db.expire_all()
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_cmt_id).count(), 1)
        self.assertEqual(self.db.query(IntegrationEventLog).filter(IntegrationEventLog.integration_id == int_cmt_id).count(), 1)
        self.assertEqual(self.db.query(WorkNote).filter(WorkNote.ticket_id == r_c1.json()["incident_id"]).count(), 1)

        # MSP-scoped (customer_id=None) duplicate also creates only 1 event-log record
        int_msp_id, key_msp, _ = self._create_integration_with_key(
            admin_user=self.msp_admin,
            name="MSP Monitor",
            source_name=f"Prometheus-{self.uid}",
            on_duplicate="ignore",
        )
        msp_payload = {"alert": {"id": f"MSP-EVT-{self.uid}", "summary": "Node down"}}
        rm1 = self.client.post(f"/api/v1/integrations/{int_msp_id}/events", json=msp_payload, headers={"X-API-Key": key_msp})
        rm2 = self.client.post(f"/api/v1/integrations/{int_msp_id}/events", json=msp_payload, headers={"X-API-Key": key_msp})
        self.assertEqual(rm1.status_code, 200, rm1.text)
        self.assertEqual(rm2.status_code, 200, rm2.text)
        self.assertEqual(rm2.json()["status"], "duplicate_ignored")
        self.assertEqual(self.db.query(IntegrationEventLog).filter(IntegrationEventLog.integration_id == int_msp_id).count(), 1)

    def test_02_customer_isolation_with_identical_external_id_and_source_system(self):
        shared_source = f"SharedSIEM-{self.uid}"
        shared_ext_id = f"SHARED-ALERT-{self.uid}"

        int_a_id, key_a, _ = self._create_integration_with_key(
            admin_user=self.cust_a_admin,
            name="Alpha SIEM",
            source_name=shared_source,
            on_duplicate="ignore",
        )
        int_b_id, key_b, _ = self._create_integration_with_key(
            admin_user=self.cust_b_admin,
            name="Beta SIEM",
            source_name=shared_source,
            on_duplicate="ignore",
        )

        payload_a = {"alert": {"id": shared_ext_id, "summary": "Alpha Alert"}}
        payload_b = {"alert": {"id": shared_ext_id, "summary": "Beta Alert"}}

        ra1 = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=payload_a, headers={"X-API-Key": key_a})
        rb1 = self.client.post(f"/api/v1/integrations/{int_b_id}/events", json=payload_b, headers={"X-API-Key": key_b})
        self.assertEqual(ra1.status_code, 200, ra1.text)
        self.assertEqual(rb1.status_code, 200, rb1.text)
        self.assertEqual(ra1.json()["status"], "success")
        self.assertEqual(rb1.json()["status"], "success")
        self.assertNotEqual(ra1.json()["incident_id"], rb1.json()["incident_id"])
        self.assertNotEqual(ra1.json()["event_id"], rb1.json()["event_id"])

        # Duplicate on Customer A does not affect Customer B
        ra2 = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=payload_a, headers={"X-API-Key": key_a})
        self.assertEqual(ra2.status_code, 200, ra2.text)
        self.assertEqual(ra2.json()["status"], "duplicate_ignored")
        self.assertEqual(ra2.json()["incident_id"], ra1.json()["incident_id"])

        # Cross-tenant API access rejected
        cross_logs = self.client.get(
            f"/api/v1/integrations/{int_a_id}/logs",
            headers=self._auth_headers(self.cust_b_admin),
        )
        self.assertIn(cross_logs.status_code, (403, 404))

        self.db.expire_all()
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_a_id, Ticket.customer_id == self.cust_a.id).count(), 1)
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_b_id, Ticket.customer_id == self.cust_b.id).count(), 1)
        self.assertEqual(self.db.query(IntegrationEventLog).filter(IntegrationEventLog.integration_id == int_a_id).count(), 1)
        self.assertEqual(self.db.query(IntegrationEventLog).filter(IntegrationEventLog.integration_id == int_b_id).count(), 1)

    def test_03_retry_after_validation_and_runtime_failures(self):
        int_a_id, key_a, _ = self._create_integration_with_key(
            admin_user=self.cust_a_admin,
            name="CustA Retry",
            source_name=f"RetryApp-{self.uid}",
            on_duplicate="ignore",
        )

        # Case 1: Validation failure (400) -> retried cleanly with valid payload
        evt_val = f"RETRY-VAL-{self.uid}"
        bad_payload = {
            "alert": {"id": evt_val, "summary": "Broken Cat"},
            "category": "NonExistentCategory",
            "subcategory": "NonExistentSubcategory",
        }
        good_payload = {"alert": {"id": evt_val, "summary": "Fixed Cat"}}

        r_fail = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=bad_payload, headers={"X-API-Key": key_a})
        self.assertEqual(r_fail.status_code, 400, r_fail.text)

        self.db.expire_all()
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_a_id, Ticket.external_reference_id == evt_val).count(), 0)
        fail_logs = self.db.query(IntegrationEventLog).filter(
            IntegrationEventLog.integration_id == int_a_id,
            IntegrationEventLog.external_id == evt_val,
        ).all()
        self.assertEqual(len(fail_logs), 1)
        self.assertEqual(fail_logs[0].status, "validation_failed")
        self.assertIsNone(fail_logs[0].incident_id)
        self.assertTrue(bool(fail_logs[0].error_message))

        r_ok = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=good_payload, headers={"X-API-Key": key_a})
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        self.assertEqual(r_ok.json()["status"], "success")
        self.assertEqual(r_ok.json()["event_id"], str(fail_logs[0].id))

        self.db.expire_all()
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_a_id, Ticket.external_reference_id == evt_val).count(), 1)
        retried_logs = self.db.query(IntegrationEventLog).filter(
            IntegrationEventLog.integration_id == int_a_id,
            IntegrationEventLog.external_id == evt_val,
        ).all()
        self.assertEqual(len(retried_logs), 1)
        self.assertEqual(retried_logs[0].status, "success")
        self.assertIsNone(retried_logs[0].error_message)
        self.assertEqual(str(retried_logs[0].incident_id), r_ok.json()["incident_id"])

        # Case 2: Runtime failure during incident creation (500) -> retried cleanly -> duplicate safely ignored
        evt_err = f"RETRY-ERR-{self.uid}"
        payload_err = {"alert": {"id": evt_err, "summary": "Transient Failure"}}

        with patch("app.modules.integration.service.incident_service.create_incident", side_effect=RuntimeError("Simulated DB failure")):
            r_500 = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=payload_err, headers={"X-API-Key": key_a})
        self.assertEqual(r_500.status_code, 500, r_500.text)

        self.db.expire_all()
        self.assertEqual(self.db.query(Ticket).filter(Ticket.integration_id == int_a_id, Ticket.external_reference_id == evt_err).count(), 0)
        err_logs = self.db.query(IntegrationEventLog).filter(
            IntegrationEventLog.integration_id == int_a_id,
            IntegrationEventLog.external_id == evt_err,
        ).all()
        self.assertEqual(len(err_logs), 1)
        self.assertEqual(err_logs[0].status, "error")
        self.assertIn("Simulated DB failure", err_logs[0].error_message or "")

        r_retry = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=payload_err, headers={"X-API-Key": key_a})
        self.assertEqual(r_retry.status_code, 200, r_retry.text)
        self.assertEqual(r_retry.json()["status"], "success")
        self.assertEqual(r_retry.json()["event_id"], str(err_logs[0].id))

        # Subsequent duplicate after recovery returns duplicate_ignored cleanly
        r_dup = self.client.post(f"/api/v1/integrations/{int_a_id}/events", json=payload_err, headers={"X-API-Key": key_a})
        self.assertEqual(r_dup.status_code, 200, r_dup.text)
        self.assertEqual(r_dup.json()["status"], "duplicate_ignored")
        self.assertEqual(
            self.db.query(IntegrationEventLog).filter(
                IntegrationEventLog.integration_id == int_a_id,
                IntegrationEventLog.external_id == evt_err,
            ).count(),
            1,
        )

    def test_04_concurrent_duplicate_requests_safe_handling(self):
        int_a_id, key_a, _ = self._create_integration_with_key(
            admin_user=self.cust_a_admin,
            name="CustA Concurrency",
            source_name=f"ConcurrentApp-{self.uid}",
            on_duplicate="ignore",
        )

        ext_id = f"CONC-EVT-{self.uid}"
        payload = {"alert": {"id": ext_id, "summary": "Concurrent Spike"}}

        def _send_one(_idx: int):
            return self.client.post(
                f"/api/v1/integrations/{int_a_id}/events",
                json=payload,
                headers={"X-API-Key": key_a},
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(_send_one, range(4)))

        for resp in responses:
            self.assertEqual(resp.status_code, 200, f"Unexpected non-200 on concurrent duplicate: {resp.text}")

        statuses = [r.json()["status"] for r in responses]
        incident_ids = {r.json()["incident_id"] for r in responses}
        event_ids = {r.json()["event_id"] for r in responses}

        self.assertEqual(statuses.count("success"), 1, f"Expected exactly 1 creation, got {statuses}")
        self.assertEqual(statuses.count("duplicate_ignored"), 3, f"Expected 3 duplicate_ignored, got {statuses}")
        self.assertEqual(len(incident_ids), 1)
        self.assertEqual(len(event_ids), 1)

        self.db.expire_all()
        self.assertEqual(
            self.db.query(Ticket).filter(Ticket.integration_id == int_a_id, Ticket.external_reference_id == ext_id).count(),
            1,
        )
        self.assertEqual(
            self.db.query(IntegrationEventLog).filter(IntegrationEventLog.integration_id == int_a_id, IntegrationEventLog.external_id == ext_id).count(),
            1,
        )
        self.assertEqual(
            self.db.query(IntegrationCorrelation).filter(IntegrationCorrelation.integration_id == int_a_id, IntegrationCorrelation.external_record_id == ext_id).count(),
            1,
        )

    def test_05_uq_constraint_preserved_and_outbound_webhook_functional(self):
        # Verify uq_event_source_external_tenant constraint remains active in PostgreSQL
        uq_row = self.db.execute(
            text(
                """
                SELECT con.contype::text, pg_get_constraintdef(con.oid, true)
                FROM pg_constraint con
                JOIN pg_class rel ON rel.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = rel.relnamespace
                WHERE n.nspname = 'public'
                  AND rel.relname = 'integration_event_logs'
                  AND con.conname = 'uq_event_source_external_tenant'
                """
            )
        ).fetchone()
        self.assertIsNotNone(uq_row)
        self.assertEqual(uq_row[0], "u")
        self.assertIn("source_system, external_id, msp_id, customer_id", uq_row[1])

        # Verify outbound webhook subscription creation + test ping (mocked HTTP transport)
        sub_res = self.client.post(
            "/api/v1/integrations/webhooks",
            json={
                "name": f"Phase5D Hook {self.uid}",
                "url": "https://example.invalid/webhook",
                "secret": "wh_secret_5d",
                "events": ["incident.created"],
                "is_active": True,
            },
            headers=self._auth_headers(self.cust_a_admin),
        )
        self.assertEqual(sub_res.status_code, 201, sub_res.text)
        sub_id = sub_res.json()["id"]

        class _FakeResp:
            status_code = 200
            text = "ok"

        with patch("app.modules.integration.outbound_dispatcher.httpx.Client") as mock_client_cls:
            mock_client_cls.return_value.__enter__.return_value.post.return_value = _FakeResp()
            ping_res = self.client.post(
                f"/api/v1/integrations/webhooks/{sub_id}/test",
                headers=self._auth_headers(self.cust_a_admin),
            )
        self.assertEqual(ping_res.status_code, 200, ping_res.text)
        self.assertEqual(ping_res.json()["status"], "success")

    def test_06_event_ingestion_guard_aborts_on_lock_failure_and_cleans_up_resources(self):
        from unittest.mock import MagicMock
        from app.modules.integration.service import _EVENT_LOCK_REGISTRY, _event_ingestion_guard

        # 1. Missing DB bind must fail cleanly before yielding (never proceed unserialized)
        mock_db_no_bind = MagicMock()
        mock_db_no_bind.get_bind.return_value = None
        entered = False
        with self.assertRaises(RuntimeError):
            with _event_ingestion_guard(
                mock_db_no_bind,
                msp_id=self.msp.id,
                customer_id=self.cust_a.id,
                source_system="GuardTest",
                external_id="LOCK-FAIL-1",
            ):
                entered = True
        self.assertFalse(entered)
        self.assertEqual(len(_EVENT_LOCK_REGISTRY), 0)

        # 2. Failed pg_advisory_lock acquisition closes connection without calling unlock and aborts processing
        fake_conn = MagicMock()
        fake_conn.execution_options.return_value = fake_conn
        fake_conn.execute.side_effect = RuntimeError("pg_advisory_lock connection dropped")
        fake_bind = MagicMock()
        fake_bind.dialect.name = "postgresql"
        fake_bind.connect.return_value = fake_conn
        mock_db_pg_fail = MagicMock()
        mock_db_pg_fail.get_bind.return_value = fake_bind

        entered_pg = False
        with self.assertRaises(RuntimeError):
            with _event_ingestion_guard(
                mock_db_pg_fail,
                msp_id=self.msp.id,
                customer_id=self.cust_a.id,
                source_system="GuardTest",
                external_id="LOCK-FAIL-2",
            ):
                entered_pg = True
        self.assertFalse(entered_pg)
        self.assertEqual(fake_conn.execute.call_count, 1)  # unlock NOT invoked because lock failed
        fake_conn.close.assert_called_once()
        self.assertEqual(len(_EVENT_LOCK_REGISTRY), 0)

        # 3. Body exception still unlocks PG advisory lock, closes connection, and cleans registry
        fake_ok_conn = MagicMock()
        fake_ok_conn.execution_options.return_value = fake_ok_conn
        fake_ok_bind = MagicMock()
        fake_ok_bind.dialect.name = "postgresql"
        fake_ok_bind.connect.return_value = fake_ok_conn
        mock_db_ok = MagicMock()
        mock_db_ok.get_bind.return_value = fake_ok_bind

        with self.assertRaises(ValueError):
            with _event_ingestion_guard(
                mock_db_ok,
                msp_id=self.msp.id,
                customer_id=self.cust_a.id,
                source_system="GuardTest",
                external_id="LOCK-EXC-3",
            ):
                raise ValueError("downstream exception")
        self.assertEqual(fake_ok_conn.execute.call_count, 2)  # pg_advisory_lock + pg_advisory_unlock
        fake_ok_conn.close.assert_called_once()
        self.assertEqual(len(_EVENT_LOCK_REGISTRY), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
