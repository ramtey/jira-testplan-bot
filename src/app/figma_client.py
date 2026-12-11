"""
Figma API client for fetching design file information.

This module integrates with Figma to enrich test plan context with:
- Design file metadata
- Frames and pages (screen names)
- Component definitions
- Design specifications
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from . import figma_design_cache
from .config import settings
from .models import FigmaComponent, FigmaContext, FigmaFrame
from .token_service import figma_reads_blocked_for, record_figma_rate_limit

logger = logging.getLogger(__name__)

#: How far below the linked frame /nodes walks: the frame, its sections, and
#: their direct children — enough for screen and control names.
_NODE_DEPTH = 3
#: Whole-file reads stop at document → pages → top-level frames.
_FILE_DEPTH = 2

#: In-flight design reads by cache key, so concurrent fetches share a request.
_INFLIGHT: dict[str, "asyncio.Future"] = {}

_FILE_KEY_RE = re.compile(r"figma\.com/(?:file|design|proto)/([A-Za-z0-9]+)")
_NODE_ID_RE = re.compile(r"^(?:I)?\d+[:-]\d+$")


def parse_figma_url(figma_url: str) -> tuple[str | None, str | None]:
    """(file_key, node_id) from a Figma link. node_id is in Figma's API form.

    Links carry ``node-id=2303-19451`` (the browser form) or ``2303%3A19451``;
    the API only documents ``2303:19451``. A malformed or missing node-id
    yields None, which means a whole-file read.
    """
    if not figma_url:
        return None, None
    match = _FILE_KEY_RE.search(figma_url)
    if not match:
        logger.warning(f"Could not parse Figma file key from URL: {figma_url}")
        return None, None
    node_id = None
    try:
        raw = (parse_qs(urlparse(figma_url).query).get("node-id") or [None])[0]
    except Exception:
        raw = None
    if raw:
        raw = unquote(raw).strip()
        if _NODE_ID_RE.match(raw):
            node_id = raw.replace("-", ":")
    return match.group(1), node_id


def _retry_after(response) -> int | None:
    raw = response.headers.get("retry-after")
    try:
        return int(float(raw)) if raw else None
    except (TypeError, ValueError):
        return None


@dataclass
class FigmaFetch:
    """What a design fetch produced, and why not when it produced nothing.

    ``reason`` is None exactly when ``context`` is set: rate_limited,
    no_access, no_token, auth_failed, error or bad_url otherwise.
    ``source`` is live, cache, or stale_cache (an older copy served because
    the fresh read failed — ``stale_reason`` says why).
    """

    context: FigmaContext | None
    reason: str | None
    source: str | None = None
    stale_reason: str | None = None
    auth_error: "FigmaAuthError | None" = None


class FigmaAuthError(Exception):
    """Raised when Figma returns 401 or 403 auth-related errors."""

    def __init__(self, message: str, status_code: int, error_type: str = "invalid") -> None:
        """
        Initialize FigmaAuthError.

        Args:
            message: Error message
            status_code: HTTP status code (401 or 403)
            error_type: Type of error - "invalid", "expired", "insufficient_permissions", "rate_limited"
        """
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


# A token failure is not a per-file problem: it takes the design context out of
# every plan generated until someone renews it. Logged once per process at
# ERROR so it reads as an outage rather than twelve identical shrugs.
_auth_failure_reported = False


def _auth_error(response) -> FigmaAuthError:
    """Turn Figma's own error body into a typed, accurate failure."""
    global _auth_failure_reported
    try:
        body = response.json() or {}
    except Exception:
        body = {}
    # Figma is not consistent about the field: /v1/files uses "err",
    # /v1/me uses "message". Read both or miss half the diagnoses.
    err = body.get("err") or body.get("message") or ""
    text = err.lower()

    if "expired" in text:
        kind, advice = "expired", "The Figma token has expired — generate a new one."
    elif "scope" in text:
        # "Invalid scope: [...]" proves the token is live — Figma authenticated
        # it and then evaluated its scopes. Telling the user to regenerate it
        # would send them to fix the one thing that is not wrong.
        kind, advice = "insufficient_permissions", (
            "The Figma token is live but missing a scope this endpoint needs "
            f"({err}). Add the scope; do not regenerate the token."
        )
    elif "rate" in text or "limit" in text:
        kind, advice = "rate_limited", "Figma is rate limiting requests."
    elif response.status_code == 401 or "invalid" in text or "not valid" in text:
        kind, advice = "invalid", "The Figma token is not valid — generate a new one."
    else:
        kind, advice = "insufficient_permissions", (
            "The Figma token lacks access to this file."
        )

    if kind in ("expired", "invalid") and not _auth_failure_reported:
        _auth_failure_reported = True
        logger.error(
            "Figma auth failed (%s: %r). %s Until then EVERY generated plan "
            "silently loses its design context.",
            response.status_code, err, advice,
        )
    return FigmaAuthError(f"{advice} (HTTP {response.status_code}: {err})",
                          response.status_code, error_type=kind)


