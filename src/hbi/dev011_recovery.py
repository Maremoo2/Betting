"""Local-only resumable DEV-011 original recovery, never a production state writer.

Offset pages are observations, not a snapshot. Retain their exact bytes and all
eligible identities, even after a failed scan. Only two independently valid full
scans with equal selected identities reconcile the retained provider universe
as of those scans; previously observed originals remain in the historical registry. No new scheduler or storage service.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, Self
from urllib.parse import urlencode
from zipfile import BadZipFile, ZipFile

from .dev011_coverage import KIND, SCHEMA, SHA256, checked_zip, finalize, plan, sha
from .mvp016_inventory_guard import OUTAGE_REASON, guard

PAGE_SIZE = 100
RESERVE = 100
SOURCE_KIND = re.compile(
    r"(collector-handoff|pit003a-collector-evidence|pit003a-source-receipts|pit003a-attestations)-([0-9]+)\Z"
)


def clock() -> str:
    return datetime.now(UTC).isoformat()


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class APIError(RuntimeError):
    """Sanitized transport failure; never log tokens or signed download URLs."""


class Deferred(RuntimeError):
    """The current window has insufficient API headroom."""


class Transport(Protocol):
    def get(self, endpoint: str) -> bytes: ...


class GitHubCLI:
    def get(self, endpoint: str) -> bytes:
        try:
            proc = subprocess.run(
                ["gh", "api", "--method", "GET", endpoint],
                capture_output=True, timeout=120, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise APIError(type(exc).__name__) from exc
        if proc.returncode:
            match = re.search(rb"HTTP (\d{3})", proc.stderr)
            raise APIError("HTTP_" + match[1].decode() if match else "GITHUB_GET_FAILED")
        return proc.stdout


class Budget:
    """Count rate probes as well as data GETs; keep existing 100-call headroom."""

    def __init__(self, transport: Transport, limit: int):
        if type(limit) is not int or limit < 0:
            raise ValueError("INVALID_API_WINDOW")
        self.transport, self.limit, self.calls = transport, limit, 0
        self.data_calls = 0

    def get(self, endpoint: str) -> bytes:
        if self.calls + 2 > self.limit:
            raise Deferred("LOCAL_API_WINDOW_EXHAUSTED")
        self.calls += 1
        try:
            remaining = json.loads(self.transport.get("rate_limit"))["resources"]["core"]["remaining"]
        except (APIError, ValueError, KeyError, TypeError) as exc:
            raise Deferred("DEV011_API_BUDGET_UNVERIFIED") from exc
        if type(remaining) is not int or remaining < RESERVE + 1:
            raise Deferred("DEV011_API_BUDGET_RESERVED_FOR_LIVE_STATE")
        self.calls += 1
        self.data_calls += 1
        return self.transport.get(endpoint)


class Recovery:
    """One local writer; checkpoint commits after every observation/download.

    The separate SQLite lock is released automatically on process death. Raw
    pages and ZIPs are content-addressed files, never rewritten. The database
    contains recovery metadata only; it is not the canonical HBI database.
    """

    def __init__(self, root: Path, repository: str):
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
            raise ValueError("INVALID_REPOSITORY")
        if root.is_symlink():
            raise ValueError("RECOVERY_ROOT_SYMLINK")
        self.root, self.repository = root, repository
        root.mkdir(parents=True, exist_ok=True)
        self.lock = sqlite3.connect(root / "writer-lock.sqlite", timeout=0)
        try:
            self.lock.execute("BEGIN IMMEDIATE")
            self.db = sqlite3.connect(root / "recovery.sqlite")
            self.db.execute("CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
            row = self.db.execute("SELECT body FROM checkpoint WHERE id=1").fetchone()
            self.state = json.loads(row[0]) if row else {
                "schema": 1, "repository": repository, "entries": {}, "issues": [],
                "scan": [], "scan_receipts": [], "previous_valid": None,
                "reconciled": None, "last_scan_error": None, "windows": [],
            }
            if self.state["repository"] != repository or self.state["schema"] != 1:
                raise ValueError("RECOVERY_SCOPE_MISMATCH")
            self.save()
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            self.lock.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        self.db.close()
        self.lock.close()

    def save(self) -> None:
        self.db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1, ?)",
                        (canonical(self.state).decode(),))
        self.db.commit()

    def blob(self, raw: bytes) -> str:
        digest = sha(raw)
        path = self.root / "sha256" / digest[:2] / digest
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.is_symlink():
            if path.is_symlink() or sha(path.read_bytes()) != digest:
                raise ValueError("CACHED_BLOB_CHANGED")
        else:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                name = temp.name
                temp.write(raw)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(name, path)
        return digest

    def path(self, digest: str) -> Path:
        if SHA256.fullmatch(digest) is None:
            raise ValueError("INVALID_BLOB_REFERENCE")
        return self.root / "sha256" / digest[:2] / digest

    def read_blob(self, digest: str) -> bytes:
        path = self.path(digest)
        raw = path.read_bytes()
        if path.is_symlink() or sha(raw) != digest:
            raise ValueError("CACHED_BLOB_CHANGED")
        return raw

    def issue(self, reason: str, **details: object) -> None:
        event = {"reason": reason, **details}
        if event not in self.state["issues"]:
            self.state["issues"].append(event)
        self.state["reconciled"] = None

    def observe(self, page: dict, receipt: dict, *, source_only: bool = False) -> None:
        """Discovery only: same inclusion rule as plan, no claim of completeness."""
        if not isinstance(page, dict) or not isinstance(page.get("artifacts"), list):
            raise ValueError("ARTIFACT_PAGE_INVALID")  # noqa: TRY004
        entries = self.state.setdefault("source_entries", {}) if source_only else self.state["entries"]
        pattern = SOURCE_KIND if source_only else KIND
        for item in page["artifacts"]:
            if not isinstance(item, dict):
                self.issue("ARTIFACT_ROW_INVALID")
                continue
            aid = item.get("id")
            known = entries.get(str(aid)) if type(aid) is int else None
            match = pattern.fullmatch(str(item.get("name", "")))
            parent = item.get("workflow_run") or {}
            if not match or not isinstance(parent, dict) or parent.get("head_branch") != "main":
                if known is not None:
                    known["status"] = "CONFLICT"
                    self.issue("CONTRADICTORY_ARTIFACT_IDENTITY", artifact_id=aid)
                continue
            run = parent.get("id")
            if type(aid) is not int or aid <= 0 or type(run) is not int or run != int(match[2]):
                self.issue("ELIGIBLE_IDENTITY_INVALID", name=item.get("name"))
                continue
            digest = item.get("digest")
            if digest is not None and (not isinstance(digest, str) or not digest.startswith("sha256:")
                                       or SHA256.fullmatch(digest[7:]) is None):
                self.issue("ORIGINAL_ARTIFACT_DIGEST_INVALID", artifact_id=aid)
                continue
            key = str(aid)
            kind = match[1] if source_only else ("model" if match[1] == "bet-mvp-shadow" else "result")
            identity = {"artifact_id": aid, "source_run_id": run, "name": item["name"],
                        "kind": kind,
                        "created_at": item.get("created_at")}
            existing = entries.get(key)
            if existing is None:
                entries[key] = {**identity, "archive_digest": digest,
                                "expired": item.get("expired") is True, "status": "PENDING",
                                "attempts": 0, "first_receipt": receipt, "last_receipt": receipt,
                                "absent": False}
                self.state["reconciled"] = None
            else:
                if (any(existing[k] != v for k, v in identity.items())
                        or (digest is not None and existing["archive_digest"] not in (None, digest))
                        or (existing["expired"] and item.get("expired") is not True)):
                    existing["status"] = "CONFLICT"
                    self.issue("CONTRADICTORY_ARTIFACT_IDENTITY", artifact_id=aid)
                elif existing["archive_digest"] is None and digest is not None:
                    existing["archive_digest"] = digest
                    if existing["status"] == "UNPINNED":
                        existing["status"] = "PENDING"
                    self.state["reconciled"] = None
                if item.get("expired") is True and not existing["expired"]:
                    self.state["reconciled"] = None
                existing["expired"] = existing["expired"] or item.get("expired") is True
                existing["last_receipt"] = receipt
                existing["absent"] = False
            row = entries[key]
            if (receipt.get("basis") == "GITHUB_GET" and row["status"] != "CONFLICT"
                    and digest == row["archive_digest"]):
                # Imported pages are discovery hints only. Preserve the direct
                # receipt that actually pins the artifact, including after expiry.
                row["identity_receipt"] = receipt
            if row["expired"] and row["status"] not in {"VERIFIED", "CONFLICT", "CORRUPT"}:
                row["status"] = "EXPIRED"
        # Existing export paths are run/kind-scoped, so multiple IDs are ambiguous.
        by_slot: dict[tuple[int, str], list[dict]] = {}
        for row in entries.values():
            by_slot.setdefault((row["source_run_id"], row["kind"]), []).append(row)
        for slot, rows in by_slot.items():
            if len(rows) > 1:
                for row in rows:
                    row["status"] = "CONFLICT"
                self.issue("MULTIPLE_ORIGINALS_FOR_RUN_KIND", run=slot[0], kind=slot[1])
        self.save()

    def seed(self, raw: bytes) -> None:
        """Import a prior capture for discovery only; never attest pasted pages."""
        digest = self.blob(raw)
        pages = json.loads(raw)
        if not isinstance(pages, list):
            raise ValueError("ARTIFACT_PAGES_MISSING")  # noqa: TRY004
        self.state["reconciled"] = None
        self.state["previous_valid"] = None
        for index, page in enumerate(pages, 1):
            self.observe(page, {"sha256": digest, "page": index, "basis": "IMPORTED_CAPTURE"})
        self.save()

    def scan_page(self, budget: Budget, *, head_only: bool = False) -> None:
        number = 1 if head_only else len(self.state["scan"]) + 1
        endpoint = f"repos/{self.repository}/actions/artifacts?per_page={PAGE_SIZE}&page={number}"
        self.state["reconciled"] = None
        self.save()
        raw = budget.get(endpoint)
        observed_at = clock()
        digest = self.blob(raw)
        page = json.loads(raw)
        receipt = {"sha256": digest, "endpoint": endpoint, "observed_at_utc": observed_at,
                   "page": number, "basis": "GITHUB_GET"}
        self.observe(page, receipt)
        if head_only:
            return
        self.state["reconciled"] = None
        self.state["scan"].append(digest)
        self.state["scan_receipts"].append(receipt)
        self.save()
        expected = page.get("total_count")
        if type(expected) is not int or expected < 0:
            self.finish_scan()
        else:
            # A short/empty intermediate page is not evidence of reaching the end.
            # Continue to the largest reported total, preserving incomplete pages.
            self.state["scan_target"] = max(self.state.get("scan_target", 0), expected)
            self.save()
            if number * PAGE_SIZE >= self.state["scan_target"]:
                self.finish_scan()

    def finish_scan(self) -> None:
        """Validate all original pages, retain any discovered IDs on failure."""
        hashes = self.state["scan"]
        try:
            pages = [json.loads(self.read_blob(h)) for h in hashes]
            raw = canonical(pages)
            report = plan(pages, current_run_id=0, inventory_sha=self.blob(raw))
        except (ValueError, TypeError, AttributeError, OSError) as exc:
            self.state["last_scan_error"] = str(exc)
            self.state["previous_valid"] = None
            self.state["reconciled"] = None
        else:
            selected = report["selected_artifacts"]
            ids = {str(x["artifact_id"]) for x in selected}
            entries = self.state["entries"]
            signature = sha(canonical(selected))
            old = self.state["previous_valid"]
            for key, row in entries.items():
                row["absent"] = key not in ids
                if row["absent"] and row["status"] in {"PENDING", "UNAVAILABLE", "UNPINNED"}:
                    row["status"] = "UNAVAILABLE"
                    row["last_error"] = "MISSING_FROM_VALID_INVENTORY"
            current = {"manifest": report, "signature": signature, "observed_at_utc": clock(),
                       "page_receipts": self.state["scan_receipts"]}
            if old and old["signature"] == signature and not self.state["issues"]:
                self.state["reconciled"] = {**current, "prior_inventory_sha256":
                                             old["manifest"]["github_artifact_inventory_sha256"],
                                             "prior_page_receipts": old["page_receipts"]}
            self.state["previous_valid"] = current
            self.state["last_scan_error"] = None
        # Save receipts from every sweep, including inconsistent ones.
        self.state.setdefault("scan_history", []).append({
            "pages": self.state["scan_receipts"], "error": self.state["last_scan_error"],
            "finished_at_utc": clock(),
        })
        self.state["scan"] = []
        self.state["scan_receipts"] = []
        self.state["scan_target"] = 0
        self.save()

    def window_pages(
        self, budget: Budget, endpoint: str, query: dict, key: str
    ) -> tuple[dict[int, tuple[dict, dict]], list[dict]]:
        items: dict[int, tuple[dict, dict]] = {}
        receipts = []
        expected = None
        number = 1
        while True:
            url = f"{endpoint}?{urlencode({**query, 'per_page': PAGE_SIZE, 'page': number})}"
            raw = budget.get(url)
            receipt = {"sha256": self.blob(raw), "endpoint": url, "observed_at_utc": clock(),
                       "page": number, "basis": "GITHUB_GET"}
            page = json.loads(raw)
            if not isinstance(page, dict):
                raise TypeError("WINDOW_PAGE_INVALID")
            total, rows = page.get("total_count"), page.get(key)
            if (type(total) is not int or total < 0 or not isinstance(rows, list)
                    or (expected is not None and total != expected)
                    or (key == "workflow_runs" and total >= 1000)
                    or len(rows) != min(PAGE_SIZE, max(0, total - (number - 1) * PAGE_SIZE))):
                raise ValueError("WINDOW_PAGINATION_INCOMPLETE")
            expected = total
            receipts.append(receipt)
            for row in rows:
                if not isinstance(row, dict):
                    raise TypeError("WINDOW_ROW_INVALID")
                identity = row.get("id")
                if type(identity) is not int or identity <= 0 or identity in items:
                    raise ValueError("WINDOW_DUPLICATE_OR_INVALID_ID")
                items[identity] = (row, receipt)
            if len(items) == expected:
                return items, receipts
            number += 1

    def sync_window(
        self, transport: Transport, *, max_calls: int, workflow_id: int, start: str, end: str
    ) -> dict:
        # Inclusive provider bounds, at whole-second precision. An uncompleted
        # run can still publish another artifact, so it cannot seal a window.
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        lower, upper = (datetime.strptime(value, fmt).replace(tzinfo=UTC) for value in (start, end))
        if (workflow_id <= 0 or lower.year < 2026 or lower > upper
                or upper >= datetime.now(UTC) or upper - lower >= timedelta(days=1)):
            raise ValueError("INVALID_CLOSED_WORKFLOW_WINDOW")
        base = f"repos/{self.repository}/actions"
        query = {"branch": "main", "created": f"{start}..{end}"}
        run_fields = ("id", "workflow_id", "run_attempt", "status", "conclusion", "created_at",
                      "head_branch", "head_sha", "path")
        artifact_fields = ("id", "name", "digest", "expired", "created_at", "expires_at", "workflow_run")
        budget = Budget(transport, max_calls)
        window_key = f"{workflow_id}:{start}:{end}"
        previous = self.state.get("closed_workflow_windows", {}).get(window_key)
        # A window is not a fresh global inventory. Invalidate prior global
        # readiness before any GET, including a deferred or interrupted scan.
        # Keep every original, raw receipt and historical scan record intact.
        self.state["reconciled"] = None
        self.state["previous_valid"] = None
        self.save()
        reason = "WINDOW_COMPLETE"
        downloaded = []
        inventory = None
        try:
            snapshots = []
            for _ in range(2):
                runs, receipts = self.window_pages(
                    budget, f"{base}/workflows/{workflow_id}/runs", query, "workflow_runs"
                )
                artifacts = {}
                for run_id, (run, _) in sorted(runs.items()):
                    created = datetime.strptime(run["created_at"], fmt).replace(tzinfo=UTC)
                    if (run.get("workflow_id") != workflow_id or run.get("head_branch") != "main"
                            or run.get("status") != "completed" or not lower <= created <= upper
                            or type(run.get("run_attempt")) is not int or run["run_attempt"] < 1):
                        raise ValueError("WINDOW_RUN_IDENTITY_INVALID_OR_OPEN")
                    listed, evidence = self.window_pages(
                        budget, f"{base}/runs/{run_id}/artifacts", {}, "artifacts"
                    )
                    receipts.extend(evidence)
                    for aid, (artifact, receipt) in listed.items():
                        parent = artifact.get("workflow_run") or {}
                        if (aid in artifacts or parent.get("id") != run_id
                                or parent.get("head_branch") != "main"
                                or parent.get("head_sha") != run.get("head_sha")):
                            raise ValueError("WINDOW_ARTIFACT_PARENT_MISMATCH")
                        match = (KIND.fullmatch(str(artifact.get("name", "")))
                                 or SOURCE_KIND.fullmatch(str(artifact.get("name", ""))))
                        if match and int(match[2]) != run_id:
                            raise ValueError("WINDOW_TARGET_NAME_RUN_MISMATCH")
                        artifacts[aid] = (artifact, receipt)
                signature = sha(canonical([
                    [[r.get(field) for field in run_fields] for r, _ in
                     (runs[n] for n in sorted(runs))],
                    [[r.get(field) for field in artifact_fields] for r, _ in
                     (artifacts[n] for n in sorted(artifacts))],
                ]))
                snapshots.append((signature, receipts))
            if snapshots[0][0] != snapshots[1][0]:
                raise ValueError("WINDOW_INVENTORY_READBACK_CHANGED")
            selected = [aid for aid, (item, _) in sorted(artifacts.items())
                        if KIND.fullmatch(str(item.get("name", "")))]
            sources = [aid for aid, (item, _) in sorted(artifacts.items())
                       if SOURCE_KIND.fullmatch(str(item.get("name", "")))]
            run_ids = set(runs) | set(previous["runs"] if previous else [])
            visible = set(selected) | set(sources)
            for row in self.recovery_rows():
                if row["source_run_id"] in run_ids and row["artifact_id"] not in visible:
                    row["absent"] = True
                    self.issue("ORIGINAL_ABSENT_FROM_CLOSED_WINDOW", artifact_id=row["artifact_id"],
                               run=row["source_run_id"], window=window_key)
            for aid in selected:
                item, receipt = artifacts[aid]
                self.observe({"artifacts": [item]}, receipt)
            for aid in sources:
                item, receipt = artifacts[aid]
                self.observe({"artifacts": [item]}, receipt, source_only=True)
            inventory = {
                "source_artifacts": sources, "workflow_id": workflow_id, "start": start, "end": end, "runs": sorted(runs),
                "artifact_count": len(artifacts), "selected_artifacts": selected,
                "signature": snapshots[0][0], "receipts": [evidence for _, evidence in snapshots],
            }
            self.state.setdefault("closed_workflow_windows", {})[window_key] = inventory
            self.save()
            self.verify_cache()
            queue = [self.state["entries"][str(aid)] for aid in selected if str(aid) in self.state["entries"]]
            queue.extend(self.state["source_entries"][str(aid)] for aid in sources
                         if str(aid) in self.state.get("source_entries", {}))
            for row in queue:
                if row["status"] in {"PENDING", "UNAVAILABLE"} and not row["expired"]:
                    self.recover_one(budget, row)
                    if row["status"] == "VERIFIED":
                        downloaded.append(row["artifact_id"])
        except (Deferred, APIError) as exc:
            reason = str(exc)
        result = {"window": window_key, "terminal": reason, "data_gets": budget.data_calls,
                  "verified_downloads": downloaded,
                  "inventory": inventory,
                  "progress": self.report()}
        return result

    def sync_scheduled(self, transport: Transport, *, max_calls: int) -> dict:
        """Alternate a recent window with the historical cursor, rechecking old attempts."""
        workflow = 401680811  # Betting CORE-003 shadow pilot.
        if self.repository.casefold() != "maremoo2/betting":
            raise ValueError("SCHEDULED_RECOVERY_REPOSITORY_MISMATCH")
        floor = datetime(2026, 11, 2, tzinfo=UTC)  # First exact-name producer in main history.
        interval = timedelta(minutes=30)
        now = datetime.now(UTC)
        latest = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0) - 2 * interval
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        schedule = self.state.setdefault("scheduled_window", {"cursor": floor.strftime(fmt)})
        historical = bool(schedule.get("historical_next", True))
        cursor = datetime.strptime(schedule["cursor"], fmt).replace(tzinfo=UTC)
        start = min(cursor, latest) if historical else latest
        span = schedule.get("historical_span", 1800) if historical else 1800
        end = start + timedelta(seconds=span - 1)
        try:
            result = self.sync_window(
                transport, max_calls=max_calls, workflow_id=workflow,
                start=start.strftime(fmt), end=end.strftime(fmt),
            )
        except ValueError as exc:
            # Closed but unstable windows remain queued and retain prior evidence.
            if not str(exc).startswith("WINDOW_"):
                raise
            result = {"terminal": str(exc), "inventory": None}
        if historical and result["inventory"] is not None:
            schedule["cursor"] = (end + timedelta(seconds=1) if start < latest else floor).strftime(fmt)
            schedule.pop("historical_span", None)
        elif historical and result["terminal"] == "LOCAL_API_WINDOW_EXHAUSTED" and span > 1:
            schedule["historical_span"] = span // 2
        schedule["historical_next"] = not historical
        self.save()
        return {"terminal": result["terminal"], "start": start.strftime(fmt), "end": end.strftime(fmt),
                "verified_inventory": result["inventory"] is not None,
                "historical_cursor": schedule["cursor"], "progress": self.report()}

    def export_subset(self, target: Path) -> dict:
        """Stage original-backed inputs for DEV-009 with explicitly incomplete coverage."""
        progress = self.report()
        target.mkdir(parents=True, exist_ok=False)
        models, results = target / "models", target / "results"
        models.mkdir()
        results.mkdir()
        report = {"schema": SCHEMA, "authority": "READ_ONLY_RESEARCH", "bet_authority": False,
                  "coverage_complete": False, "persistent_recovery_ready": False,
                  "all_ever_produced_originals_proven": False, "historical_denominator": None,
                  "coverage_scope": "VERIFIED_RECOVERY_SUBSET_ONLY",
                  "selected_artifacts": [], "missing_originals": []}
        missing = []
        cached = {}
        for row in sorted(self.state["entries"].values(), key=lambda row: row["artifact_id"]):
            try:
                entry = self.historical_entry(row) if row.get("identity_receipt") else None
            except (OSError, ValueError) as exc:
                self.issue("HISTORICAL_IDENTITY_RECEIPT_UNVERIFIABLE", artifact_id=row["artifact_id"])
                missing.append({"artifact_id": row["artifact_id"], "reason": str(exc)})
                continue
            if entry is None or row["status"] != "VERIFIED":
                missing.append({"artifact_id": row["artifact_id"], "source_run_id": row["source_run_id"],
                                "reason": row["status"] if entry else "IDENTITY_NOT_ATTESTED"})
                continue
            entry["identity_receipt"] = row["identity_receipt"]
            entry["provider_inventory_present"] = not row["absent"] and not row["expired"]
            original = self.path(row["zip_sha256"])
            dest = (models if row["kind"] == "model" else results) / str(row["source_run_id"])
            dest.mkdir()
            with ZipFile(original) as bundle:
                bundle.extractall(dest)
            cached[row["artifact_id"]] = original
            report["selected_artifacts"].append(entry)
        report = finalize(report, models_root=models, results_root=results,
                          verified_cached_archives=cached)
        report["missing_originals"].extend(missing)
        report["missing_originals"].append({"reason": "FULL_HISTORICAL_COVERAGE_UNKNOWN"})
        report["coverage_complete"] = False
        report["status"] = "INCOMPLETE_ORIGINAL_COVERAGE"
        (target / "manifest.json").write_bytes(canonical(report) + b"\n")
        self.save()
        return {"originals_staged": len(cached), "verified_model_indexes": sum(
            row["kind"] == "model" and row["status"] == "ORIGINAL_INDEX_AVAILABLE"
            for row in report["selected_artifacts"]), "progress": progress}

    def recover_one(self, budget: Budget, row: dict) -> None:
        pin = row["archive_digest"]
        if not pin:
            row["status"] = "UNPINNED"
            self.save()
            return
        # Do not open any out-of-scope 2025 archive. Keep it explicitly blocked.
        created = row.get("created_at")
        if not isinstance(created, str) or re.match(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T", created) is None or created[:4] < "2026":
            row["status"] = "SCOPE_BLOCKED"
            self.save()
            return
        endpoint = f"repos/{self.repository}/actions/artifacts/{row['artifact_id']}/zip"
        try:
            raw = budget.get(endpoint)
        except APIError as exc:
            row["status"] = "UNAVAILABLE"
            row["attempts"] += 1
            row["last_error"] = str(exc)
            self.save()
            if str(exc) in {"HTTP_403", "HTTP_429"}:
                raise Deferred("DEV011_DOWNLOAD_RATE_LIMIT") from exc
            return
        row["attempts"] += 1
        row["last_download"] = {"endpoint": endpoint, "sha256": self.blob(raw),
                                "observed_at_utc": clock()}
        digest = row["last_download"]["sha256"]
        try:
            checked_zip(self.path(digest), pin[7:])
        except (OSError, ValueError, BadZipFile, RuntimeError) as exc:
            row["status"] = "CORRUPT"
            row["last_error"] = type(exc).__name__ + ":" + str(exc)
        else:
            row["status"] = "VERIFIED"
            row["zip_sha256"] = digest
            row.pop("last_error", None)
        self.save()

    def recovery_rows(self) -> list[dict]:
        return [*self.state["entries"].values(), *self.state.get("source_entries", {}).values()]

    def verify_cache(self) -> None:
        for row in self.recovery_rows():
            if row["status"] == "VERIFIED":
                try:
                    if row["archive_digest"] != "sha256:" + row["zip_sha256"]:
                        raise ValueError("ORIGINAL_PIN_CHANGED")
                    checked_zip(self.path(row["zip_sha256"]), row["zip_sha256"])
                except (OSError, ValueError, BadZipFile, RuntimeError):
                    row["status"] = "CORRUPT"
                    row["last_error"] = "CACHED_ORIGINAL_CHANGED"
        self.save()

    def sync(self, transport: Transport, *, max_calls: int, scan_pages: int) -> dict:
        if type(scan_pages) is not int or scan_pages < 0:
            raise ValueError("INVALID_SCAN_WINDOW")
        budget = Budget(transport, max_calls)
        stopped = "WINDOW_COMPLETE"
        try:
            # Head refresh detects newly visible IDs while a historical scan resumes.
            if scan_pages and self.state["scan"]:
                self.scan_page(budget, head_only=True)
            for _ in range(scan_pages):
                self.scan_page(budget)
                if not self.state["scan"]:
                    break  # At most one complete sweep per invocation.
            # No repeated GET for a verified ZIP; failures retry in later windows.
            rows = sorted(self.recovery_rows(),
                          key=lambda x: (x["attempts"], x["source_run_id"], x["artifact_id"]))
            for row in rows:
                if row["status"] in {"PENDING", "UNAVAILABLE"} and not row["expired"] and not row["absent"]:
                    self.recover_one(budget, row)
        except (Deferred, APIError) as exc:
            stopped = str(exc)
        finally:
            self.state["windows"].append({"at_utc": clock(), "api_calls": budget.calls,
                                          "data_gets": budget.data_calls, "terminal": stopped})
            self.save()
        return self.report()

    def report(self) -> dict:
        self.verify_cache()
        rows = list(self.state["entries"].values())
        reconciled = self.state["reconciled"]
        ready = bool(reconciled and rows and all(
            x.get("identity_receipt") and (x["status"] == "VERIFIED"
                or (x["status"] == "EXPIRED" and x["expired"])) for x in rows))
        return {"schema": "DEV011_LOCAL_RECOVERY_PROGRESS_V1", "bet_authority": False,
                "discovered_originals": len(rows), "states": dict(Counter(x["status"] for x in rows)),
                "absent_from_last_valid_scan": sum(x["absent"] for x in rows),
                "provider_expired": sum(x["expired"] for x in rows),
                "source_receipt_states": dict(Counter(
                    x["status"] for x in self.state.get("source_entries", {}).values())),
                "inventory_reconciled_as_of_utc": reconciled["observed_at_utc"] if reconciled else None,
                "retained_universe_count": len(reconciled["manifest"]["selected_artifacts"]) if reconciled else None,
                "known_historical_universe_count": len(rows),
                "persistent_recovery_ready": ready, "coverage_complete": False,
                "next_scan_page": len(self.state["scan"]) + 1,
                "last_scan_error": self.state["last_scan_error"],
                "issues": self.state["issues"], "last_window": self.state["windows"][-1]
                if self.state["windows"] else None}

    def historical_entry(self, row: dict) -> dict:
        """Read back the actual direct identity receipt, not a seed-only claim."""
        receipt = row["identity_receipt"]
        if receipt.get("basis") != "GITHUB_GET":
            raise ValueError("HISTORICAL_IDENTITY_NOT_ATTESTED")
        page = json.loads(self.read_blob(receipt["sha256"]))
        matches = [x for x in page["artifacts"] if x.get("id") == row["artifact_id"]]
        if not matches or any(x.get("name") != row["name"]
                              or (x.get("workflow_run") or {}).get("id") != row["source_run_id"]
                              or (x.get("workflow_run") or {}).get("head_branch") != "main"
                              or x.get("digest") != row["archive_digest"]
                              or x.get("created_at") != row["created_at"] for x in matches):
            raise ValueError("HISTORICAL_IDENTITY_RECEIPT_MISMATCH")
        return {k: row[k] for k in ("artifact_id", "source_run_id", "name", "kind",
                                     "archive_digest", "created_at", "expired", "status")}

    def export(self, target: Path, *, current_run_id: int = 0) -> dict:
        """Reuse finalization and guard; coverage is limited to the observed universe."""
        progress = self.report()
        target.mkdir(parents=True, exist_ok=False)
        report = {"schema": SCHEMA, "authority": "READ_ONLY_RESEARCH", "bet_authority": False,
                  "coverage_complete": False, "status": "INCOMPLETE_ORIGINAL_COVERAGE",
                  "selected_artifacts": [], "missing_originals": [{"reason": OUTAGE_REASON}],
                  "persistent_recovery_ready": False, "recovery_progress": progress}
        recon = self.state["reconciled"]
        rows = sorted(self.state["entries"].values(),
                      key=lambda x: (x["source_run_id"], x["artifact_id"]))
        rows = [x for x in rows if x["source_run_id"] != current_run_id]
        (target / "recovery-entries.json").write_bytes(canonical(rows) + b"\n")
        if recon:
            report["github_artifact_inventory_sha256"] = recon["manifest"]["github_artifact_inventory_sha256"]
            report["inventory_reconciled_as_of_utc"] = recon["observed_at_utc"]
            report["missing_originals"] = [{"artifact_id": row["artifact_id"],
                    "reason": row["status"] if row.get("identity_receipt") else "IDENTITY_NOT_ATTESTED"}
                    for row in rows if row["status"] != "VERIFIED" or not row.get("identity_receipt")]
        if progress["persistent_recovery_ready"]:
            # Read back raw receipts from both sweeps; neither an imported seed
            # nor one inconsistent scan can attest inventory completeness.
            signatures = []
            for receipts, expected_sha in ((recon["page_receipts"], recon["manifest"]["github_artifact_inventory_sha256"]),
                                           (recon["prior_page_receipts"], recon["prior_inventory_sha256"])):
                original_pages = [json.loads(self.read_blob(r["sha256"])) for r in receipts]
                if sha(canonical(original_pages)) != expected_sha:
                    raise ValueError("RECONCILED_INVENTORY_BYTES_CHANGED")
                checked = plan(original_pages, current_run_id=0, inventory_sha=expected_sha)
                signatures.append(sha(canonical(checked["selected_artifacts"])))
            if signatures[0] != signatures[1] or signatures[0] != recon["signature"]:
                raise ValueError("RECONCILED_INVENTORY_IDENTITY_CHANGED")
            raw = self.read_blob(recon["manifest"]["github_artifact_inventory_sha256"])
            report = plan(json.loads(raw), current_run_id=current_run_id, inventory_sha=sha(raw))
            visible = {x["artifact_id"] for x in report["selected_artifacts"]}
            if not visible.issubset({x["artifact_id"] for x in rows}):
                raise ValueError("RECONCILED_ARTIFACT_NOT_IN_CHECKPOINT")
            # Extend the current provider inventory with every directly observed
            # historical original, including expired/deleted provider copies.
            report["selected_artifacts"] = []
            report["selection_rule"] = "RETAINED_MAIN_PLUS_PREVIOUSLY_OBSERVED_MAIN_ORIGINALS"
            report["coverage_scope"] = "RECONCILED_RETAINED_PLUS_DIRECTLY_OBSERVED_HISTORICAL"
            report["all_ever_produced_originals_proven"] = False
            models, results = target / "models", target / "results"
            models.mkdir()
            results.mkdir()
            cached = {}
            for row in rows:
                entry = self.historical_entry(row)
                entry["provider_inventory_present"] = row["artifact_id"] in visible
                entry["identity_receipt"] = row["identity_receipt"]
                report["selected_artifacts"].append(entry)
                if row["status"] == "EXPIRED":
                    continue
                zip_path = self.path(row["zip_sha256"])
                checked_zip(zip_path, row["zip_sha256"])
                dest = (models if row["kind"] == "model" else results) / str(row["source_run_id"])
                dest.mkdir(exist_ok=False)
                with ZipFile(zip_path) as bundle:
                    bundle.extractall(dest)
                cached[row["artifact_id"]] = zip_path
            report = finalize(report, models_root=models, results_root=results,
                              verified_cached_archives=cached)
            # Block scorecard emission while any original is unresolved. The
            # verified subset remains visible in the recovery manifest only.
            report["persistent_recovery_ready"] = bool(report["coverage_complete"] and any(
                row["kind"] == "model" and row["status"] == "ORIGINAL_INDEX_AVAILABLE"
                for row in report["selected_artifacts"]))
            if not report["persistent_recovery_ready"]:
                report["coverage_complete"] = False
                report["status"] = "INCOMPLETE_ORIGINAL_COVERAGE"
            report["recovery_progress"] = progress
            report["inventory_reconciled_as_of_utc"] = recon["observed_at_utc"]
            report["prior_inventory_sha256"] = recon["prior_inventory_sha256"]
        manifest = target / "manifest.json"
        manifest.write_bytes(canonical(report) + b"\n")
        failures = target / "download-failures.tsv"
        failures.write_bytes(b"")
        guard(manifest, output_dir=target / "scorecard", failed_downloads=failures)
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--repository", default="Maremoo2/Betting")
    sub = parser.add_subparsers(dest="command", required=True)
    seed = sub.add_parser("seed")
    seed.add_argument("--pages", type=Path, required=True)
    sync = sub.add_parser("sync")
    sync.add_argument("--max-calls", type=int, required=True)
    sync.add_argument("--scan-pages", type=int, default=1)
    window = sub.add_parser("sync-window")
    window.add_argument("--max-calls", type=int, required=True)
    window.add_argument("--workflow-id", type=int, required=True)
    window.add_argument("--start", required=True)
    window.add_argument("--end", required=True)
    scheduled = sub.add_parser("sync-scheduled")
    scheduled.add_argument("--max-calls", type=int, required=True)
    subset = sub.add_parser("export-subset")
    subset.add_argument("--target", type=Path, required=True)
    sub.add_parser("status")
    export = sub.add_parser("export")
    export.add_argument("--target", type=Path, required=True)
    export.add_argument("--current-run-id", type=int, default=0)
    args = parser.parse_args(argv)
    with Recovery(args.root, args.repository) as recovery:
        if args.command == "seed":
            recovery.seed(args.pages.read_bytes())
            result = recovery.report()
        elif args.command == "sync":
            result = recovery.sync(GitHubCLI(), max_calls=args.max_calls, scan_pages=args.scan_pages)
        elif args.command == "sync-window":
            result = recovery.sync_window(GitHubCLI(), max_calls=args.max_calls,
                                          workflow_id=args.workflow_id, start=args.start, end=args.end)
        elif args.command == "sync-scheduled":
            result = recovery.sync_scheduled(GitHubCLI(), max_calls=args.max_calls)
        elif args.command == "export-subset":
            result = recovery.export_subset(args.target)
        elif args.command == "export":
            result = recovery.export(args.target, current_run_id=args.current_run_id)
        else:
            result = recovery.report()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
