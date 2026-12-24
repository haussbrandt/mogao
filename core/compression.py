"""Serve precompressed assets through the application's gzip middleware."""

import asyncio
import gzip
import os
import re
from collections.abc import Callable
from pathlib import Path

from fastapi import Request, Response
from fastapi.responses import JSONResponse


def precompressed_response(
    request: Request, payload: bytes, media_type: str, *, current: bool
) -> Response:
    headers = {
        "Cache-Control": "private, max-age=31536000, immutable"
        if current
        else "no-store",
        "Vary": "Accept-Encoding",
    }
    accepted = re.search(
        r"(?:^|,)\s*gzip\s*(?:;\s*q=(0(?:\.\d+)?|1(?:\.0+)?))?\s*(?:,|$)",
        request.headers.get("accept-encoding", ""),
        re.IGNORECASE,
    )
    if accepted and float(accepted.group(1) or "1") > 0:
        headers["Content-Encoding"] = "gzip"
    else:
        # Prevent another compression pass when the client sent gzip;q=0.
        headers["Content-Encoding"] = "identity"
        payload = gzip.decompress(payload)
    return Response(payload, media_type=media_type, headers=headers)


def _format_file_etag(stat: os.stat_result) -> str:
    return f'"{stat.st_mtime_ns:x}-{stat.st_size:x}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    for token in if_none_match.split(","):
        candidate = token.strip()
        if candidate in {"*", etag, f"W/{etag}"}:
            return True
    return False


async def conditional_dict_response(
    request: Request,
    path: Path,
    loader: Callable[[], tuple[dict, str | None]],
) -> Response:
    """Serve a generated dictionary with ETag validation, never caching errors."""
    if_none_match = request.headers.get("if-none-match")
    if if_none_match:
        try:
            candidate_etag = _format_file_etag(path.stat())
        except FileNotFoundError:
            candidate_etag = '"none"'
        except OSError:
            candidate_etag = None
        if candidate_etag is not None and _etag_matches(if_none_match, candidate_etag):
            return Response(
                status_code=304,
                headers={"ETag": candidate_etag, "Cache-Control": "private, no-cache"},
            )

    data, etag = await asyncio.to_thread(loader)
    if etag is None:
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers=headers)
    return JSONResponse(data, headers=headers)
