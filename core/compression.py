"""Serve precompressed assets through the application's gzip middleware."""

import gzip
import re

from fastapi import Request, Response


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
