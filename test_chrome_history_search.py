#!/usr/bin/env python3
"""Unit tests for chrome_history_search.py using synthetic Chrome profiles."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

import chrome_history_search as chs


def to_chrome_us(dt: datetime) -> int:
    """Helper to convert a timezone-aware datetime to Chrome WebKit microseconds."""
    unix_us = int(dt.timestamp() * 1_000_000)
    return unix_us + chs.CHROME_EPOCH_OFFSET_US


def create_sample_history_db(
    profile_dir: Path,
    urls: list[tuple[str, str, int, int, int, int]],
    keywords: list[tuple[int, int, str]] | None = None,
    wal_mode: bool = False,
) -> None:
    """Create a synthetic Chrome History SQLite database inside `profile_dir`."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    db_path = profile_dir / "History"
    conn = sqlite3.connect(str(db_path))
    try:
        if wal_mode:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE urls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url LONGVARCHAR,
                title LONGVARCHAR,
                visit_count INTEGER DEFAULT 0 NOT NULL,
                typed_count INTEGER DEFAULT 0 NOT NULL,
                last_visit_time INTEGER NOT NULL,
                hidden INTEGER DEFAULT 0 NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE keyword_search_terms (
                keyword_id INTEGER NOT NULL,
                url_id INTEGER NOT NULL,
                term LONGVARCHAR NOT NULL,
                normalized_term LONGVARCHAR NOT NULL
            )
            """
        )
        for url, title, visits, typed, visit_us, hidden in urls:
            conn.execute(
                "INSERT INTO urls (url, title, visit_count, typed_count, last_visit_time, hidden) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (url, title, visits, typed, visit_us, hidden),
            )
        if keywords:
            for kw_id, url_id, term in keywords:
                conn.execute(
                    "INSERT INTO keyword_search_terms (keyword_id, url_id, term, normalized_term) "
                    "VALUES (?, ?, ?, ?)",
                    (kw_id, url_id, term, term.lower()),
                )
        conn.commit()
    finally:
        if not wal_mode:
            conn.close()
        else:
            # Keep WAL uncheckpointed on purpose if possible, then close cleanly
            conn.close()


class ChromeHistorySearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.chrome_dir = Path(self.tmpdir.name)

        t1 = to_chrome_us(datetime(2026, 10, 1, 12, 0, 0, tzinfo=timezone.utc))
        t2 = to_chrome_us(datetime(2026, 11, 15, 18, 30, 0, tzinfo=timezone.utc))
        t3 = to_chrome_us(datetime(2026, 11, 20, 9, 15, 0, tzinfo=timezone.utc))

        local_state = {
            "profile": {
                "info_cache": {
                    "Default": {"name": "Personal", "user_name": "personal@example.com"},
                    "Profile 2": {"name": "Work", "user_name": "work@company.com"},
                }
            }
        }
        (self.chrome_dir / "Local State").write_text(json.dumps(local_state), encoding="utf-8")

        # Default profile
        create_sample_history_db(
            self.chrome_dir / "Default",
            urls=[
                ("https://docs.python.org/3/", "Python 3 Documentation", 5, 2, t2, 0),
                ("https://example.com/hidden-redirect", "Redirect", 1, 0, t1, 1),
            ],
        )

        # Profile 2 (WAL mode)
        create_sample_history_db(
            self.chrome_dir / "Profile 2",
            urls=[
                ("https://github.com/python/cpython", "CPython Repository", 10, 1, t3, 0),
                ("https://www.google.com/search?q=tkinter+tree", "tkinter tree - Google Search", 3, 0, t1, 0),
            ],
            keywords=[(1, 2, "tkinter treeview tutorial")],
            wal_mode=True,
        )

        # Profile 10 (only Preferences, missing from Local State)
        p10 = self.chrome_dir / "Profile 10"
        create_sample_history_db(
            p10,
            urls=[("https://news.ycombinator.com/", "Hacker News", 7, 3, t2, 0)],
        )
        (p10 / "Preferences").write_text(
            json.dumps({"profile": {"name": "Side Project"}}), encoding="utf-8"
        )

        # Directory without History should be ignored
        (self.chrome_dir / "Crashpad").mkdir()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_chrome_time_conversion(self) -> None:
        target = datetime(2026, 11, 15, 18, 30, 0, tzinfo=timezone.utc)
        chrome_us = to_chrome_us(target)
        converted = chs.chrome_time_to_datetime(chrome_us)
        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(int(converted.timestamp()), int(target.timestamp()))
        self.assertIsNone(chs.chrome_time_to_datetime(0))
        self.assertIsNone(chs.chrome_time_to_datetime(-10))

    def test_discover_profiles_and_ordering(self) -> None:
        profiles = chs.discover_chrome_profiles(self.chrome_dir)
        self.assertEqual([p.dir_name for p in profiles], ["Default", "Profile 2", "Profile 10"])
        self.assertEqual(profiles[0].display_name, "Personal")
        self.assertEqual(profiles[0].email, "personal@example.com")
        self.assertEqual(profiles[1].display_name, "Work")
        self.assertEqual(profiles[2].display_name, "Side Project")

    def test_discovery_preserves_permission_error(self) -> None:
        with patch.object(Path, "iterdir", side_effect=PermissionError(1, "Operation not permitted")):
            with self.assertRaises(PermissionError):
                chs.discover_chrome_profiles(self.chrome_dir)

    def test_discovery_missing_or_non_directory(self) -> None:
        self.assertEqual(chs.discover_chrome_profiles(self.chrome_dir / "missing"), [])
        self.assertEqual(chs.discover_chrome_profiles(self.chrome_dir / "Local State"), [])

    def test_cli_permission_error_is_actionable_without_traceback(self) -> None:
        args = chs.parse_args(["--cli", "--chrome-dir", str(self.chrome_dir)])
        stderr = io.StringIO()
        with (
            patch.object(chs, "discover_chrome_profiles", side_effect=PermissionError(1, "Operation not permitted")),
            patch.object(chs.sys, "platform", "darwin"),
            patch("sys.stderr", stderr),
        ):
            self.assertEqual(chs.run_cli(args), 1)
        self.assertIn("Full Disk Access", stderr.getvalue())
        self.assertIn(str(self.chrome_dir), stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_gui_refresh_recovers_after_permission_error(self) -> None:
        # Exercise the real GUI method without requiring a display.
        app = chs.ChromeHistorySearchGUI.__new__(chs.ChromeHistorySearchGUI)
        app.root = MagicMock()
        app.chrome_dir = self.chrome_dir
        app.profiles = chs.discover_chrome_profiles(self.chrome_dir)
        app.profile_combo = {}
        app.profile_filter_var = MagicMock()
        app.status_var = MagicMock()
        with (
            patch.object(chs, "discover_chrome_profiles", side_effect=PermissionError(1, "Operation not permitted")),
            patch.object(chs.messagebox, "showerror") as showerror,
        ):
            self.assertFalse(app.refresh_profiles())
        self.assertEqual(app.profiles, [])
        self.assertEqual(app.profile_combo["values"], ["All Profiles (0)"])
        showerror.assert_called_once()
        self.assertTrue(app.refresh_profiles())
        self.assertEqual(len(app.profiles), 3)

    def test_gui_refresh_handles_other_filesystem_errors(self) -> None:
        app = MagicMock()
        app.chrome_dir = self.chrome_dir
        with (
            patch.object(chs, "discover_chrome_profiles", side_effect=OSError("I/O error")),
            patch.object(chs.messagebox, "showerror") as showerror,
        ):
            self.assertFalse(chs.ChromeHistorySearchGUI.refresh_profiles(app))
        self.assertIn("I/O error", showerror.call_args.args[1])
        self.assertNotIn("Full Disk Access", showerror.call_args.args[1])

    def test_search_across_all_profiles(self) -> None:
        profiles = chs.discover_chrome_profiles(self.chrome_dir)
        entries, errors = chs.search_all_profiles(profiles, chs.SearchOptions(query="python"))
        self.assertEqual(errors, [])
        self.assertEqual(len(entries), 2)
        # Most recent first: Profile 2 cpython (Nov 20) then Default docs.python.org (Nov 15)
        self.assertEqual(entries[0].profile.dir_name, "Profile 2")
        self.assertEqual(entries[1].profile.dir_name, "Default")

    def test_case_sensitive_and_regex_and_search_terms(self) -> None:
        profiles = chs.discover_chrome_profiles(self.chrome_dir)

        # Case-sensitive miss vs hit
        miss, _ = chs.search_all_profiles(
            profiles, chs.SearchOptions(query="CPython", case_sensitive=True)
        )
        self.assertEqual(len(miss), 1)
        miss2, _ = chs.search_all_profiles(
            profiles, chs.SearchOptions(query="CPYTHON", case_sensitive=True)
        )
        self.assertEqual(len(miss2), 0)

        # Search term match from keyword_search_terms
        term_hits, _ = chs.search_all_profiles(
            profiles, chs.SearchOptions(query="treeview tutorial")
        )
        self.assertEqual(len(term_hits), 1)
        self.assertIn("tkinter treeview tutorial", term_hits[0].matched_search_terms)

        # Regex search
        regex_hits, _ = chs.search_all_profiles(
            profiles, chs.SearchOptions(query=r"github\.com/.+/cpython", use_regex=True)
        )
        self.assertEqual(len(regex_hits), 1)

    def test_exclude_hidden_urls(self) -> None:
        profiles = chs.discover_chrome_profiles(self.chrome_dir)
        with_hidden, _ = chs.search_all_profiles(
            profiles, chs.SearchOptions(query="redirect", include_hidden=True)
        )
        without_hidden, _ = chs.search_all_profiles(
            profiles, chs.SearchOptions(query="redirect", include_hidden=False)
        )
        self.assertEqual(len(with_hidden), 1)
        self.assertEqual(len(without_hidden), 0)

    def test_gui_smoke(self) -> None:
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        root.withdraw()
        try:
            app = chs.ChromeHistorySearchGUI(root, chrome_dir=self.chrome_dir, initial_query="")
            self.assertEqual(len(app.profiles), 3)
            app.query_var.set("python")
            app.start_search()
            # Pump event loop briefly until worker finishes
            for _ in range(40):
                root.update()
                if not app.is_searching:
                    break
                root.after(25)
            self.assertFalse(app.is_searching)
            self.assertEqual(len(app.displayed_results), 2)
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
