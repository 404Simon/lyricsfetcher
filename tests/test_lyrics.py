from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from musictk.lyrics import LyricsFetcher

LYRICS = {"syncedLyrics": "[00:00.00]Hello", "trackName": "Song"}


class SaveLrcFileTests(TestCase):
    def test_saves_lyrics_next_to_audio_file_and_in_lyrics_dir(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            audio_file = music_dir / "song.mp3"
            audio_file.touch()
            lyrics_dir = root / "lyrics"

            fetcher = LyricsFetcher(music_dir, lyrics_dir)

            self.assertTrue(fetcher.save_lrc_file(audio_file, LYRICS))
            self.assertTrue((music_dir / "song.lrc").exists())
            self.assertTrue((lyrics_dir / "song.lrc").exists())
            self.assertEqual(
                (music_dir / "song.lrc").read_text(encoding="utf-8"),
                (lyrics_dir / "song.lrc").read_text(encoding="utf-8"),
            )

    def test_writes_only_once_when_lyrics_dir_is_the_audio_dir(self) -> None:
        with TemporaryDirectory() as tmp:
            music_dir = Path(tmp)
            audio_file = music_dir / "song.mp3"
            audio_file.touch()

            fetcher = LyricsFetcher(music_dir, music_dir)
            self.assertEqual(
                fetcher.lrc_paths(audio_file),
                [music_dir / "song.lrc"],
            )
            self.assertTrue(fetcher.save_lrc_file(audio_file, LYRICS))

    def test_existing_sidecar_skips_audio_file(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            audio_file = music_dir / "song.mp3"
            audio_file.touch()
            (music_dir / "song.lrc").touch()

            fetcher = LyricsFetcher(music_dir, root / "lyrics")

            self.assertEqual(fetcher.find_audio_files(), [])

    def test_existing_lrc_is_copied_to_missing_locations(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            lyrics_dir = root / "lyrics"
            lyrics_dir.mkdir()
            audio_file = music_dir / "song.mp3"
            audio_file.touch()
            central_lrc = lyrics_dir / "song.lrc"
            central_lrc.write_text("[00:00.00]Hello", encoding="utf-8")

            fetcher = LyricsFetcher(music_dir, lyrics_dir)

            self.assertEqual(fetcher.find_audio_files(), [])
            self.assertTrue((music_dir / "song.lrc").exists())
            self.assertEqual(
                (music_dir / "song.lrc").read_text(encoding="utf-8"),
                "[00:00.00]Hello",
            )

    def test_sidecar_is_copied_to_central_lyrics_dir(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            music_dir = root / "music"
            music_dir.mkdir()
            lyrics_dir = root / "lyrics"
            audio_file = music_dir / "song.mp3"
            audio_file.touch()
            (music_dir / "song.lrc").write_text("[00:00.00]Hello", encoding="utf-8")

            fetcher = LyricsFetcher(music_dir, lyrics_dir)

            self.assertEqual(fetcher.find_audio_files(), [])
            self.assertTrue((lyrics_dir / "song.lrc").exists())

    def test_sync_lrc_copies_returns_false_without_existing_lrc(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio_file = root / "song.mp3"
            audio_file.touch()

            fetcher = LyricsFetcher(root, root / "lyrics")

            self.assertFalse(fetcher.sync_lrc_copies(audio_file))


class LyricsMatchingTests(TestCase):
    def setUp(self) -> None:
        with TemporaryDirectory() as tmp:
            self.fetcher = LyricsFetcher(tmp, request_interval=0)

    def test_strip_featuring_handles_bracket_and_inline_credits(self) -> None:
        self.assertEqual(
            LyricsFetcher._strip_featuring("Song (feat. Someone)"),
            "Song",
        )
        self.assertEqual(
            LyricsFetcher._strip_featuring("Song [ft. Someone]"),
            "Song",
        )
        self.assertEqual(
            LyricsFetcher._strip_featuring("Song feat. Someone"),
            "Song",
        )

    def test_primary_artist_keeps_non_feature_names(self) -> None:
        self.assertEqual(
            LyricsFetcher._primary_artist("Haftbefehl feat. DOE & CAPO"),
            "Haftbefehl",
        )
        self.assertEqual(LyricsFetcher._primary_artist("Celo & Abdi"), "Celo & Abdi")

    def test_search_variants_strip_features_and_omit_album(self) -> None:
        metadata = {
            "title": "Seele (Babos Remix) (feat. MoTrip & Celo & Abdi)",
            "artist": "Haftbefehl",
            "album": "Russisch Roulette (Deluxe)",
        }

        variants = LyricsFetcher._search_variants(metadata)

        self.assertEqual(
            variants[0],
            {"track_name": "Seele (Babos Remix)", "artist_name": "Haftbefehl"},
        )
        self.assertTrue(all("album_name" not in variant for variant in variants))

    def test_remix_match_beats_wrong_original_despite_synced_lyrics(self) -> None:
        metadata = {
            "title": "Azzlackz sterben jung 2 (Babos Remix) (feat. Celo & Abdi)",
            "artist": "Haftbefehl",
            "duration": 207,
        }
        original = {
            "trackName": "Azzlackz sterben jung 2",
            "artistName": "Haftbefehl",
            "duration": 209,
            "syncedLyrics": "[00:00.00]wrong version",
        }
        remix = {
            "trackName": "Azzlackz sterben jung 2 (Babos Remix)",
            "artistName": "Haftbefehl",
            "duration": 207,
            "plainLyrics": "right version",
        }

        original_score = self.fetcher._score_result(original, metadata)
        remix_score = self.fetcher._score_result(remix, metadata)

        assert original_score is not None
        assert remix_score is not None
        self.assertGreater(remix_score, original_score)

    def test_instrumental_is_penalized(self) -> None:
        metadata = {
            "title": "Azzlackz sterben jung 2 (Babos Remix)",
            "artist": "Haftbefehl",
            "duration": 207,
        }
        vocal = {
            "trackName": "Azzlackz sterben jung 2 (Babos Remix)",
            "artistName": "Haftbefehl",
            "duration": 207,
            "syncedLyrics": "[00:00.00]lyrics",
        }
        instrumental = {
            "trackName": "Azzlackz sterben jung 2 (Babos Remix) (instrumental)",
            "artistName": "Haftbefehl",
            "duration": 207,
            "syncedLyrics": "[00:00.00]music",
        }

        vocal_score = self.fetcher._score_result(vocal, metadata)
        instrumental_score = self.fetcher._score_result(instrumental, metadata)

        assert vocal_score is not None
        assert instrumental_score is not None
        self.assertGreater(vocal_score, instrumental_score)

    def test_unrelated_title_is_rejected(self) -> None:
        metadata = {"title": "Seele", "artist": "Haftbefehl", "duration": 176}
        result = {
            "trackName": "Completely Different Song",
            "artistName": "Haftbefehl",
            "duration": 176,
            "syncedLyrics": "[00:00.00]lyrics",
        }

        self.assertIsNone(self.fetcher._score_result(result, metadata))

    def test_missing_candidate_artist_is_not_a_full_match(self) -> None:
        self.assertEqual(self.fetcher._artist_similarity("Haftbefehl", ""), 0.5)


class RateLimitTests(TestCase):
    def test_retry_after_is_honored_in_full_for_429(self) -> None:
        with TemporaryDirectory() as tmp:
            fetcher = LyricsFetcher(tmp, request_interval=0)

        delay = fetcher._retry_delay(1, 429, "90")
        self.assertGreaterEqual(delay, 90)
        self.assertLessEqual(delay, 90 * (1 + fetcher.RATE_LIMIT_JITTER))

    def test_429_without_retry_after_falls_back_to_backoff(self) -> None:
        with TemporaryDirectory() as tmp:
            fetcher = LyricsFetcher(tmp, request_interval=0)

        self.assertGreater(fetcher._retry_delay(1, 429, None), 0)
        self.assertGreater(fetcher._retry_delay(1, 429, "not-a-number"), 0)

    def test_request_interval_is_never_negative(self) -> None:
        with TemporaryDirectory() as tmp:
            fetcher = LyricsFetcher(tmp, request_interval=-5)

        self.assertEqual(fetcher.request_interval, 0)
