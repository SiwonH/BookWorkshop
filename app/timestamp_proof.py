"""Pure-Python RFC 3161 external timestamping and daily proof manifest management."""

from __future__ import annotations

import hashlib
import json
import secrets
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.book_manager import DEFAULT_TSA_URLS, BookManager, atomic_write_json, now_iso
from app.editor_store import EditorStore, text_hash
from app.korean_tools import count_text_metrics

# SHA-256 OID 2.16.840.1.101.3.4.2.1 + NULL wrapped as AlgorithmIdentifier SEQUENCE
_SHA256_ALGO_ID = bytes.fromhex("300d06096086480165030402010500")


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _der_tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(value)) + value


def _der_int(value: int) -> bytes:
    if value < 0:
        raise ValueError("DER integer must be non-negative")
    if value == 0:
        return _der_tlv(0x02, b"\x00")
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def build_tsq(sha256_digest: bytes, *, nonce: int | None = None, cert_req: bool = True) -> bytes:
    """Build an RFC 3161 TimeStampReq (DER bytes) containing only the 32-byte SHA-256 digest."""
    if not isinstance(sha256_digest, (bytes, bytearray)) or len(sha256_digest) != 32:
        raise ValueError("SHA-256 digest must be exactly 32 bytes.")
    digest_bytes = bytes(sha256_digest)
    version = _der_int(1)
    message_imprint = _der_tlv(0x30, _SHA256_ALGO_ID + _der_tlv(0x04, digest_bytes))
    parts = [version, message_imprint]
    if nonce is None:
        nonce = secrets.randbits(63) or 1
    parts.append(_der_int(nonce))
    if cert_req:
        parts.append(_der_tlv(0x01, b"\xff"))
    return _der_tlv(0x30, b"".join(parts))


def _read_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset >= len(data):
        raise ValueError("Unexpected end of DER data")
    tag = data[offset]
    offset += 1
    if offset >= len(data):
        raise ValueError("Missing DER length")
    first_len = data[offset]
    offset += 1
    if first_len < 0x80:
        length = first_len
    else:
        num_octets = first_len & 0x7F
        if num_octets == 0 or offset + num_octets > len(data):
            raise ValueError("Invalid DER length octets")
        length = int.from_bytes(data[offset : offset + num_octets], "big")
        offset += num_octets
    if offset + length > len(data):
        raise ValueError("DER element truncated")
    return tag, data[offset : offset + length], offset + length


def parse_tsr_status(tsr_bytes: bytes) -> dict[str, Any]:
    """Parse an RFC 3161 TimeStampResp DER payload and check grant status & token presence."""
    if not tsr_bytes:
        return {"valid_der": False, "granted": False, "status_code": None, "has_token": False, "size_bytes": 0}
    try:
        outer_tag, outer_val, next_off = _read_tlv(tsr_bytes, 0)
        if outer_tag != 0x30 or next_off != len(tsr_bytes):
            return {"valid_der": False, "granted": False, "status_code": None, "has_token": False, "size_bytes": len(tsr_bytes)}

        # 1. PKIStatusInfo ::= SEQUENCE { status PKIStatus (INTEGER), ... }
        status_seq_tag, status_seq_val, pos = _read_tlv(outer_val, 0)
        if status_seq_tag != 0x30:
            return {"valid_der": False, "granted": False, "status_code": None, "has_token": False, "size_bytes": len(tsr_bytes)}

        status_tag, status_val, _ = _read_tlv(status_seq_val, 0)
        if status_tag != 0x02 or not status_val:
            return {"valid_der": False, "granted": False, "status_code": None, "has_token": False, "size_bytes": len(tsr_bytes)}
        status_code = int.from_bytes(status_val, "big", signed=True)

        # 2. Optional timeStampToken ContentInfo (SEQUENCE)
        has_token = False
        if pos < len(outer_val):
            tok_tag, tok_val, _ = _read_tlv(outer_val, pos)
            has_token = tok_tag == 0x30 and len(tok_val) > 0

        granted = status_code in (0, 1) and has_token
        return {
            "valid_der": True,
            "granted": granted,
            "status_code": status_code,
            "has_token": has_token,
            "size_bytes": len(tsr_bytes),
        }
    except ValueError:
        return {"valid_der": False, "granted": False, "status_code": None, "has_token": False, "size_bytes": len(tsr_bytes)}


