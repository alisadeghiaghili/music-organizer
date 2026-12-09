#!/usr/bin/env python3
"""Regression tests for the 2.6.4 reliability fixes.

Each test pins one bug that shipped in ≤2.6.3:
  * write_tags corrupted non-ID3 containers (.opus/.ape/.wav/.wma) by
    prepending an ID3v2 header over the container magic
  * M4A track/disc numbers were read/written via the non-standard \\xa9trk
    string atom instead of the native trkn/disk atoms every encoder writes
  * the webview GUI's fpcalc install could never report success (done_cb
    signature mismatch swallowed as a "download failure")
  * mb_get held its global lock across network I/O and ignored 429/503
  * safe() produced Windows-reserved device names (CON, NUL, …)
  * several config keys were declared but never read (dead surface)
"""

from __future__ import annotations

import json
import time
import threading
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import music_core
from config import Config, DEFAULTS
from music_core import (
    _mb_genres,
    fetch_lyrics,
    safe,
    search_mb,
    write_tags,
)


# ── write_tags dispatch: refuse instead of corrupt ───────────────────────────

class TestWriteTagsDispatch:
    def test_unknown_container_is_refused_and_untouched(self, tmp_path):
        p = tmp_path / "song.ape"
        payload = b"MAC \x00fake-ape-data"
        p.write_bytes(payload)
        assert write_tags(str(p), {"title": "T", "artist": "A"}) is False
        assert p.read_bytes() == payload, "refused format must not be modified"

    def test_wav_is_refused_not_corrupted(self, tmp_path):
        # ID3.save writes at offset 0 of whatever it is given — for RIFF that
        # destroys the container. The fix refuses instead.
        p = tmp_path / "song.wav"
        payload = b"RIFF\x00\x00\x00\x00WAVEfmt "
        p.write_bytes(payload)
        assert write_tags(str(p), {"title": "T"}) is False
        assert p.read_bytes() == payload

    def test_aiff_is_refused(self, tmp_path):
        p = tmp_path / "song.aiff"
        p.write_bytes(b"FORM\x00\x00\x00\x00AIFF")
        assert write_tags(str(p), {"title": "T"}) is False
        assert p.read_bytes().startswith(b"FORM")

    def test_opus_routes_to_oggopus_writer(self, tmp_path, monkeypatch):
        calls = {}

        class FakeOpus:
            def __init__(self, path):
                calls["path"] = path
                self.tags = {}

            def add_tags(self):
                pass

            def save(self, path):
                calls["saved"] = True

        monkeypatch.setattr(music_core, "OggOpus", FakeOpus)
        p = tmp_path / "t.opus"
        p.write_bytes(b"OggS-fake")
        assert write_tags(str(p), {"title": "T"}) is True
        assert calls.get("saved") is True

    def test_ogg_round_trip_keeps_file_parseable(self, sample_ogg):
        """End-to-end: writing Vorbis comments must leave a valid Ogg file."""
        assert write_tags(sample_ogg, {"title": "New Title", "artist": "New Artist"}) is True
        from mutagen import File
        assert File(sample_ogg) is not None, "OGG file became unparseable after tag write"
        tags = music_core.read_tags(sample_ogg)
        assert tags["title"] == "New Title"

    def test_mp3_round_trip(self, sample_mp3):
        assert write_tags(sample_mp3, {"title": "T2", "artist": "A2", "track": "4",
                                       "total_tracks": "9"}) is True
        tags = music_core.read_tags(sample_mp3)
        assert tags["title"] == "T2"
        assert tags["track"] == "4"
        assert tags["total_tracks"] == "9"


# ── MP4 native track/disc atoms ──────────────────────────────────────────────

class _FakeMP4:
    def __init__(self, tags):
        self.tags = tags
        self.saved = False

    def add_tags(self):
        self.tags = {}

    def save(self, path):
        self.saved = True


