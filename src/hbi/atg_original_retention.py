import hashlib
import json
import re
import stat
from datetime import datetime
from pathlib import Path


def prepare_atg_original_directory(root: Path, *, approval: str, run_id: str, attempt: str,
                                   workspace: Path, temporary: Path) -> Path:
    """Use only an already provisioned private, persistent mount; no activation here."""
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", approval):
        raise ValueError("ATG_ARCHIVE_APPROVAL_INVALID")
    if not all(re.fullmatch(r"[1-9][0-9]*", v) for v in (run_id, attempt)):
        raise ValueError("ATG_ARCHIVE_RUN_INVALID")
    if (not root.is_absolute() or not root.is_dir() or root.resolve(strict=True) != root
            or stat.S_IMODE(root.stat().st_mode) & 0o077
            or any(root.is_relative_to(p.resolve()) for p in (workspace, temporary))):
        raise ValueError("ATG_ARCHIVE_PRIVATE_PERSISTENT_ROOT_REQUIRED")
    target = root
    for name in ("atg-originals", run_id, attempt):
        target = target / name
        target.mkdir(mode=0o700, exist_ok=True)
        if (target.is_symlink() or not target.is_dir()
                or stat.S_IMODE(target.stat().st_mode) & 0o077):
            raise ValueError("ATG_ARCHIVE_DIRECTORY_NOT_PRIVATE")
    return target


def verify_atg_original_directory(root: Path) -> dict:
    """Independent byte/receipt readback of the existing content-addressed ATG files."""
    if root.is_symlink() or not root.is_dir() or stat.S_IMODE(root.stat().st_mode) & 0o077:
        raise ValueError("ATG_ARCHIVE_DIRECTORY_NOT_PRIVATE")
    digest_pattern = r"[0-9a-f]{64}"
    files = list(root.iterdir())
    receipts = sorted(p for p in files if p.name.endswith(".receipt.json"))
    referenced = set()
    for path in receipts:
        if path.is_symlink() or not path.is_file():
            raise ValueError("ATG_ARCHIVE_RECEIPT_INVALID")
        raw = path.read_bytes()
        if path.name != hashlib.sha256(raw).hexdigest() + ".receipt.json":
            raise ValueError("ATG_ARCHIVE_RECEIPT_HASH_MISMATCH")
        record = json.loads(raw)
        digest = record.get("body_sha256")
        if (not isinstance(digest, str) or not re.fullmatch(digest_pattern, digest)
                or record.get("body_file") != digest + ".raw.json"
                or record.get("http_status") != 200 or record.get("original_body_retained") is not True
                or record.get("source_status") != "HTTP_SUCCESS"
                or not isinstance(record.get("race_id"), str)
                or not record["race_id"].startswith("RIKSTOTO:")):
            raise ValueError("ATG_ARCHIVE_RECEIPT_INVALID")
        uri = record.get("source_uri")
        patterns = {
            "ATG_CALENDAR": r"https://horse-betting-info\.prod\.c1\.atg\.cloud/api-public/v0/calendar/day/\d{4}-\d{2}-\d{2}\?headToHeadEnabled=true",
            "ATG_GAME": r"https://www\.atg\.se/services/racinginfo/v1/api/games/vinnare_\d{4}-\d{2}-\d{2}_\d+_\d+",
        }
        pattern = patterns.get(record.get("role"))
        if not pattern or not isinstance(uri, str) or not re.fullmatch(pattern, uri):
            raise ValueError("ATG_ARCHIVE_SOURCE_URI_INVALID")
        clock = datetime.fromisoformat(record["response_completed_at_utc"])
        if clock.utcoffset() is None:
            raise ValueError("ATG_ARCHIVE_CLOCK_INVALID")
        blob = root / record["body_file"]
        if (blob.is_symlink() or not blob.is_file()
                or hashlib.sha256(blob.read_bytes()).hexdigest() != digest):
            raise ValueError("ATG_ARCHIVE_ORIGINAL_HASH_MISMATCH")
        referenced.add(blob)
    if set(files) != set(receipts) | referenced:
        raise ValueError("ATG_ARCHIVE_UNREFERENCED_OR_UNEXPECTED_FILES")
    return {"status": "ORIGINAL_BYTES_READBACK_VERIFIED" if receipts else "NO_ORIGINALS_CAPTURED",
            "original_blobs": len(referenced), "receipts": len(receipts),
            "pit_certified": False, "bet_authority": False}
