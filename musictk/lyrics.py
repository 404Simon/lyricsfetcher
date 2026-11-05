"""Lyrics fetching functionality for audio files."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import shutil
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

import aiohttp
from mutagen._file import File

from musictk.retry import TRANSIENT_HTTP_RETRY

if TYPE_CHECKING:
    from collections.abc import Sequence


class TrackMetadata(TypedDict):
    """Metadata read from an audio file and sent to the lyrics service."""

    title: str
    artist: NotRequired[str]
    album: NotRequired[str]
    duration: NotRequired[int]


class LyricsResult(TypedDict, total=False):
    """A lyrics hit returned by the lrclib search API."""

    id: int
    trackName: str
    artistName: str
    albumName: str
    duration: float
    syncedLyrics: str
    plainLyrics: str


# Featuring credits are stored inconsistently by lrclib (sometimes in the
# title, sometimes in the artist field), so they are stripped before matching.
_FEAT_BRACKET_RE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_FEAT_INLINE_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\b.*$", re.IGNORECASE)
_ARTIST_LIST_RE = re.compile(r"\s*[;,]\s*")
# Versions that must not be substituted for a normal vocal track.
_VERSION_MARKERS = frozenset(
    {"instrumental", "karaoke", "a cappella", "acapella", "paused"}
)

# Candidate scoring weights. Title dominates, duration disambiguates versions
# (e.g. an original vs. a remix), and synced lyrics are preferred.
_TITLE_WEIGHT = 4.0
_ARTIST_WEIGHT = 1.5
_SYNCED_BONUS = 0.5
_WRONG_VERSION_PENALTY = -5.0
_DURATION_BONUSES: tuple[tuple[float, float], ...] = (
    (3.0, 2.0),
    (10.0, 1.5),
    (20.0, 0.5),
)
_DURATION_MISMATCH_PENALTY = -1.0


class LyricsFetcher:
    API_BASE_URL: str = "https://lrclib.net"
    USER_AGENT: str = "musictk v0.1.0 (https://github.com/404Simon/musictk)"
    DEFAULT_REQUEST_INTERVAL: float = 1.0
    RATE_LIMIT_JITTER: float = 0.3
    MIN_TITLE_SIMILARITY: float = 0.5
    MATCH_ACCEPT_SCORE: float = 5.0
    SUPPORTED_FORMATS: frozenset[str] = frozenset(
        {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus"}
    )

    def __init__(
        self,
        base_path: str | Path,
        lyrics_dir: str | Path | None = None,
        request_interval: float = DEFAULT_REQUEST_INTERVAL,
    ) -> None:
        self.base_path = Path(base_path)
        self.lyrics_dir = (
            Path(lyrics_dir) if lyrics_dir else Path.home() / "Music" / "mpd" / "lyrics"
        )
        self.lyrics_dir.mkdir(parents=True, exist_ok=True)
        self.logger = self._setup_logging()
        self.request_interval = max(request_interval, 0.0)
        # lrclib asks clients to send requests sequentially and to space them out,
        # so a single lock serializes all requests instead of allowing bursts.
        self.request_lock = asyncio.Lock()
        self._next_request_at: float = 0.0

    def _setup_logging(self) -> logging.Logger:
        log_dir = self.base_path if self.base_path.is_dir() else self.base_path.parent
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s - %(levelname)s - %(message)s",
            handlers=[
                logging.FileHandler(log_dir / "lyrics_fetcher.log"),
                logging.StreamHandler(),
            ],
        )
        return logging.getLogger(__name__)

    def lrc_paths(self, audio_file_path: Path) -> list[Path]:
        """Return the locations where lyrics for an audio file are stored."""
        lrc_filename = audio_file_path.stem + ".lrc"
        paths = (
            self.lyrics_dir / lrc_filename,
            audio_file_path.with_suffix(".lrc"),
        )
        # Deduplicate while preserving order (lyrics dir may be the audio dir).
        return list(dict.fromkeys(paths))

    def sync_lrc_copies(self, audio_file_path: Path) -> bool:
        """Copy an existing LRC file to any location where it is missing.

        Returns ``True`` when at least one copy existed and every configured
        location now has one.
        """
        lrc_paths = self.lrc_paths(audio_file_path)
        source = next((path for path in lrc_paths if path.exists()), None)
        if source is None:
            return False

        try:
            for lrc_path in lrc_paths:
                if lrc_path == source or lrc_path.exists():
                    continue
                lrc_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, lrc_path)
                self.logger.info(f"Copied existing LRC to {lrc_path}")
        except OSError as e:
            self.logger.error(
                f"Could not copy existing LRC for {audio_file_path.name}: {e}"
            )
            return False

        return True

    def _audio_files(self) -> list[Path]:
        if self.base_path.is_file():
            if self.base_path.suffix.lower() not in self.SUPPORTED_FORMATS:
                self.logger.warning(
                    f"File {self.base_path} is not a supported audio format"
                )
                return []
            return [self.base_path]

        if self.base_path.is_dir():
            return [
                path
                for path in self.base_path.rglob("*")
                if path.is_file() and path.suffix.lower() in self.SUPPORTED_FORMATS
            ]

        return []

    def find_audio_files(self) -> list[Path]:
        """Return audio files that still need lyrics fetched."""
        missing: list[Path] = []

        for file_path in self._audio_files():
            if any(path.exists() for path in self.lrc_paths(file_path)):
                self.sync_lrc_copies(file_path)
                self.logger.info(f"LRC already exists for {file_path.name}")
            else:
                missing.append(file_path)

        return missing

    async def _throttle(self) -> None:
        """Wait for the next request slot to keep requests spaced out.

        Must be called while holding ``request_lock``.
        """
        wait = self._next_request_at - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._next_request_at = time.monotonic() + self.request_interval

    @staticmethod
    def _parse_retry_after(value: str | None) -> float | None:
        if value is None:
            return None
        try:
            return max(float(value), 0.0)
        except ValueError:
            return None

    def _retry_delay(self, attempt: int, status: int, retry_after: str | None) -> float:
        if status != 429:
            return TRANSIENT_HTTP_RETRY.delay(attempt, retry_after)

        # lrclib requires Retry-After to be honored in full, not capped by the
        # generic backoff limit, and asks for jitter to avoid synchronized retries.
        parsed_retry_after = self._parse_retry_after(retry_after)
        base_delay = (
            parsed_retry_after
            if parsed_retry_after is not None
            else TRANSIENT_HTTP_RETRY.delay(attempt)
        )
        return base_delay * (1.0 + random.uniform(0.0, self.RATE_LIMIT_JITTER))

    @staticmethod
    def _strip_featuring(text: str) -> str:
        """Remove featuring credits that lrclib may keep in either field."""
        cleaned = _FEAT_BRACKET_RE.sub("", text)
        cleaned = _FEAT_INLINE_RE.sub("", cleaned)
        return cleaned.strip(" \u2013\u2014-")

    @classmethod
    def _primary_artist(cls, artist: str) -> str:
        primary = _FEAT_INLINE_RE.sub("", artist)
        primary = _ARTIST_LIST_RE.split(primary, maxsplit=1)[0]
        return primary.strip()

    @staticmethod
    def _normalize_for_match(text: str) -> str:
        normalized = unicodedata.normalize("NFKD", text)
        normalized = "".join(
            char for char in normalized if not unicodedata.combining(char)
        )
        normalized = re.sub(r"[^\w]+", " ", normalized.casefold())
        return " ".join(normalized.replace("_", " ").split())

    @staticmethod
    def _has_version_marker(text: str) -> bool:
        normalized = text.casefold()
        return any(marker in normalized for marker in _VERSION_MARKERS)

    @classmethod
    def _title_similarity(cls, title: str, candidate_title: str) -> float | None:
        normalized_title = cls._normalize_for_match(title)
        normalized_candidate = cls._normalize_for_match(candidate_title)
        if not normalized_title or not normalized_candidate:
            return None

        similarity = SequenceMatcher(
            None, normalized_title, normalized_candidate
        ).ratio()
        if similarity < cls.MIN_TITLE_SIMILARITY:
            return None
        return similarity

    @classmethod
    def _artist_similarity(cls, artist: str, candidate_artist: str) -> float:
        normalized_artist = cls._normalize_for_match(artist)
        normalized_candidate = cls._normalize_for_match(candidate_artist)
        if not normalized_artist or not normalized_candidate:
            return 0.5

        if normalized_artist in normalized_candidate or (
            normalized_candidate in normalized_artist
        ):
            return 1.0
        return SequenceMatcher(None, normalized_artist, normalized_candidate).ratio()

    @staticmethod
    def _duration_bonus(
        duration: int | None, candidate_duration: float | None
    ) -> float:
        if duration is None or candidate_duration is None:
            return 0.0

        difference = abs(duration - candidate_duration)
        for tolerance, bonus in _DURATION_BONUSES:
            if difference <= tolerance:
                return bonus
        return _DURATION_MISMATCH_PENALTY

    def _score_result(
        self, result: LyricsResult, metadata: TrackMetadata
    ) -> float | None:
        """Score a search hit against the file's metadata.

        Returns ``None`` when the hit is not a plausible match.
        """
        if not result.get("syncedLyrics") and not result.get("plainLyrics"):
            return None

        title = self._strip_featuring(metadata["title"])
        candidate_title = result.get("trackName", "")
        title_similarity = self._title_similarity(title, candidate_title)
        if title_similarity is None:
            return None

        artist = self._primary_artist(metadata.get("artist", ""))
        artist_similarity = self._artist_similarity(
            artist, result.get("artistName", "")
        )

        score = (
            title_similarity * _TITLE_WEIGHT + artist_similarity * _ARTIST_WEIGHT
        )
        score += self._duration_bonus(
            metadata.get("duration"), result.get("duration")
        )
        if result.get("syncedLyrics"):
            score += _SYNCED_BONUS

        # Never silently swap in an instrumental/karaoke version.
        if self._has_version_marker(candidate_title) and not self._has_version_marker(
            title
        ):
            score += _WRONG_VERSION_PENALTY

        return score

    @classmethod
    def _search_variants(cls, metadata: TrackMetadata) -> list[dict[str, str]]:
        """Build search queries from most to least specific.

        Album names are intentionally omitted: lrclib stores them with many
        spelling variants ("Deluxe", "Deluxe Edition", "Limited Babo
        Edition", ...), and requiring one makes the search too strict.
        """
        title = cls._strip_featuring(metadata["title"]).strip()
        artist = cls._primary_artist(metadata.get("artist", ""))

        variants: list[dict[str, str]] = []
        if title and artist:
            variants.append({"track_name": title, "artist_name": artist})
            variants.append({"q": f"{title} {artist}"})
        if title:
            variants.append({"q": title})
        elif artist:
            variants.append({"q": artist})

        unique: list[dict[str, str]] = []
        for variant in variants:
            if variant not in unique:
                unique.append(variant)
        return unique

    def extract_metadata(self, file_path: Path) -> TrackMetadata | None:
        try:
            audio_file = File(file_path)
            if audio_file is None:
                self.logger.warning(f"Could not read metadata from {file_path}")
                return None

            metadata: TrackMetadata = {"title": file_path.stem}

            if hasattr(audio_file, "tags") and audio_file.tags:
                tags = audio_file.tags

                title_keys = ["TIT2", "TITLE", "\xa9nam", "Title"]
                for key in title_keys:
                    if key in tags:
                        metadata["title"] = str(tags[key][0])
                        break

                artist_keys = ["TPE1", "ARTIST", "\xa9ART", "Artist"]
                for key in artist_keys:
                    if key in tags:
                        metadata["artist"] = str(tags[key][0])
                        break

                album_keys = ["TALB", "ALBUM", "\xa9alb", "Album"]
                for key in album_keys:
                    if key in tags:
                        metadata["album"] = str(tags[key][0])
                        break

            if hasattr(audio_file, "info") and hasattr(audio_file.info, "length"):
                metadata["duration"] = int(audio_file.info.length)

            return metadata

        except Exception as e:
            self.logger.error(f"Error extracting metadata from {file_path}: {e}")
            return None

    @staticmethod
    def _parse_search_payload(payload: object) -> list[LyricsResult]:
        if not isinstance(payload, list):
            return []
        return [
            cast("LyricsResult", item) for item in payload if isinstance(item, dict)
        ]

    async def _search_request(
        self, session: aiohttp.ClientSession, params: dict[str, str]
    ) -> list[LyricsResult] | None:
        url = f"{self.API_BASE_URL}/api/search"
        headers = {"User-Agent": self.USER_AGENT}

        async with self.request_lock:
            for attempt in range(1, TRANSIENT_HTTP_RETRY.max_attempts + 1):
                await self._throttle()
                delay = 0.0
                try:
                    async with session.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as response:
                        if response.status in TRANSIENT_HTTP_RETRY.retryable_statuses:
                            retry_after = response.headers.get("Retry-After")
                            await response.read()
                            if attempt == TRANSIENT_HTTP_RETRY.max_attempts:
                                self.logger.error(
                                    "Lyrics service still unavailable after %d "
                                    "attempts (HTTP %d) for %s",
                                    attempt,
                                    response.status,
                                    params,
                                )
                                return None

                            delay = self._retry_delay(
                                attempt, response.status, retry_after
                            )
                            if response.status == 429:
                                self.logger.warning(
                                    "Lyrics service rate limit hit; retrying in "
                                    "%.1fs (attempt %d/%d)",
                                    delay,
                                    attempt + 1,
                                    TRANSIENT_HTTP_RETRY.max_attempts,
                                )
                            else:
                                self.logger.warning(
                                    "Lyrics service returned HTTP %d; retrying in "
                                    "%.1fs (attempt %d/%d)",
                                    response.status,
                                    delay,
                                    attempt + 1,
                                    TRANSIENT_HTTP_RETRY.max_attempts,
                                )
                        else:
                            response.raise_for_status()
                            payload: object = await response.json()
                            return self._parse_search_payload(payload)

                    await asyncio.sleep(delay)
                except (aiohttp.ClientConnectionError, TimeoutError) as e:
                    if attempt == TRANSIENT_HTTP_RETRY.max_attempts:
                        self.logger.error(
                            "Lyrics request failed after %d attempts: %s", attempt, e
                        )
                        return None

                    delay = TRANSIENT_HTTP_RETRY.delay(attempt)
                    self.logger.warning(
                        "Temporary lyrics request error: %s; retrying in %.1fs "
                        "(attempt %d/%d)",
                        e,
                        delay,
                        attempt + 1,
                        TRANSIENT_HTTP_RETRY.max_attempts,
                    )
                    await asyncio.sleep(delay)
                except aiohttp.ClientError as e:
                    self.logger.error(f"Error searching lyrics: {e}")
                    return None
                except json.JSONDecodeError as e:
                    self.logger.error(f"Error parsing API response: {e}")
                    return None

        return None

    async def search_lyrics(
        self, session: aiohttp.ClientSession, metadata: TrackMetadata
    ) -> LyricsResult | None:
        best_result: LyricsResult | None = None
        best_score = float("-inf")
        seen_ids: set[int] = set()

        for params in self._search_variants(metadata):
            self.logger.info(f"Searching lyrics with params: {params}")
            results = await self._search_request(session, params)
            if not results:
                continue

            for result in results:
                result_id = result.get("id")
                if result_id is not None:
                    if result_id in seen_ids:
                        continue
                    seen_ids.add(result_id)

                score = self._score_result(result, metadata)
                if score is not None and score > best_score:
                    best_score = score
                    best_result = result

            if best_result is not None and best_score >= self.MATCH_ACCEPT_SCORE:
                break

        if best_result is not None and best_score >= self.MATCH_ACCEPT_SCORE:
            return best_result

        return None

    def save_lrc_file(
        self, audio_file_path: Path, lyrics_data: LyricsResult
    ) -> bool:
        try:
            lrc_paths = self.lrc_paths(audio_file_path)

            lyrics_content = lyrics_data.get("syncedLyrics")
            if not lyrics_content:
                lyrics_content = lyrics_data.get("plainLyrics")

            if not lyrics_content:
                self.logger.warning(
                    f"No lyrics content found for {audio_file_path.name}"
                )
                return False

            lines: list[str] = []
            if lyrics_data.get("trackName"):
                lines.append(f"[ti:{lyrics_data['trackName']}]")
            if lyrics_data.get("artistName"):
                lines.append(f"[ar:{lyrics_data['artistName']}]")
            if lyrics_data.get("albumName"):
                lines.append(f"[al:{lyrics_data['albumName']}]")
            if lyrics_data.get("duration"):
                duration = int(lyrics_data["duration"])
                minutes = duration // 60
                seconds = duration % 60
                lines.append(f"[length:{minutes:02d}:{seconds:02d}]")

            lines.append("")
            lines.append(lyrics_content)
            content = "\n".join(lines)

            for lrc_path in lrc_paths:
                lrc_path.parent.mkdir(parents=True, exist_ok=True)
                lrc_path.write_text(content, encoding="utf-8")

            written = ", ".join(str(path) for path in lrc_paths)
            self.logger.info(f"Saved lyrics to {written}")
            return True

        except Exception as e:
            self.logger.error(f"Error saving LRC file: {e}")
            return False

    async def process_file(
        self, session: aiohttp.ClientSession, file_path: Path
    ) -> bool:
        self.logger.info(f"Processing: {file_path}")

        metadata = self.extract_metadata(file_path)
        if not metadata:
            self.logger.error(f"Could not extract metadata from {file_path}")
            return False

        lyrics_data = await self.search_lyrics(session, metadata)
        if not lyrics_data:
            self.logger.warning(f"No lyrics found for {file_path.name}")
            return False

        if not lyrics_data.get("syncedLyrics"):
            self.logger.info(
                f"Only plain lyrics available for {file_path.name}; "
                "saving without timestamps"
            )

        return self.save_lrc_file(file_path, lyrics_data)

    async def run(self) -> None:
        if not self.base_path.exists():
            self.logger.error(f"Path does not exist: {self.base_path}")
            return

        path_type = "file" if self.base_path.is_file() else "directory"
        self.logger.info(f"Starting lyrics fetch for {path_type}: {self.base_path}")

        audio_files = self.find_audio_files()
        if not audio_files:
            self.logger.info("No audio files found that need lyrics")
            return

        self.logger.info(f"Found {len(audio_files)} audio files to process")

        async with aiohttp.ClientSession() as session:
            tasks = [self.process_file(session, file_path) for file_path in audio_files]
            results: Sequence[bool | BaseException] = await asyncio.gather(
                *tasks, return_exceptions=True
            )

        success_count = 0
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                self.logger.error(f"Error processing {audio_files[i]}: {result}")
            elif result:
                success_count += 1

        self.logger.info(
            f"Completed: {success_count}/{len(audio_files)} files "
            f"processed successfully"
        )