class TestMp4Atoms:
    def test_read_prefers_native_trkn(self, monkeypatch):
        fake = _FakeMP4({"trkn": [(3, 12)], "\xa9nam": ["Song"]})
        monkeypatch.setattr(music_core, "MP4", lambda path: fake)
        tags = music_core._read_mp4_tags("x.m4a", {})
        assert tags["track"] == "3"
        assert tags["total_tracks"] == "12"
        assert tags["title"] == "Song"

    def test_read_falls_back_to_string_atom(self, monkeypatch):
        fake = _FakeMP4({})
        fake.tags = {"\xa9trk": ["3/12"], "\xa9disk": ["1/2"]}
        monkeypatch.setattr(music_core, "MP4", lambda path: fake)
        tags = music_core._read_mp4_tags("x.m4a", {})
        assert tags["track"] == "3"
        assert tags["total_tracks"] == "12"
        assert tags["disc"] == "1"
        assert tags["disc_total"] == "2"

    def test_write_uses_native_trkn_and_disk(self, monkeypatch):
        fake = _FakeMP4({})
        monkeypatch.setattr(music_core, "MP4", lambda path: fake)
        ok = music_core._write_mp4_tags(
            "x.m4a",
            {"title": "T", "track": "3", "total_tracks": "12",
             "disc": "1", "disc_total": "2"},
        )
        assert ok is True
        assert fake.tags["trkn"] == [(3, 12)]
        assert fake.tags["disk"] == [(1, 2)]

    def test_write_wipes_stale_managed_atoms(self, monkeypatch):
        fake = _FakeMP4({"trkn": [(9, 9)], "\xa9nam": ["Old Title"]})
        monkeypatch.setattr(music_core, "MP4", lambda path: fake)
        music_core._write_mp4_tags("x.m4a", {"title": "New"})
        assert "\xa9nam" not in fake.tags or fake.tags["\xa9nam"] == ["New"]
        assert "trkn" not in fake.tags, "stale trkn must not survive a wipe"

    def test_write_never_drops_existing_cover(self, monkeypatch):
        fake = _FakeMP4({"covr": ["existing-art"]})
        monkeypatch.setattr(music_core, "MP4", lambda path: fake)
        music_core._write_mp4_tags("x.m4a", {"title": "T"})
        assert fake.tags["covr"] == ["existing-art"]


# ── safe(): Windows reserved device names ────────────────────────────────────

class TestSafeReservedNames:
    def test_reserved_names_are_prefixed(self):
        assert safe("CON") == "_CON"
        assert safe("NUL") == "_NUL"
        assert safe("com1") == "_com1"
        assert safe("LPT9") == "_LPT9"

    def test_reserved_name_with_extension(self):
        assert safe("CON.mp3").startswith("_")

    def test_normal_names_untouched(self):
        assert safe("Console") == "Console"
        assert safe("CONSOLE") == "CONSOLE"
        assert safe("Normal") == "Normal"


# ── MusicBrainz client resilience ────────────────────────────────────────────

class TestMbGenresNullSafety:
    def test_null_genres_and_tags_do_not_crash(self):
        assert _mb_genres({"genres": None, "tags": None}, None) == []

    def test_null_on_one_side_only(self):
        rec = {"genres": [{"name": "rock"}], "tags": None}
        rel = {"genres": None, "tags": [{"name": "pop"}]}
        assert _mb_genres(rec, rel) == ["Rock", "Pop"]


class TestMbGetResilience:
    def test_lock_is_not_held_during_network_io(self, tmp_path, monkeypatch):
        """The old code held _mb_lock across urlopen — one hung request froze
        every other caller. The lock must be free while I/O is in flight."""
        monkeypatch.setattr(music_core, "_CACHE_DIR", tmp_path)
        monkeypatch.setattr(music_core, "_last_mb", 0.0)
        state = {}

        def fake_urlopen(req, timeout=None):
            state["lock_free_during_io"] = music_core._mb_lock.acquire(blocking=False)
            if state["lock_free_during_io"]:
                music_core._mb_lock.release()
            resp = MagicMock()
            resp.read.return_value = b'{"recordings": []}'
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        monkeypatch.setattr(music_core.urllib.request, "urlopen", fake_urlopen)
        out = music_core.mb_get("recording", {"query": "q"})
        assert out == {"recordings": []}
        assert state["lock_free_during_io"] is True

    def test_429_retries_and_honours_retry_after(self, tmp_path, monkeypatch):
        monkeypatch.setattr(music_core, "_CACHE_DIR", tmp_path)
        monkeypatch.setattr(music_core, "_last_mb", 0.0)
        sleeps = []
        monkeypatch.setattr(music_core.time, "sleep", lambda s: sleeps.append(s))
        calls = {"n": 0}

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "rate limited",
                    {"Retry-After": "0"}, None,
                )
            resp = MagicMock()
            resp.read.return_value = b'{"recordings": []}'
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        monkeypatch.setattr(music_core.urllib.request, "urlopen", fake_urlopen)
        out = music_core.mb_get("recording", {"query": "q"})
        assert out == {"recordings": []}
        assert calls["n"] == 2

    def test_server_error_gives_up_after_retries(self, tmp_path, monkeypatch):
        monkeypatch.setattr(music_core, "_CACHE_DIR", tmp_path)
        monkeypatch.setattr(music_core, "_last_mb", 0.0)
        monkeypatch.setattr(music_core.time, "sleep", lambda s: None)
        calls = {"n": 0}

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            raise urllib.error.HTTPError(
                req.full_url, 500, "oops", {}, None,
            )

        monkeypatch.setattr(music_core.urllib.request, "urlopen", fake_urlopen)
        assert music_core.mb_get("recording", {"query": "q"}, retries=1) is None
        assert calls["n"] == 2