def request_rfc3161_timestamp(
    sha256_hex: str,
    tsa_urls: list[str] | tuple[str, ...] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send 32-byte digest to RFC 3161 TSA server(s). Never raises on network/offline failure."""
    try:
        digest = bytes.fromhex(str(sha256_hex).strip())
        tsq_bytes = build_tsq(digest)
    except Exception as exc:
        return {"ok": False, "tsq_bytes": b"", "error": f"요청 생성 실패: {exc}"}

    urls = [str(u).strip() for u in (tsa_urls or DEFAULT_TSA_URLS) if str(u).strip()]
    errors: list[str] = []
    for url in urls:
        req = urllib.request.Request(
            url,
            data=tsq_bytes,
            method="POST",
            headers={
                "Content-Type": "application/timestamp-query",
                "Accept": "application/timestamp-reply",
                "User-Agent": "BookWorkshop/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                tsr_bytes = resp.read()
            status = parse_tsr_status(tsr_bytes)
            if status["granted"]:
                return {
                    "ok": True,
                    "tsa_url": url,
                    "tsq_bytes": tsq_bytes,
                    "tsr_bytes": tsr_bytes,
                    "status": status,
                    "stamped_at": now_iso(),
                }
            errors.append(f"{url}: 응답 거절(status={status.get('status_code')}, valid={status.get('valid_der')})")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            errors.append(f"{url}: {exc}")
        except Exception as exc:
            errors.append(f"{url}: {exc}")

    return {
        "ok": False,
        "tsq_bytes": tsq_bytes,
        "error": "; ".join(errors) or "사용 가능한 타임스탬프 서버가 없습니다.",
    }


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    with tmp.open("wb") as handle:
        handle.write(data)
        handle.flush()
    tmp.replace(path)


def create_daily_proof(
    book_dir: Path,
    book_manager: BookManager,
    editor_store: EditorStore,
    *,
    tsa_enabled: bool = True,
    tsa_urls: list[str] | tuple[str, ...] | None = None,
    requester: Callable[..., dict[str, Any]] | None = None,
    proof_date: str | None = None,
) -> dict[str, Any]:
    """Generate daily proof_manifest.json, .tsq, and (when online & enabled) RFC 3161 .tsr stamp."""
    resolved_dir = Path(book_dir).resolve()
    editor_store.flush_all()
    integrity = editor_store.verify_journal_integrity()

    book = book_manager.get_book()
    active_scenes = book_manager.all_active_scenes()
    scene_records: list[dict[str, Any]] = []
    for item in active_scenes:
        sid = item["scene_id"]
        doc = editor_store.ensure_scene(sid)
        content = str(doc["content"])
        scene_records.append({
            "scene_id": sid,
            "part_title": item["part_title"],
            "chapter_title": item["chapter_title"],
            "title": item["title"],
            "status": item["status"],
            "revision": int(doc["revision"]),
            "sha256": text_hash(content),
            "metrics": count_text_metrics(content),
        })

    book_json_path = resolved_dir / "book.json"
    book_json_sha = hashlib.sha256(book_json_path.read_bytes()).hexdigest() if book_json_path.is_file() else ""

    date_str = proof_date or datetime.now().strftime("%Y-%m-%d")
    proof_dir = resolved_dir / "proofs" / date_str
    proof_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "schema_version": 1,
        "date": date_str,
        "created_at": now_iso(),
        "book_id": str(book.get("id") or ""),
        "book_title": str(book.get("title") or ""),
        "author": str(book.get("author") or ""),
        "book_json_sha256": book_json_sha,
        "journal_summary": {
            "total_rows": integrity["total_journal_rows"],
            "latest_chain_hash": integrity["latest_chain_hash"],
            "chain_valid": integrity["chain_valid"],
            "replay_valid": integrity["replay_valid"],
            "ok": integrity["ok"],
        },
        "scenes": scene_records,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    manifest_path = proof_dir / "proof_manifest.json"
    _atomic_write_bytes(manifest_path, manifest_bytes)

    tsq_bytes = build_tsq(bytes.fromhex(manifest_sha256))
    tsq_path = proof_dir / "proof_manifest.tsq"
    _atomic_write_bytes(tsq_path, tsq_bytes)

    tsr_path = proof_dir / "proof_manifest.tsr"
    tsa_status = "disabled"
    tsa_url = ""
    tsa_error = ""
    stamped_at = ""

    if tsa_enabled:
        fn = requester or request_rfc3161_timestamp
        res = fn(manifest_sha256, tsa_urls=tsa_urls)
        if res.get("ok") and res.get("tsr_bytes"):
            if res.get("tsq_bytes"):
                _atomic_write_bytes(tsq_path, bytes(res["tsq_bytes"]))
            _atomic_write_bytes(tsr_path, bytes(res["tsr_bytes"]))
            tsa_status = "stamped"
            tsa_url = str(res.get("tsa_url") or "")
            stamped_at = str(res.get("stamped_at") or now_iso())
        else:
            tsa_status = "offline_pending"
            tsa_error = str(res.get("error") or "타임스탬프 발급 보류")

    record = {
        "schema_version": 1,
        "date": date_str,
        "created_at": manifest["created_at"],
        "manifest_sha256": manifest_sha256,
        "tsa_status": tsa_status,
        "tsa_url": tsa_url,
        "stamped_at": stamped_at,
        "tsa_error": tsa_error,
        "has_tsr": tsr_path.is_file(),
        "total_journal_rows": integrity["total_journal_rows"],
        "latest_chain_hash": integrity["latest_chain_hash"],
        "integrity_ok": integrity["ok"],
    }
    atomic_write_json(proof_dir / "proof_record.json", record)
    return record


def list_daily_proofs(book_dir: Path) -> list[dict[str, Any]]:
    """Return sorted daily proof summaries found under <book_dir>/proofs/."""
    proofs_root = Path(book_dir).resolve() / "proofs"
    if not proofs_root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(proofs_root.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        record_path = entry / "proof_record.json"
        if record_path.is_file():
            try:
                rec = json.loads(record_path.read_text(encoding="utf-8"))
                if isinstance(rec, dict):
                    rec["has_tsr"] = (entry / "proof_manifest.tsr").is_file()
                    items.append(rec)
                    continue
            except (OSError, json.JSONDecodeError):
                pass
        manifest_path = entry / "proof_manifest.json"
        if manifest_path.is_file():
            manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            items.append({
                "date": entry.name,
                "manifest_sha256": manifest_sha,
                "tsa_status": "stamped" if (entry / "proof_manifest.tsr").is_file() else "offline_pending",
                "tsa_url": "",
                "has_tsr": (entry / "proof_manifest.tsr").is_file(),
                "total_journal_rows": 0,
                "latest_chain_hash": "",
                "created_at": "",
            })
    return items
