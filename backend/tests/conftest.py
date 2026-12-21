import os

import pytest
from fastapi.testclient import TestClient

# Set required env vars before importing the app
os.environ.setdefault("SUPABASE_URL", "http://127.0.0.1:54321")
os.environ.setdefault("SUPABASE_SECRET_KEY", "test-secret-key")
os.environ.setdefault("CLERK_ISSUER", "https://clerk.example.com")
os.environ.setdefault(
    "CLERK_AUTHORIZED_PARTIES",
    "http://localhost:3000,http://localhost:3001",
)
# Tests step the queue worker themselves; never start the background loop.
os.environ.setdefault("GENERATION_WORKER_ENABLED", "false")

from app.main import app
from app.services import generation_queue, generation_worker


@pytest.fixture(autouse=True)
def inline_generation_worker(monkeypatch):
    """Run queued work to completion as soon as it is enqueued.

    Deterministic stand-in for the background worker loop, so a web generate
    request sees its outcome without timing. Tests that step the worker
    themselves replace the listener.
    """
    monkeypatch.setattr(generation_worker, "LOCAL_STEP_DELAYS", (0, 0))
    worker = generation_worker.Worker(worker_id="inline-test-worker")
    generation_queue.set_enqueue_listener(worker.run_until_idle)
    try:
        yield worker
    finally:
        generation_queue.set_enqueue_listener(None)
        worker.close()


@pytest.fixture
def client():
    return TestClient(app)