class TestSearchMbNoDuplicateQuery:
    def test_empty_album_does_not_repeat_the_same_query(self):
        calls = []

        def fake_mb_get(endpoint, params, retries=1):
            calls.append(params.get("query", ""))
            return {"recordings": []}

        with patch("music_core.mb_get", side_effect=fake_mb_get):
            assert search_mb("Artist", "Song", "") is None
        # The old dead branch re-ran the identical album-less query.
        assert len(calls) == 1


# ── Config wiring: declared keys must be read ────────────────────────────────

class TestConfigWiringFixes:
    def test_lastfm_url_comes_from_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(music_core, "_CACHE_DIR", tmp_path)
        monkeypatch.setitem(music_core._cfg._data, "lastfm_api_url",
                            "https://example.invalid/2.0/")
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            resp = MagicMock()
            resp.read.return_value = json.dumps(
                {"track": {"toptags": {"tag": [{"name": "rock"}]}}}
            ).encode()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        monkeypatch.setattr(music_core.urllib.request, "urlopen", fake_urlopen)
        out = music_core.lastfm_genres("A", "T", api_key="K")
        assert out == ["Rock"]
        assert seen["url"].startswith("https://example.invalid/2.0/")

    def test_acoustid_url_comes_from_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(music_core, "_CACHE_DIR", tmp_path)
        monkeypatch.setitem(music_core._cfg._data, "acoustid_api_url",
                            "https://example.invalid/lookup")
        seen = {}
        payload = {"status": "OK", "results": [{"recordings": [{
            "id": "r1", "title": "T", "artists": [{"name": "A"}],
            "releases": [],
        }]}]}

        run = MagicMock(stdout=json.dumps({"fingerprint": "FP", "duration": 5}),
                        returncode=0)
        monkeypatch.setattr(music_core, "find_fpcalc", lambda: "/fake/fpcalc")
        monkeypatch.setattr(music_core.subprocess, "run", lambda *a, **k: run)

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            resp = MagicMock()
            resp.read.return_value = json.dumps(payload).encode()
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        monkeypatch.setattr(music_core.urllib.request, "urlopen", fake_urlopen)
        result = music_core.acoustid_lookup("f.mp3", api_key="K")
        assert result is not None
        assert seen["url"].startswith("https://example.invalid/lookup?client=K")

    def test_cache_dir_follows_config_dir(self):
        assert music_core._CACHE_DIR == Path(
            music_core._cfg.get("config_dir")) / "cache"

    def test_fetch_lyrics_cache_hit_returns_tuple(self, monkeypatch):
        # JSON stores tuples as lists — the documented (plain, synced) shape
        # must survive the cache round-trip.
        monkeypatch.setattr(music_core, "_cache_get", lambda k: ["Plain", None])
        out = fetch_lyrics("A", "T")
        assert out == ("Plain", None)
        assert isinstance(out, tuple)


# ── fpcalc installer: callbacks ──────────────────────────────────────────────

