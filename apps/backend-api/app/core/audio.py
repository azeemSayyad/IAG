"""Serve audio bytes with Range support, so a player can seek (rewind / fast forward)."""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import Response


def audio_response(request: Request, data: bytes, ctype: str, name: str, disposition: str | None = None) -> Response:
    """Inline audio with Range support (seeking in <audio>)."""
    total = len(data)
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600",
               "Content-Disposition": disposition
               or f'inline; filename="{name}.{"wav" if "wav" in ctype else "mp3"}"'}
    rng = request.headers.get("range")
    # "bytes=0-" asks for the whole file: answer a plain 200 — it plays through
    # any proxy, even one that drops Content-Range. Real seeks still get a 206.
    if rng in ("bytes=0-", "bytes=0-%d" % (total - 1)):
        rng = None
    if rng and rng.startswith("bytes=") and total:
        start_s, _, end_s = rng[6:].partition("-")
        try:
            start = int(start_s) if start_s else max(total - int(end_s), 0)
            end = min(int(end_s), total - 1) if (end_s and start_s) else total - 1
        except ValueError:
            raise HTTPException(status_code=416, detail="Invalid range")
        if start > end or start >= total:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
        chunk = data[start:end + 1]
        return Response(content=chunk, status_code=206, media_type=ctype,
                        headers={**headers, "Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(len(chunk))})
    return Response(content=data, media_type=ctype, headers={**headers, "Content-Length": str(total)})
