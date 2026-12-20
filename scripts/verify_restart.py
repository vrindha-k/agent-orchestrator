"""Verify durable approvals and memory by restarting the local demo's API and worker."""

import subprocess
import time

import httpx


def wait(client, path, predicate, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = client.get(path)
            if response.is_success:
                result = response.json()
                if predicate(result):
                    return result
        except httpx.TransportError:
            pass
        time.sleep(0.3)
    raise TimeoutError(path)


def main():
    with httpx.Client(
        base_url="http://127.0.0.1:8020",
        headers={"Authorization": "Bearer conductor-demo"},
    ) as client:
        memory = (
            client.post(
                "/api/memory",
                json={
                    "content": "For inventory reviews, include change by business region.",
                    "category": "preference",
                },
            )
            .raise_for_status()
            .json()
        )
        job = (
            client.post(
                "/api/workflows",
                json={
                    "objective": "Analyze sales data and validate regional performance using company policy.",
                    "approval": True,
                },
            )
            .raise_for_status()
            .json()
        )
        path = "/api/workflows/" + job["id"]
        before = wait(client, path, lambda row: row["status"] == "awaiting_approval")
        prior = [
            row["data"]["id"]
            for row in before["events"]
            if row["kind"] == "task" and row["data"]["status"] == "completed"
        ]
        assert prior, "Approval must follow upstream work"
        subprocess.run(
            ["docker", "compose", "restart", "backend", "worker"], check=True
        )
        wait(client, "/ready", lambda row: row["ok"])
        paused = wait(client, path, lambda row: row["status"] == "awaiting_approval")
        assert paused["events"] == before["events"]
        memories = (
            client.get("/api/memory", params={"q": "inventory reviews business region"})
            .raise_for_status()
            .json()
        )
        assert any(row["id"] == memory["id"] for row in memories)
        entry = next(
            row
            for row in client.get("/api/approvals").raise_for_status().json()
            if row["workflow"] == job["id"] and row["status"] == "pending"
        )
        decision = {"action": "approve", "approval_id": entry["id"]}
        client.post(path + "/decision", json=decision).raise_for_status()
        client.post(path + "/decision", json=decision).raise_for_status()
        done = wait(client, path, lambda row: row["status"] == "completed")
        after = [
            row["data"]["id"]
            for row in done["events"]
            if row["kind"] == "task" and row["data"]["status"] == "completed"
        ]
        assert all(after.count(task) == 1 for task in prior)
        assert "validation" in after
        assert (
            client.delete("/api/memory/" + memory["id"])
            .raise_for_status()
            .json()["deleted"]
        )
        print(
            "Verified PostgreSQL checkpoint resume, idempotent approval, prior task preservation, and persistent semantic memory"
        )


if __name__ == "__main__":
    main()
