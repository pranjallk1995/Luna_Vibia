"""MCP tools that let LLM clients manage Luna Vibia tracks."""

import logging
import re
from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, WithJsonSchema

from app.core.models import MetadataChange, MetadataRules
from app.integrations.remote import TrackSourceResolver
from app.services.application import VibiaService
from app.transport.luna_mcp import LunaMCP


# ChatGPT passes attachments to parameters listed here as {download_url, file_id}.
FILE_PARAMS_META = {"openai/fileParams": ["file"]}
UPLOAD_FILE_PARAMS_META = {"openai/fileParams": ["file", "cover_file"]}

# Read by MCP clients when they connect, before any tool is chosen.
# The song is uploaded before its art is generated: generating an image can end the
# client's turn, and music links are long, so nothing should wait on them.
SERVER_INSTRUCTIONS = (
    "Every track in Luna Vibia has cover art from Luna Visia. When you generate a song "
    "for Vibia, call upload_track straight away, before generating anything else: pass "
    "the audio as file or track_url, copying a link exactly, character by character. "
    "Once it is saved, tell the user, then generate its cover art: landscape with a 3:2 "
    "aspect ratio (4.5 x 3, e.g. 1536x1024), fitting its mood and genre, with the song's "
    "title written clearly and spelled exactly on it; every cover shows its song's title. "
    "Pass the art to update_track_cover, which stores it in Luna Visia and sets it "
    "as the cover. If your turn ends before the cover is set, finish it with "
    "update_track_cover on the user's next message, without uploading the track again. "
    "If you cannot generate images, call draw_track_cover instead: Luna's own image model "
    "draws the cover on this machine. "
    "Art you already have can go in the upload itself, as cover_file, cover_url, or "
    "cover_content_base64."
)


logger = logging.getLogger(__name__)
LINK = re.compile(r"https?://\S+")


class FileReference(BaseModel):
    """A client-hosted attachment, as passed by ChatGPT for file parameters."""

    model_config = ConfigDict(extra="allow")

    download_url: str
    file_id: str | None = None


# Inline (no $ref) so every LLM client can read the parameter shape.
FileInput = Annotated[
    FileReference | None,
    WithJsonSchema(
        {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "download_url": {"type": "string"},
                        "file_id": {"type": "string"},
                    },
                    "required": ["download_url"],
                },
                {"type": "null"},
            ],
            "description": "An attached audio file passed by the chat client.",
        }
    ),
]
ImageFileInput = Annotated[
    FileReference | None,
    WithJsonSchema(
        {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "download_url": {"type": "string"},
                        "file_id": {"type": "string"},
                    },
                    "required": ["download_url"],
                },
                {"type": "null"},
            ],
            "description": "An image file from the chat client: one you generated or the user attached.",
        }
    ),
]


class MetadataUpdate(BaseModel):
    """One track's caption and tag change within a batch."""

    name: str
    caption: str | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None


class RenameRequest(BaseModel):
    """One track rename within a batch."""

    name: str
    new_name: str


TAG_LIST_SCHEMA = {"type": "array", "items": {"type": "string"}}

MetadataUpdates = Annotated[
    list[MetadataUpdate],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "caption": {"type": "string"},
                    "add_tags": TAG_LIST_SCHEMA,
                    "remove_tags": TAG_LIST_SCHEMA,
                },
                "required": ["name"],
            },
            "description": "One entry per track: its exact name and the changes to apply.",
        }
    ),
]

class CoverRequest(BaseModel):
    """One track's cover within a batch."""

    name: str
    cover_url: str | None = None


CoverRequests = Annotated[
    list[CoverRequest],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "cover_url": {"type": "string"}},
                "required": ["name"],
            },
            "description": (
                "One entry per track: its exact name and a Luna Visia public_url, "
                "or no cover_url for the audio placeholder."
            ),
        }
    ),
]

RenameRequests = Annotated[
    list[RenameRequest],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "new_name": {"type": "string"}},
                "required": ["name", "new_name"],
            },
            "description": "One entry per track: its exact current name and the new name.",
        }
    ),
]