class FigmaClient:
    """Client for interacting with Figma API."""

    def __init__(self, token: str | None = None):
        """
        Initialize Figma client.

        Args:
            token: Figma personal access token (optional)
        """
        self.token = token or settings.figma_token
        self.base_url = "https://api.figma.com/v1"

    def _headers(self) -> dict:
        """Build headers for Figma API requests."""
        headers = {
            "Accept": "application/json",
        }
        if self.token:
            headers["X-FIGMA-TOKEN"] = self.token
        return headers

    def _parse_figma_url(self, figma_url: str) -> str | None:
        """File key from a Figma URL (file/design/proto), or None."""
        return parse_figma_url(figma_url)[0]

    async def fetch_file_context(self, figma_url: str) -> FigmaContext | None:
        """Design context for a link, or None. Kept for older callers.

        Prefer :meth:`fetch_design` — None here cannot say *why* a linked
        design is missing, which is the distinction plans and runs need.
        Auth failures still raise :class:`FigmaAuthError` as before.
        """
        result = await self.fetch_design(figma_url)
        if result.auth_error is not None:
            raise result.auth_error
        return result.context

    async def fetch_design(self, figma_url: str) -> "FigmaFetch":
        """Read the design a ticket links, spending as little quota as possible.

        Order: the Mongo cache (no request while fresh); a known Figma rate
        limit (no request until Retry-After passes); then one Tier 1 read —
        ``/nodes`` for just the linked frame when the URL names one, else the
        file at depth 2. A failure is never cached and never turned into "no
        design": it comes back as a reason, with any older cached copy of the
        same design served instead and marked ``stale_cache``.
        """
        if not self.token:
            return FigmaFetch(None, "no_token")
        file_key, node_id = parse_figma_url(figma_url)
        if not file_key:
            return FigmaFetch(None, "bad_url")
        node_ids = [node_id] if node_id else None
        key = figma_design_cache.cache_key(file_key, node_ids)

        # Two fetches for one design in one process (a ticket and its parent
        # often link the same frame) share one request.
        inflight = _INFLIGHT.get(key)
        if inflight is not None and not inflight.done():
            return await asyncio.shield(inflight)
        task = asyncio.ensure_future(self._fetch_design(figma_url, file_key, node_ids))
        _INFLIGHT[key] = task
        try:
            return await task
        finally:
            if _INFLIGHT.get(key) is task:
                _INFLIGHT.pop(key, None)

    async def _fetch_design(self, figma_url, file_key, node_ids) -> "FigmaFetch":
        cached = await figma_design_cache.get(file_key, node_ids)
        if cached is not None:
            context, fetched_at = cached
            age_h = (datetime.now(timezone.utc) - fetched_at).total_seconds() / 3600
            if age_h < settings.figma_cache_ttl_hours:
                logger.info("figma design %s served from cache (%.1fh old)", file_key, age_h)
                return FigmaFetch(context, None, source="cache")
            if await self._version_unchanged(file_key, context.version):
                await figma_design_cache.touch(file_key, node_ids)
                logger.info("figma design %s unchanged since cached; cache kept", file_key)
                return FigmaFetch(context, None, source="cache")

        blocked = figma_reads_blocked_for()
        if blocked:
            logger.warning(
                "Figma reads are rate limited for another %ss; not spending a "
                "request on %s", blocked, figma_url,
            )
            return self._miss(cached, "rate_limited")

        result = await self._read_live(figma_url, file_key, node_ids)
        if result.context is not None:
            await figma_design_cache.put(result.context, node_ids)
            return result
        return self._miss(cached, result.reason, auth_error=result.auth_error)

    @staticmethod
    def _miss(cached, reason, auth_error=None) -> "FigmaFetch":
        if cached is not None:
            # An older read of the same design beats none. It is labelled so
            # the run records that the design may be out of date.
            logger.warning("figma read failed (%s); serving the older cached design", reason)
            return FigmaFetch(cached[0], None, source="stale_cache", stale_reason=reason)
        return FigmaFetch(None, reason, auth_error=auth_error)

    async def _version_unchanged(self, file_key: str, cached_version: str | None) -> bool:
        """Ask /meta (Tier 3) whether the file moved on. False when unsure."""
        if not cached_version:
            return False
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(f"{self.base_url}/files/{file_key}/meta",
                                     headers=self._headers())
            if r.status_code != 200:
                if r.status_code == 429:
                    record_figma_rate_limit(_retry_after(r))
                return False
            data = r.json() or {}
            version = (data.get("file") or data).get("version")
            return bool(version) and str(version) == str(cached_version)
        except Exception as e:
            logger.info("figma /meta check failed for %s: %s", file_key, e)
            return False

    async def _read_live(self, figma_url, file_key, node_ids) -> "FigmaFetch":
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                if node_ids:
                    response = await client.get(
                        f"{self.base_url}/files/{file_key}/nodes",
                        params={"ids": ",".join(node_ids), "depth": _NODE_DEPTH},
                        headers=self._headers(),
                    )
                else:
                    response = await client.get(
                        f"{self.base_url}/files/{file_key}",
                        params={"depth": _FILE_DEPTH},
                        headers=self._headers(),
                    )

                if response.status_code == 404:
                    # Figma answers 404 both for a file that does not exist and
                    # for one this token cannot see.
                    logger.warning(f"Figma file not found or no access: {figma_url}")
                    return FigmaFetch(None, "no_access")
                if response.status_code in (401, 403):
                    err = _auth_error(response)
                    reason = "rate_limited" if err.error_type == "rate_limited" else (
                        "no_access" if err.error_type == "insufficient_permissions"
                        else "auth_failed")
                    return FigmaFetch(None, reason, auth_error=err)
                if response.status_code == 429:
                    wait = _retry_after(response)
                    record_figma_rate_limit(wait)
                    logger.warning(
                        "Figma rate limit (429, Retry-After=%s) on %s — design "
                        "context missing from this plan", wait, figma_url,
                    )
                    return FigmaFetch(None, "rate_limited")
                if response.status_code != 200:
                    logger.warning(f"Figma API returned status {response.status_code} for {figma_url}")
                    return FigmaFetch(None, "error")

                data = response.json()
                if node_ids:
                    context = self._context_from_nodes(file_key, node_ids, data)
                else:
                    context = self._context_from_file(file_key, data)
                    context.components = await self._fetch_components(client, file_key)
                logger.info(
                    f"Fetched Figma context: {context.file_name}"
                    f"{' / ' + context.node_name if context.node_name else ''} "
                    f"({len(context.frames or [])} frames, "
                    f"{len(context.components or [])} components)"
                )
                return FigmaFetch(context, None, source="live")

        except httpx.TimeoutException:
            logger.error(f"Timeout fetching Figma file {figma_url}")
            return FigmaFetch(None, "error")
        except Exception as e:
            logger.error(f"Unexpected error fetching Figma file {figma_url}: {e}")
            return FigmaFetch(None, "error")

    def _context_from_file(self, file_key: str, data: dict) -> FigmaContext:
        return FigmaContext(
            file_name=data.get("name", "Unknown"),
            file_key=file_key,
            last_modified=data.get("lastModified"),
            frames=self._extract_frames(data.get("document", {})),
            components=[],
            version=data.get("version"),
        )

    def _context_from_nodes(self, file_key: str, node_ids: list[str], data: dict) -> FigmaContext:
        frames: list[FigmaFrame] = []
        components: list[FigmaComponent] = []
        node_name = None
        for node_id in node_ids:
            entry = (data.get("nodes") or {}).get(node_id)
            if not entry:
                # Figma returns null for an id the file no longer has.
                logger.warning("Figma node %s not in file %s (deleted or moved)", node_id, file_key)
                continue
            document = entry.get("document") or {}
            node_name = node_name or document.get("name")
            frames.extend(self._extract_frames(document))
            for comp in (entry.get("components") or {}).values():
                components.append(FigmaComponent(
                    name=comp.get("name", "Unnamed Component"),
                    description=comp.get("description") or None,
                ))
        return FigmaContext(
            file_name=data.get("name", "Unknown"),
            file_key=file_key,
            last_modified=data.get("lastModified"),
            frames=frames[:50],
            components=components[:30],
            version=data.get("version"),
            node_ids=list(node_ids),
            node_name=node_name,
        )

    def _extract_frames(self, node: dict, depth: int = 0, max_depth: int = 3) -> list[FigmaFrame]:
        """
        Recursively extract frames and pages from Figma document tree.

        Args:
            node: Figma node from document tree
            depth: Current recursion depth
            max_depth: Maximum recursion depth (prevents infinite loops)

        Returns:
            List of FigmaFrame objects
        """
        frames = []

        # Stop if max depth reached
        if depth > max_depth:
            return frames

        node_type = node.get("type")
        node_name = node.get("name", "Unnamed")
        node_id = node.get("id")

        # Collect frames, pages, and components
        if node_type in ["FRAME", "COMPONENT", "PAGE", "CANVAS"]:
            frames.append(
                FigmaFrame(
                    name=node_name,
                    type=node_type,
                    node_id=node_id,
                )
            )

        # Recursively process children
        children = node.get("children", [])
        for child in children[:50]:  # Limit children to prevent overload
            frames.extend(self._extract_frames(child, depth + 1, max_depth))

        return frames[:50]  # Limit total frames to 50

    async def _fetch_components(self, client: httpx.AsyncClient, file_key: str) -> list[FigmaComponent]:
        """
        Fetch component definitions from Figma file.

        Args:
            client: HTTP client
            file_key: Figma file key

        Returns:
            List of FigmaComponent objects
        """
        try:
            components_url = f"{self.base_url}/files/{file_key}/components"
            response = await client.get(components_url, headers=self._headers())

            if response.status_code != 200:
                logger.warning(f"Failed to fetch components: status {response.status_code}")
                return []

            data = response.json()
            components = []

            # Extract component metadata
            component_metadata = data.get("meta", {}).get("components", [])

            for comp_data in component_metadata[:30]:  # Limit to 30 components
                name = comp_data.get("name", "Unnamed Component")
                description = comp_data.get("description")
                component_set_name = comp_data.get("containing_frame", {}).get("name")

                components.append(
                    FigmaComponent(
                        name=name,
                        description=description,
                        component_set_name=component_set_name,
                    )
                )

            logger.info(f"Fetched {len(components)} components from Figma file")
            return components

        except Exception as e:
            logger.warning(f"Failed to fetch Figma components: {e}")
            return []