class TestFpcalcInstallerCallbacks:
    def test_done_cb_receives_the_binary_path(self, monkeypatch):
        import fpcalc_installer as fi
        # The real _fetch_and_extract returns a Path; download_fpcalc must
        # hand done_cb its string form, outside the error-handling try.
        monkeypatch.setattr(fi, "_fetch_and_extract",
                            lambda progress_cb=None: "/x/fpcalc.bin")
        got = []
        t = fi.download_fpcalc(done_cb=got.append)
        t.join(timeout=5)
        assert got == ["/x/fpcalc.bin"]

    def test_fetch_error_goes_to_error_cb(self, monkeypatch):
        import fpcalc_installer as fi
        monkeypatch.setattr(fi, "get_download_url", lambda: None)
        errs = []
        t = fi.download_fpcalc(error_cb=errs.append)
        t.join(timeout=5)
        assert len(errs) == 1
        assert isinstance(errs[0], RuntimeError)

    @pytest.mark.filterwarnings(
        "ignore::pytest.PytestUnhandledThreadExceptionWarning"
    )
    def test_done_cb_bug_is_not_reported_as_download_failure(self, monkeypatch):
        """Regression: the webview GUI passed a zero-arg done_cb; the TypeError
        was swallowed by the installer's blanket except and reported as a
        download failure, so a successful install could never show success."""
        import fpcalc_installer as fi
        monkeypatch.setattr(fi, "_fetch_and_extract",
                            lambda progress_cb=None: "/x/fpcalc.bin")
        errs = []

        def bad_cb(path):  # wrong signature — a caller bug, not a download error
            raise TypeError("boom")

        t = fi.download_fpcalc(done_cb=bad_cb, error_cb=errs.append)
        t.join(timeout=5)
        assert errs == [], "caller-callback errors must not become download errors"

    def test_archive_suffix(self):
        import fpcalc_installer as fi
        assert fi._archive_suffix("https://x/chromaprint-fpcalc-1.6.1-windows-x86_64.zip") == ".zip"
        assert fi._archive_suffix("https://x/chromaprint-fpcalc-1.6.1-linux-x86_64.tar.gz") == ".tar.gz"

    def test_dead_hash_table_is_gone(self):
        import fpcalc_installer as fi
        assert not hasattr(fi, "FPCALC_HASHES"), (
            "the never-populated hash table must not come back as a fake guarantee"
        )


# ── webview GUI: install callback contract ───────────────────────────────────

class TestWebInstallFpcalc:
    def _run_install(self, monkeypatch, mode):
        import music_organizer_web as w
        api = w.Api()
        api._fp = "missing"

        def fake_download(progress_cb=None, done_cb=None, error_cb=None):
            # The real download_fpcalc invokes the callbacks from its own
            # worker thread; fire them synchronously here so the test can
            # poll a deterministic state.
            if mode == "ok":
                done_cb("/fake/dir/fpcalc")
            else:
                error_cb(RuntimeError("boom"))

            class _T:
                def start(inner):
                    pass
            return _T()

        monkeypatch.setattr(w, "download_fpcalc", fake_download)
        monkeypatch.setattr(w, "fpcalc_status", lambda: ("ok", "/fake/fpcalc"))
        api.install_fpcalc()
        deadline = time.time() + 5
        while api._fp in ("missing", "downloading") and time.time() < deadline:
            time.sleep(0.02)
        return api

    def test_successful_install_reports_ok(self, monkeypatch):
        api = self._run_install(monkeypatch, "ok")
        assert api._fp == "ok", (
            "done_cb(path) must be accepted — the zero-arg signature used to "
            "raise TypeError and surface as a failed install"
        )

    def test_failed_install_reports_failed(self, monkeypatch):
        api = self._run_install(monkeypatch, "err")
        assert api._fp == "failed"


# ── config: relocation and dead surface ──────────────────────────────────────

class TestConfigRelocation:
    def test_config_dir_env_relocates_config_file(self, tmp_path, monkeypatch):
        c = Config()
        c._data = dict(DEFAULTS)
        # An earlier test in the suite may have left an instance-level
        # _config_path lambda on the singleton — remove it so the real
        # (env-aware) lookup runs.
        c.__dict__.pop("_config_path", None)
        monkeypatch.setenv("MUSIC_ORG_CONFIG_DIR", str(tmp_path))
        c._load_file()
        assert c._config_path() == tmp_path / "config.json"

    def test_dead_is_mp3_property_is_gone(self):
        assert not hasattr(Config(), "is_mp3")

    def test_fpcalc_mirror_keys_are_gone(self):
        # fpcalc_installer is the single source of truth for version/URLs.
        assert "fpcalc_urls" not in DEFAULTS
        assert "fpcalc_version" not in DEFAULTS