def log_tool_failure(tool: str, subject: str, source: dict[str, Any], error: Exception) -> None:
    """Record a failed upload or image call, leaving out links: file links are signed."""
    given = [field for field, value in source.items() if value not in (None, "")]
    message = LINK.sub("<link>", str(error))
    logger.warning("%s failed for %r (given: %s): %s: %s", tool, subject, given, type(error).__name__, message)


async def offload[Result](function: Callable[..., Result], *args: Any) -> Result:
    """Run slow, blocking work (audio analysis, archives) off the event loop.

    FastMCP calls synchronous tools on the event loop, so a blocking tool would
    stall every other request, including the web UI and health checks.
    """
    return await anyio.to_thread.run_sync(function, *args)


class VibiaMCP(LunaMCP):
    """LunaMCP that logs which tool each call ran, never its arguments: they can hold signed links."""

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        logger.info("Tool call: %s", name)
        return await super().call_tool(name, arguments)


class VibiaMCPTools:
    """Register Luna Vibia's MCP tool surface on a FastMCP server.

    Hidden tracks are never reachable through these public tools.
    """

    def __init__(
        self,
        server: FastMCP,
        service: VibiaService,
        sources: TrackSourceResolver,
    ) -> None:
        self.server = server
        self.service = service
        self.sources = sources
        self._register_library_tools()
        self._register_delivery_tools()
        self._register_playback_tools()
        self._register_playlist_tools()
        self._register_mutation_tools()
        self._register_cover_tools()

    def _register_library_tools(self) -> None:
        server, visible, search, playlists, indexer = (
            self.server,
            self.service.visible,
            self.service.search,
            self.service.playlists,
            self.service.indexer,
        )

        @server.tool()
        def list_tracks(limit: int = 50, offset: int = 0) -> dict[str, Any]:
            """List visible tracks newest first, one page at a time.

            Each track has its exact name, caption, tags, favorite flag, title,
            artist, duration, tempo, key, energy, cover_url (a Luna Visia image or
            null), and public_url (a playable link). Follow next_offset for the
            next page (it is null on the last page).
            """
            return visible.list_page(limit, offset, self.service.search.limit_max)

        @server.tool()
        async def search_tracks(
            query: str = "",
            tags: list[str] | None = None,
            match_all_tags: bool = False,
            min_seconds: float | None = None,
            max_seconds: float | None = None,
            limit: int = 20,
            offset: int = 0,
        ) -> dict[str, Any]:
            """Find tracks by how they sound, described in plain words.

            query is a description such as "calm acoustic for evening coffee" or
            "upbeat electronic for a run". It is matched by meaning against the
            sound of every track (a music-text embedding), and stored words lift
            exact matches, so results are ranked best first by score. Optional
            tags (lowercase) and min_seconds/max_seconds narrow the results.
            Each result has a playable public_url and its cover_url.
            """
            MetadataRules.require_lowercase_tags(tags, "tags")
            return await offload(
                search.search, query, tags, match_all_tags, limit, offset, min_seconds, max_seconds
            )

        @server.tool()
        async def sort_tracks(
            order: Literal["similarity", "newest"] = "similarity", start: str | None = None
        ) -> dict[str, Any]:
            """Arrange the visible library so alike tracks sit together, or return it to newest first.

            - similarity: orders every visible track so neighbors sound alike,
              by the cosine similarity of their CLAP audio embeddings, so alike
              tracks form runs. It starts from start (an exact track name) or
              the newest track. Tracks without an embedding yet are listed and
              shown first; backfill_metadata embeds them. The order is saved:
              the web library, favorites, and list_tracks follow it. Tracks
              added or restored later are slotted in next to their most similar
              neighbors; sort again now and then to tidy the order.
            - newest: clears the saved order.
            """
            return await offload(self.service.showcase.sort, order, start)

        @server.tool()
        async def suggest_playlist(
            description: str,
            minutes: float = 45,
            tags: list[str] | None = None,
            min_track_seconds: float | None = None,
            max_track_seconds: float | None = None,
        ) -> dict[str, Any]:
            """Build a looping playlist that fits a mood or moment, such as "evening coffee vibes".

            Picks tracks that match the description by sound, drops weak fits, and
            orders them to fill about `minutes` while avoiding tracks that sound
            alike. Returns the tracks in play order with public_url and cover_url.
            If the library holds less fitting music than requested, the playlist
            is shorter and the note says to loop it. Nothing is saved: to keep it,
            pass its track names to create_playlist.
            """
            MetadataRules.require_lowercase_tags(tags, "tags")
            return await offload(
                playlists.suggest, description, minutes, tags, min_track_seconds, max_track_seconds
            )

        @server.tool()
        async def get_track_metadata(name: str) -> dict[str, Any]:
            """Return all metadata for one visible track: stored, measured, and embedded.

            Includes the caption, tags, favorite flag, title, artist, generator
            notes, duration, tempo, key, energy, cover_url, size, SHA-256, analysis
            model, timestamps, and public_url, plus what the file itself carries:
            format, codec, sample rate, channels, bitrate, and its text tags
            (embedded_tags).
            ai_generated and ai_signals say whether the tags name an AI music
            generator (such tracks carry the "ai info" tag); missing signals do
            not prove a track is human-made, since re-encoding drops tags.
            """
            return await offload(visible.metadata, name)

        @server.tool()
        async def list_track_metadata(
            limit: int = 50,
            offset: int = 0,
            names: list[str] | None = None,
            detail: Literal["summary", "full"] = "summary",
        ) -> dict[str, Any]:
            """Return metadata for many visible tracks at once, for bulk review and classification.

            Pages newest first like list_tracks (follow next_offset; null on the
            last page), or pass names for an exact batch; missing or hidden names
            are listed under "unavailable".
            - summary (up to 100 per call): the list_tracks fields plus an
              "embedded" object with format, duration, ai_generated, ai_signals,
              generator, title, and artist from the file.
            - full (up to 20 per call): the complete get_track_metadata output
              for each track.
            """
            return await offload(
                visible.metadata_page, limit, offset, search.limit_max, names, detail
            )

        @server.tool()
        async def get_library_stats(top_tags: int = 10) -> dict[str, Any]:
            """Return statistics for the visible library, computed from stored metadata.

            Includes total_tracks, favorite_count, with_cover_count,
            ai_generated_count (tracks whose tags name an AI generator),
            ai_modified_count (tracks replaced via modify_track), total listening
            time, total and average size, the largest track, a count per audio
            format, unique_tag_count, the top_tags most used tags, and the oldest
            and newest updated_at. Hidden tracks are not counted.
            """
            return await offload(visible.stats, top_tags)

        @server.tool()
        async def backfill_metadata() -> dict[str, Any]:
            """Analyze files missing current metadata; idempotent by hash and models.

            Also adds the "ai info" tag to already-indexed AI-generated tracks.
            """
            return await offload(indexer.backfill)

    def _register_delivery_tools(self) -> None:
        server, visible, urls, downloads = (
            self.server,
            self.service.visible,
            self.service.urls,
            self.service.downloads,
        )

        @server.tool()
        def get_track_url(name: str) -> dict[str, str]:
            """Return the public, playable HTTPS URL for one non-hidden stored track."""
            return {"name": name, "url": visible.public_url(name)}

        @server.tool()
        def set_public_base_url(public_base_url: str) -> dict[str, Any]:
            """Change the public HTTPS origin used by all Luna Vibia track URLs.

            Supply the full externally reachable base, including any path prefix,
            for example https://vibia.example.com. Every stored track URL is
            regenerated immediately; no service restart is required.
            """
            return urls.update(public_base_url)

        @server.tool()
        async def download_tracks(names: list[str]) -> dict[str, Any]:
            """Package visible tracks' original files as a downloadable ZIP.

            Use exact filenames returned by list_tracks or search_tracks (at most
            200 tracks, 4 GiB). Give the user download_url exactly as returned; it
            expires at expires_at (24 hours). To play a single track, give its
            public_url instead.
            """
            return await offload(downloads.create_zip, names)

    def _register_playback_tools(self) -> None:
        server, playback = self.server, self.service.playback

        @server.tool()
        async def list_speakers() -> dict[str, Any]:
            """List the speakers connected to the machine running Luna Vibia.

            On Windows these are its connected Bluetooth speakers. Each has a name
            to pass to play_tracks, a description to show the user, and default
            (the output the host plays on now).
            """
            return await offload(playback.speakers)

        @server.tool()
        async def play_tracks(
            names: list[str], speaker: str | None = None, loop: bool = False
        ) -> dict[str, Any]:
            """Play visible tracks out loud on the host machine's speakers, in the given order.

            Use exact names from list_tracks, search_tracks, or suggest_playlist
            (at most 200); set loop=true to repeat the queue, as suggest_playlist
            advises. Starting a new queue stops the current one.

            Pass speaker only when the user names one (for example "on the echo
            dot"): a name or part of a description from list_speakers; it becomes
            the host's output. If it is omitted and only one speaker is connected,
            that one plays. If several are connected, nothing plays: the result
            has status "choose_speaker" and the options; ask the user which one,
            then call again with speaker.

            To move the music to another speaker, use switch_speaker; the same
            queue passed here again also carries on instead of restarting.
            """
            return await offload(playback.play, names, speaker, loop)

        @server.tool()
        async def switch_speaker(speaker: str) -> dict[str, Any]:
            """Move what is playing to another speaker without restarting it.

            speaker is a name or part of a description from list_speakers. The
            current track resumes on it at the second it had reached, and the
            rest of the queue follows. Fails if nothing is playing.
            """
            return await offload(playback.switch_speaker, speaker)

        @server.tool()
        async def stop_playback() -> dict[str, Any]:
            """Stop whatever play_tracks is playing on the host's speakers."""
            return await offload(playback.player.stop)

        @server.tool()
        async def get_volume() -> dict[str, Any]:
            """The volume (0-100) of the speaker the host plays on now, whether it is muted,
            and which speaker that is (name and description)."""
            return await offload(playback.player.volume)

        @server.tool()
        async def change_volume(by: int) -> dict[str, Any]:
            """Turn the speaker the host plays on up (by > 0) or down (by < 0), in percentage
            points from -100 to 100, and return the new volume.

            For "a bit louder" or "turn it down" use about 10; "a lot", about 25. Use
            set_volume for an exact level. Changes the speaker's volume, not Vibia's
            alone: everything playing on that speaker gets louder or quieter.
            """
            return await offload(playback.player.set_volume, None, by)

        @server.tool()
        async def set_volume(percent: int | None = None, muted: bool | None = None) -> dict[str, Any]:
            """Set the speaker the host plays on to percent (0-100), and/or mute (muted=true)
            or unmute it (muted=false). Returns the new volume."""
            if percent is None and muted is None:
                raise ValueError("Give percent, muted, or both.")
            return await offload(playback.player.set_volume, percent, None, muted)

        @server.tool()
        async def get_playback_status() -> dict[str, Any]:
            """Return what is playing: status, speaker, queued tracks, loop, now_playing, and position_seconds.

            track has the playing track's caption, tags, tempo, and key.

            status is idle, playing, finished, or failed (with the track and error).
            speaker and output are where the sound goes right now, read live from
            the host: the output can change after playback starts (for example
            when another Bluetooth speaker connects), and then requested_speaker
            and note say so. Always tell the user the speaker reported here.

            If a track failed with "Nothing was written into output file", call
            repair_audio.
            """
            return await offload(playback.status)

        @server.tool()
        async def repair_audio() -> dict[str, Any]:
            """Repair playback when Vibia cannot reach the host's sound server.

            Use it when playback fails with "Nothing was written into output file"
            or a sound server error. It changes nothing if audio already works.
            Otherwise it restarts WSLg's sound server and replaces Vibia's MCP
            container, so Vibia may not answer for up to a minute and anything
            playing stops. It only starts the repair: follow it with
            get_audio_repair_status, retrying if Vibia is briefly unreachable.
            """
            return await offload(playback.player.repair_audio)

        @server.tool()
        async def get_audio_repair_status() -> dict[str, Any]:
            """How the last repair_audio went: state and log.

            state is not_run, running, finished (audio works), or failed. When it
            failed, the log says what to do next; tell the user.
            """
            return await offload(playback.player.audio_repair_status)

    def _register_playlist_tools(self) -> None:
        server, saved = self.server, self.service.saved_playlists

        @server.tool()
        async def list_playlists() -> dict[str, Any]:
            """List the saved playlists with their descriptions, track counts, and lengths."""
            return await offload(saved.list)

        @server.tool()
        async def get_playlist(name: str) -> dict[str, Any]:
            """Return one saved playlist's tracks in order, with position (1 = first),
            title, artist, duration, tags, cover_url, and public_url.

            Hidden tracks are left out while hidden; a restored track comes back at
            the end. name matches whatever its case.
            """
            return await offload(saved.get, name)

        @server.tool()
        async def create_playlist(
            name: str, description: str | None = None, tracks: list[str] | None = None
        ) -> dict[str, Any]:
            """Save a new playlist, optionally with tracks in order.

            tracks are exact names from list_tracks, search_tracks, or
            suggest_playlist (at most 500). Names are unique whatever their case and
            cannot contain "/".
            """
            return await offload(saved.create, name, description, tracks)

        @server.tool()
        async def update_playlist(
            name: str, new_name: str | None = None, description: str | None = None
        ) -> dict[str, Any]:
            """Rename a playlist and/or replace its description; its tracks stay as they are."""
            return await offload(saved.update, name, new_name, description)

        @server.tool()
        async def delete_playlist(name: str) -> dict[str, Any]:
            """Delete a saved playlist. Its tracks stay in the library."""
            return await offload(saved.delete, name)

        @server.tool()
        async def add_tracks_to_playlist(
            name: str, tracks: list[str], position: int | None = None
        ) -> dict[str, Any]:
            """Add tracks to a playlist, in the given order, at position (1 = first) or at the end.

            Tracks already in it stay where they are (already_there). Unknown or
            hidden names fail the whole call, so nothing half-changes.
            """
            return await offload(saved.add_tracks, name, tracks, position)

        @server.tool()
        async def remove_tracks_from_playlist(name: str, tracks: list[str]) -> dict[str, Any]:
            """Take tracks out of a playlist; they stay in the library. Names not in it are
            listed in not_in_playlist."""
            return await offload(saved.remove_tracks, name, tracks)

        @server.tool()
        async def reorder_playlist(name: str, tracks: list[str]) -> dict[str, Any]:
            """Put a playlist in a new order: tracks names every one of its tracks exactly
            once, first to last. To move a single track, use move_playlist_track."""
            return await offload(saved.reorder, name, tracks)

        @server.tool()
        async def move_playlist_track(name: str, track: str, position: int) -> dict[str, Any]:
            """Move one track within a playlist to position (1 = first; past the end puts it last)."""
            return await offload(saved.move, name, track, position)

        @server.tool()
        async def play_playlist(
            name: str, shuffle: bool = False, loop: bool = False, speaker: str | None = None
        ) -> dict[str, Any]:
            """Play a saved playlist out loud on the host machine's speakers.

            shuffle=true plays it in a random order without changing the saved
            order; the result's order says what plays. loop=true repeats it. speaker
            works as in play_tracks: pass it only when the user names one, and if the
            result is "choose_speaker", ask which and call again. Starting this stops
            what was playing.
            """
            return await offload(saved.play, name, shuffle, loop, speaker)

    def _register_mutation_tools(self) -> None:
        server, visible, sources, uploads = (
            self.server,
            self.service.visible,
            self.sources,
            self.service.uploads,
        )

        def upload(name, base64_data, track_url, file, given, cover_url, cover_art):
            source = sources.resolve(base64_data, track_url, file.model_dump() if file else None)
            return visible.upload_with_cover(
                name or source.suggested_name, source.data, given, cover_url, cover_art
            )

        @server.tool(meta=UPLOAD_FILE_PARAMS_META)
        async def upload_track(
            name: str | None = None,
            file: FileInput = None,
            track_url: str | None = None,
            content_base64: str | None = None,
            title: str | None = None,
            artist: str | None = None,
            notes: str | None = None,
            cover_url: str | None = None,
            cover_file: ImageFileInput = None,
            cover_content_base64: str | None = None,
        ) -> dict[str, Any]:
            """Add a music track (MP3, WAV, FLAC, OGG/Opus, M4A) with its cover art; it is analyzed and captioned.

            Provide exactly one audio source:
            - file: an audio file you generated or the user attached (ChatGPT supplies it).
            - track_url: a public HTTPS audio URL or an audio data URL.
            - content_base64: Base64 audio bytes; only practical for short clips.
            To upload a local file from a shell or code sandbox, use
            create_upload_link instead of Base64.

            When you generated the music, pass the prompt or style you used as
            notes (and title/artist if any): it is stored with the track and
            sharpens its caption and tags. Call this as soon as the music exists,
            before generating cover art, so that the song is saved first; copy a
            track_url exactly, character by character. Then follow the result's
            cover_hint: generate the art and pass it to update_track_cover.

            Every cover shows the song's title, written clearly and spelled
            exactly. Art you already have can go in this same call, as cover_file
            (an image file), cover_url (a public HTTPS image URL or image data
            URL), or cover_content_base64. The art is stored in Luna Visia, tagged
            "cover art" and "luna vibia", and set as the track's cover.

            A Luna Visia public_url as cover_url (an immutable
            .../api/public/images/<image-id> URL) links that image instead; use it
            only for an image that already shows this track's title. It is checked
            against Visia, tagged "luna vibia", and rejected if it is missing or a
            Luna Vita food image. Without any cover the track
            gets the Luna Vibia audio placeholder and the result has a cover_hint:
            follow it straight away with update_track_cover.

            The track is saved before new cover art is stored. If the art cannot
            be stored, the result's cover_error says so: retry with
            update_track_cover rather than uploading the track again.

            name is optional. The extension is corrected to match the audio
            format, a taken name gets a numeric suffix, and an exact duplicate of a
            stored track returns status "duplicate" instead of a second copy.
            Maximum size: 200 MiB. Analysis takes about half a minute.
            """
            given = {"title": title, "artist": artist, "notes": notes}
            cover_art = {
                "file": cover_file.model_dump() if cover_file else None,
                "content_base64": cover_content_base64,
            }
            try:
                return await offload(upload, name, content_base64, track_url, file, given, cover_url, cover_art)
            except Exception as error:
                source = {
                    "file": file,
                    "track_url": track_url,
                    "content_base64": content_base64,
                    "cover_file": cover_file,
                    "cover_url": cover_url,
                    "cover_content_base64": cover_content_base64,
                }
                log_tool_failure("upload_track", name or "(unnamed)", source, error)
                raise

        @server.tool()
        def create_upload_link(name: str, replace: bool = False) -> dict[str, Any]:
            """Create a single-use HTTPS link for uploading a local audio file.

            Use this when you can run commands (a shell or code sandbox) and have
            the track as a file: POST its bytes to upload_url, for example with the
            returned curl_example. The link expires after 15 minutes. With
            replace=true, name must be an existing visible track to overwrite.
            After a new upload, give it a cover: generate cover art and pass it to
            update_track_cover (the upload's cover_hint says so too).
            """
            return uploads.create_link(name, replace)

        @server.tool(meta=FILE_PARAMS_META)
        async def modify_track(
            name: str,
            content_base64: str | None = None,
            track_url: str | None = None,
            file: FileInput = None,
        ) -> dict[str, Any]:
            """Analyze and atomically replace a non-hidden track's audio and metadata.

            Provide exactly one of file, track_url, or content_base64; the new audio
            must have the same format as the existing file's extension. The title,
            artist, notes, and cover are kept.
            """

            def replace() -> dict[str, Any]:
                source = sources.resolve(content_base64, track_url, file.model_dump() if file else None)
                return {"status": "modified", **visible.ingest_bytes(name, source.data, replace=True)}

            return await offload(replace)

    def _register_cover_tools(self) -> None:
        server, visible = self.server, self.service.visible

        @server.tool()
        async def set_track_cover(name: str, cover_url: str | None = None) -> dict[str, Any]:
            """Set a track's cover art to a Luna Visia image, or to the audio placeholder.

            Every cover shows its song's title, so link only a Visia image that
            already shows this track's title (search_images(tags=["luna vibia"])
            lists the covers in Visia), passing its public_url: an immutable
            .../api/public/images/<image-id> URL. It is checked against Luna Visia,
            tagged "luna vibia" and "cover art" there, and rejected if the image is
            missing, hidden, or a Luna Vita food image. Omit cover_url for the Luna
            Vibia audio placeholder. Never pass a filename-based URL or data URI.
            To use cover art you generated, call update_track_cover instead; for
            many tracks at once, set_track_covers.
            """
            return {"status": "cover_updated", **await offload(visible.set_cover, name, cover_url, True)}

        @server.tool(meta=FILE_PARAMS_META)
        async def update_track_cover(
            name: str,
            file: ImageFileInput = None,
            image_url: str | None = None,
            content_base64: str | None = None,
        ) -> dict[str, Any]:
            """Store new cover art in Luna Visia and set it as a track's cover, in one call.

            Use this when the user asks to generate or change a track's cover, or
            when an upload returns a cover_hint. If you can generate images, first
            create cover art that fits the track's mood and genre with the song's
            title written clearly and spelled exactly on it (its stored title, else
            its filename in words), landscape with a 3:2 aspect ratio (4.5 x 3,
            e.g. 1536x1024), then pass exactly one of:
            - file: the image you generated or the user attached (ChatGPT supplies it).
            - image_url: a public HTTPS image URL, or an image data URL.
            - content_base64: Base64 image bytes; only practical for small images.
            The image is captioned and tagged "cover art" and "luna vibia" in Visia;
            the cover only changes once Visia has stored it, and retrying with the
            same image is safe. A Luna Visia public_url as image_url is linked
            without storing, and refused if it is a Luna Vita food image.
            If passing a file fails, give it to Luna Visia's upload_image instead,
            then call this with the public_url it returns as image_url.
            """
            source = {
                "file": file.model_dump() if file else None,
                "image_url": image_url,
                "content_base64": content_base64,
            }
            try:
                return {"status": "cover_updated", **await offload(visible.update_cover, name, source)}
            except Exception as error:
                log_tool_failure("update_track_cover", name, source, error)
                raise

        @server.tool()
        async def draw_track_cover(name: str, details: str = "") -> dict[str, Any]:
            """Have Luna's own image model (on Luna Sentia, this machine's GPU) draw a track's cover art.

            Use it when the user asks for a cover drawn locally, or when a track needs
            cover art and you cannot generate images yourself. The cover shows the
            song's title and fits its caption and tags; details optionally adds what
            it should show ("a rainy neon street"). It draws in the background, in one
            to four minutes; once drawn it is stored in Luna Visia and set as the
            cover, as update_track_cover does. Tell the user it is being drawn;
            get_track_cover_drawing says how it is going. Asking again while one is
            drawing returns that drawing.
            """
            return await offload(visible.draw_cover, name, details)

        @server.tool()
        def get_track_cover_drawing(drawing_id: str) -> dict[str, Any]:
            """How a draw_track_cover drawing is going: queued, reading, drawing, storing,
            done (with the track under result) or failed (with error)."""
            return visible.drawing(drawing_id)

        @server.tool()
        async def set_track_covers(covers: CoverRequests) -> dict[str, Any]:
            """Set the covers of up to 100 tracks at once to Luna Visia images or the placeholder.

            The same rules as set_track_cover apply to each entry: a cover_url
            must be a Luna Visia public_url of an image showing that track's
            title, and it is tagged "luna vibia" there; no cover_url sets the
            audio placeholder. Each entry is independent: successes are listed
            under "updated" and per-track errors under "failed". Find the tracks
            to change with search_track_covers.
            """
            pairs = [(cover.name, cover.cover_url) for cover in covers]
            return {"status": "covers_updated", **await offload(visible.set_covers, pairs)}

        @server.tool()
        def search_track_covers(
            cover: Literal["any", "art", "placeholder", "none"] = "any",
            image_url: str | None = None,
            query: str = "",
            limit: int = 50,
            offset: int = 0,
        ) -> dict[str, Any]:
            """Find tracks by their cover art, to review or fix covers in bulk.

            - cover: "art" (a real cover), "placeholder" (the audio placeholder,
              still needing art), "none", or "any".
            - image_url: a Luna Visia public_url; lists the tracks using that image.
            - query: words that must all appear in the name, title, or artist.
            Each result has the track's name, the title its cover should show,
            artist, cover_url, and cover kind; cover_counts counts every match by
            kind. Follow next_offset for more. Then generate art showing each
            title for update_track_cover, or relink many with set_track_covers.
            """
            return visible.search_covers(cover, image_url, query, limit, offset, self.service.search.limit_max)

        @server.tool()
        def update_track_metadata(
            name: str,
            caption: str | None = None,
            add_tags: list[str] | None = None,
            remove_tags: list[str] | None = None,
        ) -> dict[str, Any]:
            """Edit a visible track's caption and add or remove searchable tags.

            Tags must be lowercase; a tag containing capital letters is rejected
            and nothing is changed. The "ai info" tag cannot be removed from
            tracks whose embedded tags name an AI music generator.
            """
            MetadataRules.require_lowercase_tags(add_tags, "add_tags")
            MetadataRules.require_lowercase_tags(remove_tags, "remove_tags")
            change = MetadataChange(caption, add_tags, remove_tags)
            return {"status": "metadata_updated", **visible.update_metadata(name, change)}

        @server.tool()
        async def update_tracks_metadata(updates: MetadataUpdates) -> dict[str, Any]:
            """Edit captions and add or remove tags on up to 100 visible tracks at once.

            Each entry is applied independently: successes are listed under
            "updated" and per-track errors under "failed" (for example a missing
            name, too many tags, or removing "ai info" from an AI-generated track).
            Tags must be lowercase; any capitalized tag rejects the whole batch
            and nothing is changed.
            """
            for update in updates:
                MetadataRules.require_lowercase_tags(update.add_tags, f"add_tags for {update.name!r}")
                MetadataRules.require_lowercase_tags(update.remove_tags, f"remove_tags for {update.name!r}")
            changes = [
                (update.name, MetadataChange(update.caption, update.add_tags, update.remove_tags))
                for update in updates
            ]
            return {"status": "metadata_updated", **await offload(visible.update_metadata_many, changes)}

        @server.tool()
        async def rename_tracks(renames: RenameRequests) -> dict[str, Any]:
            """Rename up to 100 visible tracks at once, applied in the given order.

            The same rules as rename_track apply to each: only letters, numbers,
            and underscores, the extension unchanged, and the immutable ID and
            public URL kept. Each rename is independent: successes are listed
            under "renamed" and per-track errors under "failed".
            """
            pairs = [(rename.name, rename.new_name) for rename in renames]
            return {"status": "renamed", **await offload(visible.rename_many, pairs)}

        @server.tool()
        def rename_track(name: str, new_name: str) -> dict[str, Any]:
            """Rename a track using only letters, numbers, and underscores.

            Keep the existing file extension. Spaces, hyphens, and other special
            characters are not allowed. The immutable ID and public URL remain
            unchanged.
            """
            return visible.rename(name, new_name)

        @server.tool()
        def set_favorite_tracks(names: list[str], favorite: bool) -> dict[str, Any]:
            """Add or remove visible tracks from Favorites.

            Use exact filenames returned by list_tracks or search_tracks. Set
            favorite to true to add the tracks or false to remove them.
            """
            return visible.set_favorite(names, favorite)

        @server.tool()
        async def set_starter_tracks(names: list[str] | None = None, included: bool = True) -> dict[str, Any]:
            """Owner only: choose the tracks everyone starts with in their own library.

            Omit names for every visible track that is not a favorite, or list exact
            filenames. Hidden tracks and favorites are never included. Everyone gets
            their own copy, including people who joined earlier. Setting included to
            false stops further copies; copies people already have stay theirs.
            """
            return await offload(self.service.starter.choose, names, included)

        @server.tool()
        def remove_track(name: str) -> dict[str, str]:
            """Remove a non-hidden track and its persisted metadata consistently."""
            return visible.remove(name)

        @server.tool()
        async def remove_tracks(names: list[str]) -> dict[str, Any]:
            """Permanently remove up to 100 visible tracks and their metadata at once.

            Use exact names from list_tracks, search_tracks, or list_track_metadata;
            for example, to remove every track tagged "draft", page
            search_tracks(tags=["draft"]) and pass the names here. Deletion cannot be
            undone, so confirm the selection with the user first. Each removal is independent:
            successes are listed under "removed" and per-track errors (such as a
            missing or hidden name) under "failed".
            """
            return {"status": "deleted", **await offload(visible.remove_many, names)}
