from fastapi.testclient import TestClient
from app.main import app


def test_investigation_approval_lifecycle():
    with TestClient(app) as client:
        start = client.post(
            "/investigate",
            json={"question": "Why did GPU cloud spend spike in late November?"},
        )
        assert start.status_code == 200
        body = start.json()
        thread_id = body["thread_id"]
        assert body["status"] == "awaiting_approval"
        assert body["alert_sent"] is False
        assert body["pending_approval"] is not None

        fetched = client.get(f"/investigate/{thread_id}")
        assert fetched.status_code == 200
        assert fetched.json()["thread_id"] == thread_id

        approved = client.post(
            f"/investigate/{thread_id}/approve",
            json={"approved": True, "reviewer_note": "Verified in pytest"},
        )
        assert approved.status_code == 200
        approved_body = approved.json()
        assert approved_body["status"] == "completed"
        assert approved_body["alert_sent"] is True
        assert approved_body["pending_approval"] is None

        duplicate = client.post(
            f"/investigate/{thread_id}/approve",
            json={"approved": True, "reviewer_note": ""},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"] == "No approval pending"


def test_sse_stream():
    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/investigate/stream",
            json={"question": "Why did GPU cloud spend spike in late November?"},
        ) as response:
            assert response.status_code == 200
            assert "text/event-stream" in response.headers["content-type"]

            lines = list(response.iter_lines())
            events = [line for line in lines if line.startswith("event:")]
            data_frames = [line for line in lines if line.startswith("data:")]
            assert len(events) > 0
            assert len(data_frames) == len(events)