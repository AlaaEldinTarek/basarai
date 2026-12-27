"""In-memory stand-in for the Supabase service client.

Models only the slice of the postgrest/storage/rpc surface the app uses, with
the behaviours the real client has: ``maybe_single`` returns ``None`` when no
row matches, writes return the affected rows, storage keeps bytes by path.
"""

import hashlib
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from storage3.exceptions import StorageException

FIXED_TIMESTAMP = "2026-06-07T12:00:00+00:00"


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.isoformat()


def _ts(value) -> datetime:
    """A stored timestamp; a missing one sorts before everything."""
    if value is None:
        return datetime.min.replace(tzinfo=UTC)
    return datetime.fromisoformat(value) if isinstance(value, str) else value


class FakeStorageError(StorageException):
    def __init__(self, message: str, status: int = 500, code: str = "StorageError"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class SimulatedCrash(BaseException):
    """The process stopped mid-run (not an error the code could handle)."""


class _Bucket:
    """One storage bucket. Mirrors storage3's sync ``SyncBucket`` surface."""

    def __init__(self, store: "FakeSupabase", name: str):
        self._store = store
        self._name = name

    @property
    def _files(self) -> dict[str, bytes]:
        self._store.count_storage_call()
        return self._store.bucket(self._name)

    def upload(self, path, data, options=None):
        for hook in list(self._store.before_upload):
            hook(self._name, path)
        if self._store.storage_upload_error is not None:
            raise self._store.storage_upload_error
        for suffix, error in self._store.upload_errors_by_suffix.items():
            if path.endswith(suffix):
                raise error
        upsert = str((options or {}).get("upsert", "false")).lower() == "true"
        if path in self._files and not upsert:
            raise FakeStorageError("The resource already exists", status=409, code="Duplicate")
        self._files[path] = data
        return SimpleNamespace(path=path)

    def download(self, path):
        if self._store.storage_download_error is not None:
            raise self._store.storage_download_error
        if path not in self._files:
            raise FakeStorageError("Object not found", status=404, code="not_found")
        return self._files[path]

    def exists(self, path):
        return path in self._files

    def list(self, path=None, options=None):
        """Immediate children of ``path``; folders have ``id`` None, as in storage3."""
        prefix = f"{path.strip('/')}/" if path else ""
        children: dict[str, dict] = {}
        for key in self._files:
            if not key.startswith(prefix):
                continue
            name, _, rest = key[len(prefix):].partition("/")
            children.setdefault(name, {"name": name, "id": None if rest else f"obj-{name}"})
        return sorted(children.values(), key=lambda c: c["name"])

    def remove(self, paths):
        if self._store.storage_remove_error is not None:
            raise self._store.storage_remove_error
        removed = []
        for path in paths:
            if self._files.pop(path, None) is not None:
                removed.append({"name": path})
        return removed

    def _signed_url(self, path, expires_in):
        self._store.signed_urls.append((self._name, path, expires_in))
        return (
            f"{self._store.url}/storage/v1/object/sign/{self._name}/{path}"
            f"?token=fake-token-expires-in-{expires_in}"
        )

    def create_signed_url(self, path, expires_in, options=None):
        if path not in self._files:
            raise FakeStorageError("Object not found", status=400, code="not_found")
        url = self._signed_url(path, expires_in)
        return {"signedURL": url, "signedUrl": url}

    def create_signed_urls(self, paths, expires_in, options=None):
        results = []
        for path in paths:
            if path in self._files:
                url = self._signed_url(path, expires_in)
                results.append({"error": None, "path": path, "signedURL": url, "signedUrl": url})
            else:
                results.append(
                    {
                        "error": "Either the object does not exist or you do not have access to it",
                        "path": path,
                        "signedURL": None,
                        "signedUrl": None,
                    }
                )
        return results


class _Storage:
    def __init__(self, store: "FakeSupabase"):
        self._store = store

    def get_bucket(self, bucket):
        return SimpleNamespace(id=bucket, public=bucket != "brand-generations")

    def from_(self, bucket):
        return _Bucket(self._store, bucket)


class _Not:
    def __init__(self, query: "_Query"):
        self._query = query

    def is_(self, column, value):
        assert value == "null"
        self._query._filters.append(lambda r: r.get(column) is not None)
        return self._query


class _Query:
    def __init__(self, store: "FakeSupabase", table: str):
        self._store = store
        self._table = table
        self._filters = []
        self._action = "select"
        self._payload = None
        self._on_conflict = None
        self._single = None
        self._order = []
        self._limit = None

    # filters
    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self._filters.append(lambda r: r.get(column) == value)
        return self

    def gt(self, column, value):
        self._filters.append(lambda r: r.get(column) is not None and r.get(column) > value)
        return self

    def or_(self, expression):
        # Keyset pagination used by list_history.
        timestamp, _, last_id = expression.removeprefix("created_at.lt.").split(",")
        last_id = last_id.removeprefix("id.lt.").removesuffix(")")
        self._filters.append(lambda r: (r["created_at"], r["id"]) < (timestamp, last_id))
        return self

    def is_(self, column, value):
        assert value == "null"
        return self.eq(column, None)

    def in_(self, column, values):
        values = list(values)
        self._filters.append(lambda r: r.get(column) in values)
        return self

    @property
    def not_(self):
        return _Not(self)

    def order(self, column, desc=False):
        self._order.append((column, desc))
        return self

    def limit(self, n):
        self._limit = n
        return self

    def maybe_single(self):
        self._single = "maybe"
        return self

    def single(self):
        self._single = "single"
        return self

    # writes
    def insert(self, payload):
        self._action, self._payload = "insert", payload
        return self

    def update(self, payload):
        self._action, self._payload = "update", payload
        return self

    def upsert(self, payload, on_conflict=None):
        self._action, self._payload, self._on_conflict = "upsert", payload, on_conflict
        return self

    def delete(self):
        self._action = "delete"
        return self

    def _matching(self):
        rows = self._store.tables.setdefault(self._table, [])
        return [r for r in rows if all(f(r) for f in self._filters)]

    def execute(self):
        error = self._store.write_errors.get((self._table, self._action))
        if error is not None:
            raise error
        rows = self._store.tables.setdefault(self._table, [])
        if self._action == "insert":
            row = self._store.with_defaults(self._table, dict(self._payload))
            rows.append(row)
            return SimpleNamespace(data=[dict(row)])
        if self._action == "update":
            matched = self._matching()
            for r in matched:
                r.update(self._payload)
                if "updated_at" in r:
                    r["updated_at"] = FIXED_TIMESTAMP
            return SimpleNamespace(data=[dict(r) for r in matched])
        if self._action == "upsert":
            key = self._on_conflict
            existing = next((r for r in rows if r.get(key) == self._payload[key]), None)
            if existing is None:
                existing = self._store.with_defaults(self._table, dict(self._payload))
                rows.append(existing)
            else:
                existing.update(self._payload)
            return SimpleNamespace(data=[dict(existing)])
        if self._action == "delete":
            matched = self._matching()
            if self._table in ("brands", "generations"):
                # cleanup_deleted trigger (00025), also on the cascade from brands.
                ids = {r["id"] for r in matched}
                key = "id" if self._table == "generations" else "brand_id"
                cleanup = self._store.tables.setdefault("generation_cleanup", [])
                for g in self._store.tables.get("generations", []):
                    if g.get(key) in ids and all(c["generation_id"] != g["id"] for c in cleanup):
                        cleanup.append({"generation_id": g["id"], "brand_id": g["brand_id"], "files_removed_at": None})
            self._store.tables[self._table] = [r for r in rows if r not in matched]
            if self._table == "brands":
                # ON DELETE CASCADE from brands, as in the migrations.
                gone = {r["id"] for r in matched}
                for child in ("generations", "brand_kits", "provider_keys"):
                    if child in self._store.tables:
                        self._store.tables[child] = [
                            r for r in self._store.tables[child] if r.get("brand_id") not in gone
                        ]
            if self._table == "generations":
                # ON DELETE SET NULL on based_on_generation_id (00028); the kind stays.
                gone = {r["id"] for r in matched}
                for g in self._store.tables.get("generations", []):
                    if g.get("based_on_generation_id") in gone:
                        g["based_on_generation_id"] = None
            if self._table == "brands":
                # cancel_brand_charge_confirmations trigger in 00027.
                for c in self._store.tables.get("charge_confirmations", []):
                    if c["brand_id"] in gone and c["state"] in ("pending", "approved"):
                        c.update(state="cancelled", decided_at=_iso(_now()), pending_request=None)
            return SimpleNamespace(data=[dict(r) for r in matched])

        matched = [dict(r) for r in self._matching()]
        for column, desc in reversed(self._order):
            matched.sort(key=lambda r, c=column: r.get(c) or "", reverse=desc)
        if self._limit is not None:
            matched = matched[: self._limit]
        if self._single == "maybe":
            return SimpleNamespace(data=matched[0]) if matched else None
        if self._single == "single":
            if not matched:
                raise RuntimeError("no rows")
            return SimpleNamespace(data=matched[0])
        return SimpleNamespace(data=matched)


class _Rpc:
    def __init__(self, data):
        self._data = data

    def execute(self):
        return SimpleNamespace(data=self._data)


class FakeSupabase:
    def __init__(self):
        self.tables: dict[str, list[dict]] = {}
        self.url = "http://127.0.0.1:54321"
        self.buckets: dict[str, dict[str, bytes]] = {}
        self.signed_urls: list[tuple[str, str, int]] = []
        self.storage_download_error: Exception | None = None
        self.storage_calls_until_crash: int | None = None
        # Fail only uploads whose path ends with a suffix, e.g. ".preview.jpg".
        self.upload_errors_by_suffix: dict[str, Exception] = {}
        self.secrets: dict[str, str] = {}
        self.deleted_secrets: list[str] = []
        self.storage_remove_error: Exception | None = None
        self.storage_upload_error: Exception | None = None
        self.write_errors: dict[tuple[str, str], Exception] = {}
        # Called as hook(bucket, path) before every upload, e.g. to race a deletion.
        self.before_upload: list = []
        self.rpc_calls: list[str] = []
        self.storage = _Storage(self)

    def count_storage_call(self) -> None:
        """Simulate the process dying: raise once the call budget is spent."""
        if self.storage_calls_until_crash is None:
            return
        if self.storage_calls_until_crash <= 0:
            raise SimulatedCrash("process killed")
        self.storage_calls_until_crash -= 1

    def bucket(self, name: str) -> dict[str, bytes]:
        """The stored objects of one bucket, by path."""
        return self.buckets.setdefault(name, {})

    @property
    def files(self) -> dict[str, bytes]:
        """Objects in the public ``brand-assets`` bucket (logos)."""
        return self.bucket("brand-assets")

    def with_defaults(self, table, row):
        row.setdefault("id", str(uuid4()))
        row.setdefault("created_at", FIXED_TIMESTAMP)
        if table in ("brands", "brand_kits"):
            row.setdefault("updated_at", FIXED_TIMESTAMP)
        if table == "brands":
            row.setdefault("logo_path", None)
            row.setdefault("agent_access_enabled", False)
        return row

    def table(self, name):
        return _Query(self, name)

    def rpc(self, name, params):
        if name == "read_vault_secret":
            return _Rpc(self.secrets.get(params["secret_id"]))
        if name == "delete_vault_secret":
            self.deleted_secrets.append(params["secret_id"])
            return _Rpc(None)
        if name == "insert_vault_secret":
            secret_id = str(uuid4())
            self.secrets[secret_id] = params["secret"]
            return _Rpc(secret_id)
        if name == "reserve_generation_request":
            return _Rpc(self._reserve_generation_request(params))
        queue_rpc = getattr(self, f"_rpc_{name}", None)
        if queue_rpc is not None:
            self.rpc_calls.append(name)
            return _Rpc(queue_rpc(**params))
        raise NotImplementedError(name)

    # --- Generation queue: mirrors supabase/migrations/00020_generation_queue.sql

    rpc_calls: list

    def _generation(self, generation_id):
        return next(
            (g for g in self.tables.setdefault("generations", []) if g["id"] == str(generation_id)),
            None,
        )

    def _finish_request(self, generation_id, state):
        for r in self.tables.setdefault("generation_requests", []):
            if r["generation_id"] == str(generation_id) and r["state"] == "pending":
                r["state"] = state
                r["finished_at"] = _iso(_now())

    def _rpc_claim_generation(
        self, p_worker_id, p_lease_seconds, p_concurrency, p_web_reserved_slots, p_agent_max_wait_seconds
    ):
        now = _now()
        gens = self.tables.setdefault("generations", [])
        mine = [
            g for g in gens
            if g["status"] == "processing" and g.get("claimed_by") == p_worker_id
            and _ts(g.get("locked_until")) > now
        ]
        total, web = len(mine), sum(1 for g in mine if g.get("source") == "web")
        if total >= p_concurrency:
            return []
        aged_cutoff = now - timedelta(seconds=p_agent_max_wait_seconds)
        pending = [g for g in gens if g["status"] == "pending"]
        agent_ok = total < p_concurrency - p_web_reserved_slots
        aged = any(g.get("source") != "web" and _ts(g["created_at"]) < aged_cutoff for g in pending)
        web_ok = not aged or web < p_web_reserved_slots or agent_ok
        eligible = [
            g for g in pending
            if (g.get("source") == "web" and web_ok) or (g.get("source") != "web" and agent_ok)
        ]
        if not eligible:
            return []

        def rank(g):
            if g.get("source") != "web" and _ts(g["created_at"]) < aged_cutoff:
                tier = 0
            else:
                tier = 1 if g.get("source") == "web" else 2
            return (tier, _ts(g["created_at"]), g["id"])

        job = min(eligible, key=rank)
        job.update(
            status="processing",
            lease_id=str(uuid4()),
            locked_until=_iso(now + timedelta(seconds=p_lease_seconds)),
            claimed_by=p_worker_id,
            attempt_count=job.get("attempt_count", 0) + 1,
        )
        job.setdefault("dispatched_at", None)
        return [dict(job)]

    def _held(self, generation_id, lease_id):
        g = self._generation(generation_id)
        if g is None or g["status"] != "processing" or g.get("lease_id") != str(lease_id):
            return None
        return g

    def _rpc_heartbeat_generation(self, p_generation_id, p_lease_id, p_lease_seconds):
        g = self._held(p_generation_id, p_lease_id)
        if g is None:
            return False
        g["locked_until"] = _iso(_now() + timedelta(seconds=p_lease_seconds))
        return True

    def _rpc_cancel_agent_claim(self, p_generation_id, p_lease_id, p_reason):
        row = self._held(p_generation_id, p_lease_id)
        if not row or row.get("dispatched_at") or _ts(row["locked_until"]) <= _now():
            return False
        if row["source"] not in ("mcp", "api"):
            return False
        self._rpc_fail_generation(p_generation_id, p_lease_id, "CANCELLED_BEFORE_DISPATCH", p_reason)
        for req in self.tables["generation_requests"]:
            if req["generation_id"] == p_generation_id:
                req["refunded_at"] = _iso(_now())
        return True

    def _rpc_mark_generation_dispatched(self, p_generation_id, p_lease_id, p_key_id, p_vault_secret_id):
        g = self._held(p_generation_id, p_lease_id)
        if g is None or g.get("dispatched_at") is not None or _ts(g["locked_until"]) <= _now():
            return False
        if g.get("source") in ("mcp", "api"):
            req = next(r for r in self.tables["generation_requests"] if r["generation_id"] == g["id"])
            brand = next((b for b in self.tables["brands"] if b["id"] == g["brand_id"]), {})
            conn = next((c for c in self.tables.get("agent_connections", []) if c["id"] == req.get("agent_connection_id")), {})
            reason = None
            if not brand.get("agent_access_enabled") or brand.get("owner_user_id") != req["user_id"]:
                reason = "Brand unavailable"
            elif (conn.get("user_id") != req["user_id"] or conn.get("revoked_at") or not conn.get("spending_approved")
                  or not {"generations:read","generations:write"}.issubset(conn.get("scopes", []))):
                reason = "Agent permission withdrawn"
            elif g["logo_mode"] in ("watermark", "both") and not brand.get("logo_path"):
                reason = "Logo unavailable"
            elif not any(k["brand_id"] == g["brand_id"] and k["provider"] == g["provider"] and k["is_active"] for k in self.tables["provider_keys"]):
                reason = "No active Provider Key"
            if reason:
                self._rpc_cancel_agent_claim(g["id"], p_lease_id, reason)
                return False
        if not any(k["id"] == p_key_id and k["vault_secret_id"] == p_vault_secret_id and k["is_active"]
                   for k in self.tables["provider_keys"]):
            g.update(status="pending", lease_id=None, locked_until=None, claimed_by=None)
            return False
        g["dispatched_at"] = _iso(_now())
        return True

    def _settle(self, generation_id, lease_id, changes, state):
        g = self._held(generation_id, lease_id)
        if g is not None:
            g.update(changes, completed_at=_iso(_now()), lease_id=None, locked_until=None)
            self._finish_request(generation_id, state)
            self._queue_failed_cleanup(g)
            return True
        if self._generation(generation_id) is None:
            self._finish_request(generation_id, "failed")
        return False

    def _rpc_complete_generation(
        self, p_generation_id, p_lease_id, p_image_path, p_preview_path, p_provider_request_id,
        p_clean_image_path=None, p_clean_image_available=None,
    ):
        generation = self._generation(p_generation_id)
        if p_clean_image_available is None:
            # A worker from before 00029: only none and prompt images are known to be clean.
            p_clean_image_available = bool(generation) and generation.get("logo_mode") in ("none", "prompt")
        return self._settle(
            p_generation_id,
            p_lease_id,
            {
                "status": "succeeded",
                "image_path": p_image_path,
                "preview_path": p_preview_path,
                "provider_request_id": p_provider_request_id,
                "clean_image_path": p_clean_image_path,
                "clean_image_available": p_clean_image_path is not None or bool(p_clean_image_available),
            },
            "succeeded",
        )

    def _rpc_fail_generation(self, p_generation_id, p_lease_id, p_error_code, p_error_message, p_provider_request_id=None, p_provider_rate_limited=False):
        return self._settle(
            p_generation_id,
            p_lease_id,
            {"status": "failed", "provider_request_id": p_provider_request_id, "error_code": p_error_code, "error_message": (p_error_message or "")[:1000], "provider_rate_limited": p_provider_rate_limited},
            "failed",
        )

    def _rpc_recover_expired_generations(self, p_max_attempts=3):
        now = _now()
        recovered = []
        for g in self.tables.setdefault("generations", []):
            if g["status"] != "processing" or _ts(g.get("locked_until")) >= now:
                continue
            if g.get("dispatched_at") is not None:
                g.update(status="failed", error_code="PROVIDER_OUTCOME_UNKNOWN",
                         error_message="The provider may have generated and charged for this image, "
                         "but the result never arrived. Check your provider account before trying again.")
                outcome = "uncertain"
            elif g.get("attempt_count", 0) >= p_max_attempts:
                g.update(status="failed", error_code="WORKER_INTERRUPTED",
                         error_message="The generation was interrupted before it reached the provider. "
                         "Please try again.")
                outcome = "failed"
            else:
                g.update(status="pending", lease_id=None, locked_until=None, claimed_by=None)
                recovered.append({"generation_id": g["id"], "outcome": "requeued"})
                continue
            g.update(completed_at=_iso(now), lease_id=None, locked_until=None)
            self._finish_request(g["id"], "failed")
            self._queue_failed_cleanup(g)
            recovered.append({"generation_id": g["id"], "outcome": outcome})
        return recovered

    def _queue_failed_cleanup(self, g):
        """cleanup_failed trigger (00025): a dispatched Generation that failed may have left files."""
        if g["status"] != "failed" or g.get("dispatched_at") is None:
            return
        cleanup = self.tables.setdefault("generation_cleanup", [])
        if all(c["generation_id"] != g["id"] for c in cleanup):
            cleanup.append({"generation_id": g["id"], "brand_id": g["brand_id"], "files_removed_at": None})

    CLEANUP_SECOND_REMOVAL_AFTER = timedelta(minutes=10)

    def _rpc_due_generation_cleanup(self, p_limit=100):
        cutoff = _now() - self.CLEANUP_SECOND_REMOVAL_AFTER
        due = [
            c for c in self.tables.setdefault("generation_cleanup", [])
            if c.get("files_removed_at") is None or _ts(c["files_removed_at"]) <= cutoff
        ]
        due.sort(key=lambda c: (c.get("files_removed_at") is not None, c.get("files_removed_at") or "", c["generation_id"]))
        return [dict(c) for c in due[:p_limit]]

    def _rpc_record_generation_cleanup(self, p_generation_id):
        cleanup = self.tables.setdefault("generation_cleanup", [])
        cutoff = _now() - self.CLEANUP_SECOND_REMOVAL_AFTER
        for c in cleanup:
            if c["generation_id"] != p_generation_id:
                continue
            if c.get("files_removed_at") is not None and _ts(c["files_removed_at"]) <= cutoff:
                cleanup.remove(c)
            elif c.get("files_removed_at") is None:
                c["files_removed_at"] = _iso(_now())
            return
        return

    def _rpc_cancel_brand_generations(self, p_brand_id):
        gens = self.tables.setdefault("generations", [])
        cancelled = [
            g for g in gens
            if g["brand_id"] == str(p_brand_id) and g["status"] in ("pending", "processing")
            and g.get("dispatched_at") is None
        ]
        self.tables["generations"] = [g for g in gens if g not in cancelled]
        for g in cancelled:
            self._finish_request(g["id"], "failed")
        return len(cancelled)

    def _rpc_close_orphaned_generation_requests(self):
        ids = {g["id"] for g in self.tables.setdefault("generations", [])}
        orphans = [
            r["generation_id"] for r in self.tables.setdefault("generation_requests", [])
            if r["state"] == "pending" and r["generation_id"] not in ids
        ]
        for generation_id in orphans:
            self._finish_request(generation_id, "failed")
        return len(orphans)

    def _rpc_purge_generation_requests(self, p_retention=None):
        cutoff = _now() - timedelta(days=30)
        requests = self.tables.setdefault("generation_requests", [])
        keep = [r for r in requests if r["finished_at"] is None or _ts(r["finished_at"]) >= cutoff]
        purged = len(requests) - len(keep)
        requests[:] = keep
        return purged

    # --- Charge Confirmation: mirrors supabase/migrations/00027_charge_confirmation.sql and 00031

    @staticmethod
    def duplicate_charge_fingerprint(prompt, provider, platform_preset, logo_mode,
                                     based_on_kind=None, based_on_generation_id=None):
        """A Variation's or Edit's also covers the image it sends (00031)."""
        normalized = re.sub(r"\s+", " ", prompt.strip())
        inputs = [normalized, provider, platform_preset, logo_mode]
        if based_on_kind in ("variation", "edit") and based_on_generation_id is not None:
            inputs.append(based_on_generation_id)
        canonical = json.dumps(inputs, ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def record_uncertain_outcome(self, generation, user_id, recorded_at=None):
        """What the 00027 trigger does when a Generation becomes an Uncertain Outcome."""
        self.tables.setdefault("duplicate_charge_fingerprints", []).append({
            "generation_id": generation["id"],
            "user_id": user_id,
            "brand_id": generation["brand_id"],
            "fingerprint": self.duplicate_charge_fingerprint(
                generation["prompt"], generation["provider"],
                generation["platform_preset"], generation["logo_mode"],
                generation.get("based_on_kind"), generation.get("based_on_generation_id"),
            ),
            "recorded_at": _iso(recorded_at or _now()),
        })

    @staticmethod
    def _confirmation_ended_at(c):
        """charge_confirmation_ended_at in 00027."""
        if c["state"] in ("pending", "approved"):
            return _ts(c["expires_at"])
        return _ts(c["consumed_at"] if c["state"] == "consumed" else c["decided_at"])

    def _expire_confirmations(self, rows):
        """expire_charge_confirmations in 00027: expired as of expires_at."""
        for c in rows:
            if c["state"] in ("pending", "approved") and _ts(c["expires_at"]) <= _now():
                c.update(state="expired", decided_at=c["expires_at"], pending_request=None)

    def _confirmation_gate(self, p):
        """None to go ahead, or the outcome row that stops the reservation."""
        def stop(outcome, confirmation):
            return [{"outcome": outcome, "request_id": None, "generation_id": None,
                     "state": None, "confirmation_id": confirmation["id"] if confirmation else None}]

        # 00028: checked after recorded outcomes, before any approval is asked for or used.
        based_on, based_on_missing = None, False
        if p.get("p_based_on_generation_id"):
            based_on = next(
                (g for g in self.tables.get("generations", [])
                 if g["id"] == p["p_based_on_generation_id"] and g["brand_id"] == p["p_brand_id"]
                 and g["status"] in ("succeeded", "failed")),
                None,
            )
            based_on_missing = based_on is None
        # 00030: a Variation or Edit needs a succeeded source with a clean image.
        source_image_unavailable = (
            based_on is not None and p.get("p_based_on_kind") in ("variation", "edit")
            and not (based_on["status"] == "succeeded" and based_on.get("clean_image_available"))
        )

        confirmations = self.tables.setdefault("charge_confirmations", [])
        retention = _now() - timedelta(days=30)
        confirmations[:] = [
            c for c in confirmations
            if not (c["user_id"] == p["p_user_id"] and c["idempotency_key"] == p["p_idempotency_key"]
                    and self._confirmation_ended_at(c) < retention)
        ]
        confirmation = next(
            (c for c in confirmations
             if c["user_id"] == p["p_user_id"] and c["idempotency_key"] == p["p_idempotency_key"]),
            None,
        )
        if confirmation is not None:
            if (confirmation["request_fingerprint"] != p["p_fingerprint"]
                    or confirmation["agent_connection_id"] != p.get("p_agent_connection_id")):
                return stop("conflict", confirmation)
            self._expire_confirmations([confirmation])
            if confirmation["state"] == "declined":
                return stop("confirmation_declined", confirmation)
            if confirmation["state"] not in ("pending", "approved"):
                return stop("confirmation_expired", confirmation)
            if based_on_missing:
                return stop("BASED_ON_NOT_FOUND", None)
            if source_image_unavailable:
                return stop("SOURCE_IMAGE_UNAVAILABLE", None)
            if confirmation["state"] == "pending":
                return stop("confirmation_required", confirmation)
            confirmation.update(state="consumed", consumed_at=_iso(_now()))
            return None
        if based_on_missing:
            return stop("BASED_ON_NOT_FOUND", None)
        if source_image_unavailable:
            return stop("SOURCE_IMAGE_UNAVAILABLE", None)
        fingerprint = self.duplicate_charge_fingerprint(
            p["p_prompt"], p["p_provider"], p["p_platform_preset"], p["p_logo_mode"],
            p.get("p_based_on_kind"), p.get("p_based_on_generation_id"),
        )
        cutoff = _now() - timedelta(days=30)
        if based_on and based_on["status"] == "failed" and based_on.get("error_code") == "PROVIDER_OUTCOME_UNKNOWN":
            match = {"generation_id": based_on["id"]}  # always, whatever the inputs (00028)
        else:
            match = next(
                (f for f in self.tables.setdefault("duplicate_charge_fingerprints", [])
                 if f["user_id"] == p["p_user_id"] and f["brand_id"] == p["p_brand_id"]
                 and f["fingerprint"] == fingerprint and _ts(f["recorded_at"]) >= cutoff),
                None,
            )
        if match is None:
            return None
        confirmation = {
            "id": str(uuid4()),
            "user_id": p["p_user_id"],
            "agent_connection_id": p.get("p_agent_connection_id"),
            "idempotency_key": p["p_idempotency_key"],
            "request_fingerprint": p["p_fingerprint"],
            "argument_fingerprint": p.get("p_argument_fingerprint"),
            "brand_id": p["p_brand_id"],
            "uncertain_generation_id": match["generation_id"],
            "state": "pending",
            "pending_request": {
                "prompt": p["p_prompt"], "provider": p["p_provider"],
                "platform_preset": p["p_platform_preset"], "logo_mode": p["p_logo_mode"],
                "source": p["p_source"], "client_name": p.get("p_client_name"),
                "based_on_generation_id": p.get("p_based_on_generation_id"),
                "based_on_kind": p.get("p_based_on_kind"),
            },
            "created_at": _iso(_now()),
            "expires_at": _iso(_now() + timedelta(hours=24)),
            "decided_at": None,
            "consumed_at": None,
        }
        confirmations.append(confirmation)
        return stop("confirmation_required", confirmation)

    def _rpc_recorded_charge_confirmation_outcome(self, p_user, p_key, p_fingerprint, p_agent_connection_id):
        """recorded_charge_confirmation_outcome in 00028: read-only."""
        c = next(
            (c for c in self.tables.get("charge_confirmations", [])
             if c["user_id"] == p_user and c["idempotency_key"] == p_key),
            None,
        )
        if c is None or self._confirmation_ended_at(c) < _now() - timedelta(days=30):
            return []
        if (p_fingerprint not in (c["request_fingerprint"], c.get("argument_fingerprint"))
                or c["agent_connection_id"] != p_agent_connection_id):
            return [{"outcome": "conflict", "confirmation_id": c["id"]}]
        if c["state"] == "declined":
            return [{"outcome": "confirmation_declined", "confirmation_id": c["id"]}]
        if c["state"] in ("expired", "cancelled") or (
            c["state"] in ("pending", "approved") and _ts(c["expires_at"]) <= _now()
        ):
            return [{"outcome": "confirmation_expired", "confirmation_id": c["id"]}]
        return []

    def _rpc_decide_charge_confirmation(self, p_user, p_confirmation, p_approve):
        confirmation = next(
            (c for c in self.tables.setdefault("charge_confirmations", [])
             if c["id"] == str(p_confirmation) and c["user_id"] == str(p_user)),
            None,
        )
        if confirmation is not None:
            self._expire_confirmations([confirmation])
        if confirmation is None or confirmation["state"] == "cancelled":
            return "not_found"
        if confirmation["state"] != "pending":
            return confirmation["state"]
        state = "approved" if p_approve else "declined"
        confirmation.update(state=state, decided_at=_iso(_now()), pending_request=None)
        return state

    def _rpc_purge_charge_confirmations(self):
        now = _now()
        cutoff = now - timedelta(days=30)
        confirmations = self.tables.setdefault("charge_confirmations", [])
        self._expire_confirmations(confirmations)
        keep = [c for c in confirmations if self._confirmation_ended_at(c) >= cutoff]
        purged = len(confirmations) - len(keep)
        confirmations[:] = keep
        fingerprints = self.tables.setdefault("duplicate_charge_fingerprints", [])
        fingerprints[:] = [f for f in fingerprints if _ts(f["recorded_at"]) >= cutoff]
        return purged

    def _reserve_generation_request(self, p):
        """Mirrors reserve_generation_request in 00018, with the 00027 gate."""
        requests = self.tables.setdefault("generation_requests", [])
        cutoff = datetime.now(UTC) - timedelta(days=30)
        requests[:] = [
            r
            for r in requests
            if not (
                r["user_id"] == p["p_user_id"]
                and r["idempotency_key"] == p["p_idempotency_key"]
                and r["finished_at"] is not None
                and datetime.fromisoformat(r["finished_at"]) < cutoff
            )
        ]
        existing = next(
            (
                r
                for r in requests
                if r["user_id"] == p["p_user_id"] and r["idempotency_key"] == p["p_idempotency_key"]
            ),
            None,
        )
        if existing is not None:
            outcome = "replay" if existing["fingerprint"] == p["p_fingerprint"] else "conflict"
            return [
                {
                    "outcome": outcome,
                    "request_id": existing["id"],
                    "generation_id": existing["generation_id"],
                    "state": existing["state"],
                }
            ]
        owned = any(b["id"] == p["p_brand_id"] and b.get("owner_user_id") == p["p_user_id"]
                    for b in self.tables.get("brands", []))
        if not owned:
            return [{"outcome": "NOT_FOUND", "request_id": None, "generation_id": None,
                     "state": None, "confirmation_id": None}]
        stopped = self._confirmation_gate(p)
        if stopped is not None:
            return stopped
        generation_id = str(uuid4())
        consumed = next(
            (c for c in self.tables.get("charge_confirmations", [])
             if c["user_id"] == p["p_user_id"] and c["idempotency_key"] == p["p_idempotency_key"]
             and c["state"] == "consumed"),
            None,
        )
        argument_fingerprints = [p.get("p_argument_fingerprint")]
        if consumed is not None and consumed.get("argument_fingerprint") not in argument_fingerprints:
            argument_fingerprints.append(consumed.get("argument_fingerprint"))
        request = {
            "id": str(uuid4()),
            "user_id": p["p_user_id"],
            "idempotency_key": p["p_idempotency_key"],
            "fingerprint": p["p_fingerprint"],
            "argument_fingerprints": [f for f in argument_fingerprints if f is not None],
            "brand_id": p["p_brand_id"],
            "generation_id": generation_id,
            "state": "pending",
            "created_at": FIXED_TIMESTAMP,
            "finished_at": None,
        }
        requests.append(request)
        self.tables.setdefault("generations", []).append(
            {
                "id": generation_id,
                "brand_id": p["p_brand_id"],
                "prompt": p["p_prompt"],
                "provider": p["p_provider"],
                "model": p["p_model"],
                "platform_preset": p["p_platform_preset"],
                "width": p["p_width"],
                "height": p["p_height"],
                "logo_mode": p["p_logo_mode"],
                "status": "pending",
                "source": p["p_source"],
                "client_name": p.get("p_client_name"),
                "client_version": p.get("p_client_version"),
                "based_on_generation_id": p.get("p_based_on_generation_id"),
                "based_on_kind": p.get("p_based_on_kind"),
                "provider_request_id": None,
                "image_path": None,
                "error_code": None,
                "error_message": None,
                "created_at": FIXED_TIMESTAMP,
                "completed_at": None,
            }
        )
        return [
            {
                "outcome": "reserved",
                "request_id": request["id"],
                "generation_id": generation_id,
                "state": "pending",
            }
        ]


def patch_everywhere(monkeypatch, name, value):
    """Replace ``name`` in every loaded ``app`` module that imported it.

    Lets tests swap a boundary (the Supabase client, a provider call) without
    knowing which internal module currently holds the reference.
    """
    for module_name, module in list(sys.modules.items()):
        if (module_name == "app" or module_name.startswith("app.")) and hasattr(module, name):
            monkeypatch.setattr(module, name, value)
