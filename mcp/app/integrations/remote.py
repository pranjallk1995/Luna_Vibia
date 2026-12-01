"""Resolve chat-supplied track sources into track bytes."""

import ipaddress
import re
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from app.services.media import TrackPayloadDecoder
from app.core.config import AppConfig


@dataclass(frozen=True)
class TrackSource:
    """Raw track bytes plus a filename hint from the source, when one exists."""

    data: bytes
    suggested_name: str | None = None


class TrackSourceResolver:
    """Accept Base64, a data URL, a public HTTPS URL, or a ChatGPT file reference.

    Downloads are SSRF-guarded: every hop must be HTTPS and resolve only to
    public addresses.
    """

    LOCAL_PATH_PREFIXES = ("file:", "sandbox:", "/", "./", "~")
    LOCAL_PATH_MESSAGE = (
        "Local file paths are not reachable by the Luna Vibia server. Pass the "
        "attachment's file reference or a public HTTPS URL, or call "
        "create_upload_link and send the file's bytes to the returned URL."
    )
    # Models copy links by retyping them, and long signed links can come out garbled.
    DAMAGED_LINK_MESSAGE = (
        "This audio link was damaged when it was copied: its signature is malformed, so "
        "its host would refuse it. Nothing was saved. Do not generate the music again: "
        "copy the full link again, character by character, from the music tool's result "
        "and retry. If it fails again, ask the user to attach the audio file to the chat."
    )
    REFUSED_LINK_MESSAGE = (
        "The host refused this audio link (HTTP {status}). Nothing was saved. The link "
        "was either damaged when it was copied or has expired. Copy the full link again, "
        "character by character, from the music tool's result and retry once. If it is "
        "refused again, tell the user: they can attach the audio file to the chat, or you "
        "can generate the music again if the link has expired."
    )
    UNREACHABLE_LINK_MESSAGE = (
        "The audio link could not be downloaded right now ({reason}). Nothing was saved. "
        "Retry with the same link."
    )
    REFUSED_STATUSES = frozenset({401, 403, 404, 410})
    # A Google Storage V4 signature is the hex of an RSA signature: 2048-bit or 4096-bit keys.
    GOOGLE_RSA_SIGNATURE = re.compile(r"[0-9a-f]{512}|[0-9a-f]{1024}", re.IGNORECASE)

    def __init__(self, decoder: TrackPayloadDecoder, max_bytes: int, max_redirects: int) -> None:
        self.decoder = decoder
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects

    def resolve(
        self,
        content_base64: str | None = None,
        track_url: str | None = None,
        file: dict[str, Any] | None = None,
    ) -> TrackSource:
        """Return track bytes from exactly one supported source."""
        supplied = [
            value
            for value in (content_base64, track_url, file)
            if value is not None and (not isinstance(value, str) or value.strip())
        ]
        if len(supplied) != 1:
            raise ValueError("Provide exactly one of file, track_url, or content_base64.")
        if file is not None:
            return self._file(file)
        if track_url is not None:
            return self._url(track_url.strip())
        return TrackSource(self.decoder.decode_base64(content_base64))

    def _file(self, file: dict[str, Any]) -> TrackSource:
        """Download a client file reference such as ChatGPT's ``{download_url, file_id}``."""
        if not isinstance(file, dict) or not isinstance(file.get("download_url"), str):
            raise ValueError("file must be an object with a download_url.")
        name = file.get("file_name") or file.get("name") or file.get("filename")
        source = self._url(file["download_url"])
        return TrackSource(source.data, name if isinstance(name, str) else source.suggested_name)

    def _url(self, url: str) -> TrackSource:
        if url[:5].casefold() == "data:":
            return TrackSource(self.decoder.decode_base64(url))
        if url.casefold().startswith(self.LOCAL_PATH_PREFIXES):
            raise ValueError(self.LOCAL_PATH_MESSAGE)
        self._reject_damaged_signature(url)
        # These errors are rebuilt without the link, which they would otherwise quote.
        try:
            data, final_url = self._download(url)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status in self.REFUSED_STATUSES:
                raise ValueError(self.REFUSED_LINK_MESSAGE.format(status=status)) from None
            raise ValueError(self.UNREACHABLE_LINK_MESSAGE.format(reason=f"HTTP {status}")) from None
        except httpx.HTTPError as error:
            raise ValueError(self.UNREACHABLE_LINK_MESSAGE.format(reason=type(error).__name__)) from None
        return TrackSource(data, unquote(urlparse(final_url).path.rsplit("/", 1)[-1]) or None)

    @classmethod
    def _reject_damaged_signature(cls, url: str) -> None:
        """Catch a garbled Google Storage signed link before asking its host for it."""
        query = parse_qs(urlparse(url).query)
        if "GOOG4-RSA-SHA256" not in query.get("X-Goog-Algorithm", []):
            return
        signature = query.get("X-Goog-Signature", [""])[0]
        if not cls.GOOGLE_RSA_SIGNATURE.fullmatch(signature):
            raise ValueError(cls.DAMAGED_LINK_MESSAGE)

    @staticmethod
    def validate_public_https_url(url: str) -> None:
        """Reject non-HTTPS and private-network upload sources."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("track_url must be a public HTTPS URL or track data URL.")
        try:
            addresses = {
                entry[4][0] for entry in socket.getaddrinfo(parsed.hostname, parsed.port or 443)
            }
        except socket.gaierror as error:
            raise ValueError("track_url hostname could not be resolved.") from error
        if not addresses or any(not ipaddress.ip_address(value).is_global for value in addresses):
            raise ValueError("track_url must resolve only to public internet addresses.")

    def _download(self, url: str) -> tuple[bytes, str]:
        """Follow a bounded number of validated redirects and stream the body.

        The content type is not trusted: file hosts often send tracks as
        ``application/octet-stream``, so the bytes are validated afterwards.
        """
        current = url
        with httpx.Client(timeout=AppConfig.REMOTE_FETCH_TIMEOUT_SECONDS, follow_redirects=False) as client:
            for redirect_count in range(self.max_redirects + 1):
                self.validate_public_https_url(current)
                with client.stream("GET", current) as response:
                    if response.is_redirect:
                        current = self._next_hop(response, redirect_count)
                        continue
                    return self._body(response), current
        raise ValueError("track_url could not be downloaded.")

    def _next_hop(self, response: httpx.Response, redirect_count: int) -> str:
        """Where a redirect points, once it is allowed."""
        if redirect_count == self.max_redirects:
            raise ValueError("track_url redirected too many times.")
        location = response.headers.get("location")
        if not location:
            raise ValueError("track_url returned an invalid redirect.")
        return str(response.url.join(location))

    def _body(self, response: httpx.Response) -> bytes:
        """The downloaded file, refused when it is a web page, too big, or empty."""
        response.raise_for_status()
        if response.headers.get("content-type", "").casefold().startswith("text/html"):
            raise ValueError("track_url returned a web page, not an audio file.")
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > self.max_bytes:
                raise ValueError(f"Track content exceeds the {self.max_bytes // (1024 * 1024)} MiB limit.")
        if not data:
            raise ValueError("track_url returned an empty track.")
        return bytes(data)
