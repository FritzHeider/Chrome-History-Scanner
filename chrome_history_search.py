#!/usr/bin/env python3
"""Search across every Google Chrome profile's browsing history on macOS with a Tkinter GUI."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser
from typing import Callable

# Chrome stores timestamps as microseconds since 1601-01-01 00:00:00 UTC.
CHROME_EPOCH_OFFSET_US = 11_644_473_600 * 1_000_000
DEFAULT_CHROME_DIR = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
CHROME_APP_EXECUTABLE = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
SQLITE_SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")


@dataclass(frozen=True)
class ChromeProfile:
    """Represents a single Google Chrome profile directory on disk."""

    dir_name: str
    path: Path
    display_name: str
    email: str = ""

    @property
    def label(self) -> str:
        """Human-readable label combining profile display name, email, and directory."""
        parts = [self.display_name]
        if self.email and self.email.lower() != self.display_name.lower():
            parts.append(f"({self.email})")
        if self.display_name != self.dir_name:
            parts.append(f"[{self.dir_name}]")
        return " ".join(parts)


@dataclass(frozen=True)
class HistoryEntry:
    """Represents one matching URL record from a Chrome profile's History database."""

    profile: ChromeProfile
    url: str
    title: str
    visit_count: int
    typed_count: int
    last_visit_chrome_us: int
    last_visit_dt: datetime | None
    hidden: bool
    matched_search_terms: tuple[str, ...] = ()

    @property
    def last_visit_str(self) -> str:
        if self.last_visit_dt is None:
            return "Unknown"
        return self.last_visit_dt.strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class SearchOptions:
    """Search query and matching behavior options."""

    query: str
    case_sensitive: bool = False
    use_regex: bool = False
    search_url: bool = True
    search_title: bool = True
    search_terms: bool = True
    include_hidden: bool = True
    max_results_per_profile: int = 0  # 0 means unlimited


def chrome_time_to_datetime(chrome_us: int | None) -> datetime | None:
    """Convert a Chrome WebKit timestamp (microseconds since 1601 UTC) to local datetime."""
    if not chrome_us or chrome_us <= 0:
        return None
    unix_us = chrome_us - CHROME_EPOCH_OFFSET_US
    if unix_us <= 0:
        return None
    try:
        utc_dt = datetime.fromtimestamp(unix_us / 1_000_000, tz=timezone.utc)
        return utc_dt.astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _profile_sort_key(dir_name: str) -> tuple[int, int, str]:
    if dir_name == "Default":
        return (0, 0, dir_name)
    match = re.fullmatch(r"Profile (\d+)", dir_name)
    if match:
        return (1, int(match.group(1)), dir_name)
    return (2, 0, dir_name.lower())


def _load_local_state_info(chrome_dir: Path) -> dict[str, dict]:
    local_state_path = chrome_dir / "Local State"
    if not local_state_path.is_file():
        return {}
    try:
        data = json.loads(local_state_path.read_text(encoding="utf-8"))
        info_cache = data.get("profile", {}).get("info_cache", {})
        return info_cache if isinstance(info_cache, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _load_preferences_name(profile_dir: Path) -> str:
    prefs_path = profile_dir / "Preferences"
    if not prefs_path.is_file():
        return ""
    try:
        data = json.loads(prefs_path.read_text(encoding="utf-8"))
        name = data.get("profile", {}).get("name", "")
        return name if isinstance(name, str) else ""
    except (OSError, json.JSONDecodeError, TypeError):
        return ""


def discover_chrome_profiles(chrome_dir: Path = DEFAULT_CHROME_DIR) -> list[ChromeProfile]:
    """Find every subdirectory in `chrome_dir` that contains a Chrome `History` database."""
    # Enumerate directly: is_dir() can hide access errors on some Python versions.
    try:
        entries = list(chrome_dir.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []

    info_cache = _load_local_state_info(chrome_dir)
    profiles: list[ChromeProfile] = []

    for entry in entries:
        if not entry.is_dir():
            continue
        if not (entry / "History").is_file():
            continue

        dir_name = entry.name
        cached = info_cache.get(dir_name, {})
        if not isinstance(cached, dict):
            cached = {}

        display_name = (
            cached.get("name")
            or cached.get("gaia_name")
            or _load_preferences_name(entry)
            or dir_name
        )
        email = cached.get("user_name") or ""
        profiles.append(
            ChromeProfile(
                dir_name=dir_name,
                path=entry,
                display_name=str(display_name),
                email=str(email),
            )
        )

    profiles.sort(key=lambda p: _profile_sort_key(p.dir_name))
    return profiles


def chrome_access_error(path: Path, error: OSError) -> str:
    """Explain filesystem failures without treating denied access as an empty folder."""
    message = f"Could not read Chrome data at:\n{path}\n\n{error}"
    if isinstance(error, PermissionError):
        if sys.platform == "darwin":
            message += (
                "\n\nmacOS is blocking access to Chrome's data. Open System Settings > "
                "Privacy & Security > Full Disk Access and enable the app that launches "
                "this script (your terminal or IDE). If macOS shows an app-data access "
                "prompt, allow it.\n\nFully quit and reopen the launching app, then run "
                "this script again. Changing file permissions or using sudo is not "
                "a substitute for granting macOS privacy access."
            )
        else:
            message += "\n\nGrant your user read and directory traversal access to this folder."
        message += (
            "\n\nAlternatively, use Choose Folder or --chrome-dir to select an accessible "
            "Chrome data copy containing profile folders with History databases."
        )
    return message


def tokenize_query(query: str) -> list[str]:
    """Split a non-regex query into terms, preserving quoted phrases when possible."""
    stripped = query.strip()
    if not stripped:
        return []
    try:
        tokens = shlex.split(stripped)
        return [t for t in tokens if t]
    except ValueError:
        return [t for t in stripped.split() if t]


def compile_matcher(options: SearchOptions) -> Callable[[str, str, tuple[str, ...]], bool]:
    """Build a predicate matching (url, title, search_terms) against SearchOptions."""
    query = options.query.strip()
    if not query:
        return lambda _u, _t, _s: True

    if options.use_regex:
        flags = 0 if options.case_sensitive else re.IGNORECASE
        pattern = re.compile(query, flags)

        def regex_matches(url: str, title: str, terms: tuple[str, ...]) -> bool:
            if options.search_url and pattern.search(url):
                return True
            if options.search_title and pattern.search(title):
                return True
            if options.search_terms and any(pattern.search(term) for term in terms):
                return True
            return False

        return regex_matches

    tokens = tokenize_query(query)
    if not options.case_sensitive:
        tokens = [t.lower() for t in tokens]

    def token_matches(url: str, title: str, terms: tuple[str, ...]) -> bool:
        haystack_parts: list[str] = []
        if options.search_url:
            haystack_parts.append(url)
        if options.search_title:
            haystack_parts.append(title)
        if options.search_terms and terms:
            haystack_parts.extend(terms)
        haystack = "\n".join(haystack_parts)
        if not options.case_sensitive:
            haystack = haystack.lower()
        return all(tok in haystack for tok in tokens)

    return token_matches


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _copy_history_db(profile_path: Path, temp_dir: Path) -> Path:
    """Copy `History` and any SQLite WAL/SHM/journal sidecars to a temporary directory."""
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        src = profile_path / f"History{suffix}"
        if src.is_file():
            shutil.copy2(src, temp_dir / f"History{suffix}")
    return temp_dir / "History"


def search_profile_history(
    profile: ChromeProfile,
    options: SearchOptions,
    matcher: Callable[[str, str, tuple[str, ...]], bool] | None = None,
) -> list[HistoryEntry]:
    """Search a single Chrome profile's History database safely via a temporary copy."""
    if not (profile.path / "History").is_file():
        return []

    if matcher is None:
        matcher = compile_matcher(options)

    with tempfile.TemporaryDirectory(prefix="chrome_hist_") as tmpdir:
        db_copy = _copy_history_db(profile.path, Path(tmpdir))
        conn = sqlite3.connect(str(db_copy))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "urls" not in tables:
                return []

            has_keywords = "keyword_search_terms" in tables

            # Optional SQL prefilter when query is non-empty, non-regex, and ASCII-only.
            # This keeps Python filtering super fast even on huge History files while
            # letting Python enforce exact case-sensitivity and multi-field matching.
            where_clauses: list[str] = []
            params: list[str] = []

            if not options.include_hidden:
                where_clauses.append("u.hidden = 0")

            tokens = [] if options.use_regex else tokenize_query(options.query)
            can_sql_prefilter = (
                bool(tokens)
                and all(tok.isascii() for tok in tokens)
                and (options.search_url or options.search_title or (options.search_terms and has_keywords))
            )

            if can_sql_prefilter:
                for tok in tokens:
                    like_pat = f"%{_escape_like(tok)}%"
                    or_parts: list[str] = []
                    if options.search_url:
                        or_parts.append("u.url LIKE ? ESCAPE '\\'")
                        params.append(like_pat)
                    if options.search_title:
                        or_parts.append("COALESCE(u.title, '') LIKE ? ESCAPE '\\'")
                        params.append(like_pat)
                    if options.search_terms and has_keywords:
                        or_parts.append(
                            "EXISTS (SELECT 1 FROM keyword_search_terms k "
                            "WHERE k.url_id = u.id AND k.term LIKE ? ESCAPE '\\')"
                        )
                        params.append(like_pat)
                    where_clauses.append("(" + " OR ".join(or_parts) + ")")

            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

            if has_keywords and options.search_terms:
                sql = f"""
                    SELECT
                        u.id,
                        COALESCE(u.url, ''),
                        COALESCE(u.title, ''),
                        COALESCE(u.visit_count, 0),
                        COALESCE(u.typed_count, 0),
                        COALESCE(u.last_visit_time, 0),
                        COALESCE(u.hidden, 0),
                        COALESCE((
                            SELECT GROUP_CONCAT(k.term, char(31))
                            FROM keyword_search_terms k
                            WHERE k.url_id = u.id
                        ), '')
                    FROM urls u
                    {where_sql}
                    ORDER BY u.last_visit_time DESC
                """
            else:
                sql = f"""
                    SELECT
                        u.id,
                        COALESCE(u.url, ''),
                        COALESCE(u.title, ''),
                        COALESCE(u.visit_count, 0),
                        COALESCE(u.typed_count, 0),
                        COALESCE(u.last_visit_time, 0),
                        COALESCE(u.hidden, 0),
                        ''
                    FROM urls u
                    {where_sql}
                    ORDER BY u.last_visit_time DESC
                """

            results: list[HistoryEntry] = []
            for _row_id, url, title, visit_count, typed_count, last_visit, hidden, raw_terms in conn.execute(
                sql, params
            ):
                terms = tuple(t for t in raw_terms.split("\x1f") if t) if raw_terms else ()
                if matcher(url, title, terms):
                    results.append(
                        HistoryEntry(
                            profile=profile,
                            url=url,
                            title=title,
                            visit_count=int(visit_count),
                            typed_count=int(typed_count),
                            last_visit_chrome_us=int(last_visit),
                            last_visit_dt=chrome_time_to_datetime(int(last_visit)),
                            hidden=bool(hidden),
                            matched_search_terms=terms,
                        )
                    )
                    if (
                        options.max_results_per_profile > 0
                        and len(results) >= options.max_results_per_profile
                    ):
                        break
            return results
        finally:
            conn.close()


def search_all_profiles(
    profiles: list[ChromeProfile],
    options: SearchOptions,
    max_workers: int = 6,
    cancel_event: threading.Event | None = None,
    progress_callback: Callable[[int, int, ChromeProfile, list[HistoryEntry], str | None], None]
    | None = None,
) -> tuple[list[HistoryEntry], list[tuple[ChromeProfile, str]]]:
    """Search across all provided Chrome profiles concurrently."""
    matcher = compile_matcher(options)
    all_entries: list[HistoryEntry] = []
    errors: list[tuple[ChromeProfile, str]] = []
    total = len(profiles)

    if total == 0:
        return all_entries, errors

    worker_count = max(1, min(max_workers, total))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_map = {
            executor.submit(search_profile_history, profile, options, matcher): profile
            for profile in profiles
        }
        completed = 0
        for future in as_completed(future_map):
            if cancel_event is not None and cancel_event.is_set():
                for pending in future_map:
                    pending.cancel()
                break

            profile = future_map[future]
            completed += 1
            err_msg: str | None = None
            entries: list[HistoryEntry] = []
            try:
                entries = future.result()
                all_entries.extend(entries)
            except Exception as exc:
                err_msg = str(exc)
                errors.append((profile, err_msg))

            if progress_callback is not None:
                progress_callback(completed, total, profile, entries, err_msg)

    all_entries.sort(key=lambda e: e.last_visit_chrome_us, reverse=True)
    return all_entries, errors


def open_url_in_chrome_profile(url: str, profile_dir_name: str) -> None:
    """Open a URL in Google Chrome using the specified profile directory on macOS."""
    if not url:
        return
    if sys.platform == "darwin":
        if CHROME_APP_EXECUTABLE.is_file():
            subprocess.Popen(
                [
                    str(CHROME_APP_EXECUTABLE),
                    f"--profile-directory={profile_dir_name}",
                    url,
                ],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        subprocess.Popen(
            ["open", "-a", "Google Chrome", url],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    webbrowser.open(url)


class ChromeHistorySearchGUI:
    """Tkinter GUI for searching across all Chrome profiles on macOS."""

    COLUMNS = ("last_visited", "profile", "email", "title", "url", "visits")

    def __init__(self, root: tk.Tk, chrome_dir: Path = DEFAULT_CHROME_DIR, initial_query: str = ""):
        self.root = root
        self.chrome_dir = chrome_dir
        self.profiles: list[ChromeProfile] = []
        self.all_results: list[HistoryEntry] = []
        self.displayed_results: list[HistoryEntry] = []
        self.row_entry_map: dict[str, HistoryEntry] = {}

        self.sort_column = "last_visited"
        self.sort_reverse = True

        self.cancel_event: threading.Event | None = None
        self.search_thread: threading.Thread | None = None
        self.event_queue: queue.Queue[tuple] = queue.Queue()
        self.is_searching = False

        self.root.title("Chrome Multi-Profile History Search")
        self.root.geometry("1180x740")
        self.root.minsize(860, 520)

        self._setup_variables(initial_query)
        self._build_ui()
        self._bind_shortcuts()
        self.refresh_profiles()
        self.root.after(50, self._poll_queue)

        if initial_query.strip() and self.profiles:
            self.root.after(100, self.start_search)

    def _setup_variables(self, initial_query: str) -> None:
        self.query_var = tk.StringVar(value=initial_query)
        self.case_var = tk.BooleanVar(value=False)
        self.regex_var = tk.BooleanVar(value=False)
        self.search_url_var = tk.BooleanVar(value=True)
        self.search_title_var = tk.BooleanVar(value=True)
        self.search_terms_var = tk.BooleanVar(value=True)
        self.include_hidden_var = tk.BooleanVar(value=True)
        self.profile_filter_var = tk.StringVar(value="All Profiles")
        self.status_var = tk.StringVar(value="Ready.")
        self.chrome_dir_var = tk.StringVar(value=str(self.chrome_dir))

    def _build_ui(self) -> None:
        style = ttk.Style()
        if "aqua" in style.theme_names():
            style.theme_use("aqua")

        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)

        # Row 1: Search bar
        search_bar = ttk.Frame(outer)
        search_bar.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(search_bar, text="Keyword:").pack(side=tk.LEFT, padx=(0, 6))
        self.query_entry = ttk.Entry(search_bar, textvariable=self.query_var, font=("SF Pro Text", 13))
        self.query_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.query_entry.focus_set()

        self.search_btn = ttk.Button(search_bar, text="Search", command=self.start_search)
        self.search_btn.pack(side=tk.LEFT, padx=(0, 4))

        self.stop_btn = ttk.Button(search_bar, text="Stop", command=self.stop_search, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 4))

        self.export_btn = ttk.Button(search_bar, text="Export CSV...", command=self.export_csv, state=tk.DISABLED)
        self.export_btn.pack(side=tk.LEFT)

        # Row 2: Search options & profile filter
        options_bar = ttk.Frame(outer)
        options_bar.pack(fill=tk.X, pady=(0, 6))

        ttk.Checkbutton(options_bar, text="Case sensitive", variable=self.case_var).pack(
            side=tk.LEFT, padx=(0, 10)
        )
        ttk.Checkbutton(options_bar, text="Regex", variable=self.regex_var).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        ttk.Checkbutton(options_bar, text="URL", variable=self.search_url_var).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Checkbutton(options_bar, text="Title", variable=self.search_title_var).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Checkbutton(options_bar, text="Search terms", variable=self.search_terms_var).pack(
            side=tk.LEFT, padx=(0, 12)
        )
        ttk.Checkbutton(options_bar, text="Include hidden", variable=self.include_hidden_var).pack(
            side=tk.LEFT, padx=(0, 14)
        )

        ttk.Label(options_bar, text="Profile:").pack(side=tk.LEFT, padx=(0, 6))
        self.profile_combo = ttk.Combobox(
            options_bar,
            textvariable=self.profile_filter_var,
            state="readonly",
            width=30,
        )
        self.profile_combo.pack(side=tk.LEFT, padx=(0, 8))
        self.profile_combo.bind("<<ComboboxSelected>>", lambda _e: self._apply_filter_and_render())

        # Row 3: Chrome directory indicator
        dir_bar = ttk.Frame(outer)
        dir_bar.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(dir_bar, text="Chrome data folder:").pack(side=tk.LEFT, padx=(0, 6))
        dir_label = ttk.Label(dir_bar, textvariable=self.chrome_dir_var, foreground="#666666")
        dir_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        ttk.Button(dir_bar, text="Rescan Profiles", command=self.refresh_profiles).pack(
            side=tk.RIGHT, padx=(4, 0)
        )
        ttk.Button(dir_bar, text="Choose Folder...", command=self.choose_chrome_dir).pack(
            side=tk.RIGHT
        )

        # Row 4: Main split (Treeview + Details panel)
        paned = ttk.PanedWindow(outer, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True)

        tree_frame = ttk.Frame(paned)
        paned.add(tree_frame, weight=4)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=self.COLUMNS,
            show="headings",
            selectmode="browse",
        )

        headings = {
            "last_visited": ("Last Visited", 155, tk.W),
            "profile": ("Profile", 170, tk.W),
            "email": ("Account", 180, tk.W),
            "title": ("Title", 290, tk.W),
            "url": ("URL", 310, tk.W),
            "visits": ("Visits", 65, tk.E),
        }
        for col, (text, width, anchor) in headings.items():
            self.tree.heading(col, text=text, command=lambda c=col: self._sort_by(c))
            self.tree.column(col, width=width, minwidth=50, anchor=anchor)

        y_scroll = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        x_scroll = ttk.Scrollbar(tree_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_details())
        self.tree.bind("<Double-1>", lambda _e: self.open_selected_in_chrome())
        self.tree.bind("<Button-2>", self._show_context_menu)
        self.tree.bind("<Button-3>", self._show_context_menu)
        self.tree.bind("<Control-Button-1>", self._show_context_menu)

        # Context menu
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(
            label="Open in Chrome (Matched Profile)", command=self.open_selected_in_chrome
        )
        self.context_menu.add_command(
            label="Open in Default Browser", command=self.open_selected_in_default_browser
        )
        self.context_menu.add_separator()
        self.context_menu.add_command(label="Copy URL", command=self.copy_selected_url)
        self.context_menu.add_command(label="Copy Title", command=self.copy_selected_title)

        # Details panel
        details_frame = ttk.LabelFrame(paned, text="Selected Entry Details", padding=8)
        paned.add(details_frame, weight=1)

        self.detail_text = tk.Text(
            details_frame,
            height=5,
            wrap=tk.WORD,
            font=("SF Pro Text", 12),
            borderwidth=0,
            highlightthickness=0,
        )
        self.detail_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.detail_text.configure(state=tk.DISABLED)

        detail_btns = ttk.Frame(details_frame)
        detail_btns.pack(side=tk.RIGHT, fill=tk.Y, padx=(8, 0))

        self.open_chrome_btn = ttk.Button(
            detail_btns,
            text="Open in Chrome Profile",
            command=self.open_selected_in_chrome,
            state=tk.DISABLED,
        )
        self.open_chrome_btn.pack(fill=tk.X, pady=(0, 4))

        self.open_default_btn = ttk.Button(
            detail_btns,
            text="Open in Default Browser",
            command=self.open_selected_in_default_browser,
            state=tk.DISABLED,
        )
        self.open_default_btn.pack(fill=tk.X, pady=(0, 4))

        self.copy_url_btn = ttk.Button(
            detail_btns,
            text="Copy URL",
            command=self.copy_selected_url,
            state=tk.DISABLED,
        )
        self.copy_url_btn.pack(fill=tk.X)

        # Row 5: Status & Progress bar
        status_bar = ttk.Frame(outer)
        status_bar.pack(fill=tk.X, pady=(8, 0))

        self.progress = ttk.Progressbar(status_bar, mode="determinate", length=180)
        self.progress.pack(side=tk.RIGHT, padx=(8, 0))

        status_label = ttk.Label(status_bar, textvariable=self.status_var)
        status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

    def _bind_shortcuts(self) -> None:
        self.query_entry.bind("<Return>", lambda _e: self.start_search())
        self.root.bind("<Command-f>", lambda _e: self._focus_query())
        self.root.bind("<Command-l>", lambda _e: self._focus_query())
        self.root.bind("<Command-c>", lambda _e: self._handle_copy_shortcut())
        self.root.bind("<Escape>", lambda _e: self.stop_search())

    def _focus_query(self) -> None:
        self.query_entry.focus_set()
        self.query_entry.select_range(0, tk.END)

    def _handle_copy_shortcut(self) -> None:
        if self.root.focus_get() is self.tree:
            self.copy_selected_url()

    def choose_chrome_dir(self) -> None:
        selected = filedialog.askdirectory(
            initialdir=str(self.chrome_dir if self.chrome_dir.exists() else Path.home()),
            title="Select Google Chrome User Data Directory",
        )
        if not selected:
            return
        self.chrome_dir = Path(selected)
        self.chrome_dir_var.set(str(self.chrome_dir))
        self.refresh_profiles()

    def refresh_profiles(self) -> bool:
        try:
            self.profiles = discover_chrome_profiles(self.chrome_dir)
        except OSError as exc:
            self.profiles = []
            self.profile_combo["values"] = ["All Profiles (0)"]
            self.profile_filter_var.set("All Profiles (0)")
            self.status_var.set("Cannot read Chrome data. Check access permissions or choose another folder.")
            messagebox.showerror(
                "Chrome Data Access Failed",
                chrome_access_error(self.chrome_dir, exc),
                parent=self.root,
            )
            return False
        profile_options = [f"All Profiles ({len(self.profiles)})"] + [p.label for p in self.profiles]
        self.profile_combo["values"] = profile_options
        self.profile_filter_var.set(profile_options[0])
        if self.profiles:
            self.status_var.set(
                f"Found {len(self.profiles)} Chrome profile(s) with History databases. Enter a keyword to search."
            )
        else:
            self.status_var.set(
                f"No Chrome profiles with History databases found in {self.chrome_dir}"
            )
        return True

    def _selected_profile_filter(self) -> ChromeProfile | None:
        selected = self.profile_filter_var.get()
        for profile in self.profiles:
            if profile.label == selected:
                return profile
        return None

    def start_search(self) -> None:
        if self.is_searching:
            self.stop_search()

        query = self.query_var.get().strip()
        if not query:
            if not messagebox.askyesno(
                "Empty Keyword",
                "No keyword entered. Load recent history entries across all profiles?",
            ):
                return

        if not (self.search_url_var.get() or self.search_title_var.get() or self.search_terms_var.get()):
            messagebox.showwarning(
                "No Fields Selected",
                "Please select at least one field to search (URL, Title, or Search terms).",
            )
            return

        options = SearchOptions(
            query=query,
            case_sensitive=self.case_var.get(),
            use_regex=self.regex_var.get(),
            search_url=self.search_url_var.get(),
            search_title=self.search_title_var.get(),
            search_terms=self.search_terms_var.get(),
            include_hidden=self.include_hidden_var.get(),
        )

        # Validate regex up front before starting threads
        if options.use_regex and query:
            try:
                re.compile(query, 0 if options.case_sensitive else re.IGNORECASE)
            except re.error as exc:
                messagebox.showerror("Invalid Regular Expression", f"Regex error: {exc}")
                return

        if not self.profiles and not self.refresh_profiles():
            return
        if not self.profiles:
            messagebox.showinfo(
                "No Profiles Found",
                f"No Chrome profiles with History databases were found in:\n{self.chrome_dir}",
            )
            return

        self.all_results = []
        self.displayed_results = []
        self._clear_tree()
        self._set_details_text("")
        self._update_action_buttons(enabled=False)

        self.is_searching = True
        self.search_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.export_btn.configure(state=tk.DISABLED)
        self.progress.configure(maximum=len(self.profiles), value=0)
        self.status_var.set(f"Searching across {len(self.profiles)} profile(s)...")

        cancel_event = threading.Event()
        self.cancel_event = cancel_event
        profiles_snapshot = list(self.profiles)

        def worker() -> None:
            t0 = time.perf_counter()

            def on_progress(
                completed: int,
                total: int,
                profile: ChromeProfile,
                _entries: list[HistoryEntry],
                err: str | None,
            ) -> None:
                self.event_queue.put(("progress", completed, total, profile.display_name, err))

            entries, errors = search_all_profiles(
                profiles_snapshot,
                options,
                cancel_event=cancel_event,
                progress_callback=on_progress,
            )
            elapsed = time.perf_counter() - t0
            self.event_queue.put(("done", entries, errors, elapsed, cancel_event.is_set()))

        self.search_thread = threading.Thread(target=worker, daemon=True)
        self.search_thread.start()

    def stop_search(self) -> None:
        if self.is_searching and self.cancel_event is not None:
            self.cancel_event.set()
            self.status_var.set("Stopping search...")

    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.event_queue.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    _, completed, total, profile_name, err = msg
                    self.progress.configure(maximum=total, value=completed)
                    suffix = f" (error reading {profile_name})" if err else ""
                    self.status_var.set(
                        f"Searched {completed}/{total} profiles ({profile_name}){suffix}..."
                    )
                elif kind == "done":
                    _, entries, errors, elapsed, cancelled = msg
                    self._on_search_complete(entries, errors, elapsed, cancelled)
        except queue.Empty:
            pass
        finally:
            self.root.after(50, self._poll_queue)

    def _on_search_complete(
        self,
        entries: list[HistoryEntry],
        errors: list[tuple[ChromeProfile, str]],
        elapsed: float,
        cancelled: bool,
    ) -> None:
        self.is_searching = False
        self.search_btn.configure(state=tk.NORMAL)
        self.stop_btn.configure(state=tk.DISABLED)
        self.all_results = entries

        # Update profile dropdown with match counts while keeping current selection if possible
        counts: dict[str, int] = {}
        for entry in entries:
            counts[entry.profile.dir_name] = counts.get(entry.profile.dir_name, 0) + 1

        prev_selected = self._selected_profile_filter()
        dropdown_values = [f"All Profiles ({len(entries)} matches across {len(counts)} profiles)"]
        new_selection = dropdown_values[0]
        for profile in self.profiles:
            cnt = counts.get(profile.dir_name, 0)
            label = f"{profile.label} — {cnt}" if cnt else profile.label
            dropdown_values.append(label)
            if prev_selected and prev_selected.dir_name == profile.dir_name:
                new_selection = label

        self.profile_combo["values"] = dropdown_values
        self.profile_filter_var.set(new_selection)

        self._apply_filter_and_render()

        state_word = "Cancelled" if cancelled else "Done"
        err_note = f" | {len(errors)} profile error(s)" if errors else ""
        self.status_var.set(
            f"{state_word}: {len(entries)} match(es) across {len(counts)}/{len(self.profiles)} "
            f"profile(s) in {elapsed:.2f}s{err_note}."
        )
        self.export_btn.configure(state=tk.NORMAL if self.displayed_results else tk.DISABLED)

    def _extract_selected_dir_filter(self) -> str | None:
        val = self.profile_filter_var.get()
        if val.startswith("All Profiles"):
            return None
        for profile in self.profiles:
            if val == profile.label or val.startswith(f"{profile.label} — "):
                return profile.dir_name
        return None

    def _apply_filter_and_render(self) -> None:
        target_dir = self._extract_selected_dir_filter()
        if target_dir is None:
            filtered = list(self.all_results)
        else:
            filtered = [e for e in self.all_results if e.profile.dir_name == target_dir]

        self.displayed_results = self._sort_entries(filtered)
        self._render_tree()
        self.export_btn.configure(state=tk.NORMAL if self.displayed_results else tk.DISABLED)

    def _sort_entries(self, entries: list[HistoryEntry]) -> list[HistoryEntry]:
        col = self.sort_column
        rev = self.sort_reverse

        def sort_key(entry: HistoryEntry):
            if col == "last_visited":
                return entry.last_visit_chrome_us
            if col == "profile":
                return entry.profile.display_name.lower()
            if col == "email":
                return entry.profile.email.lower()
            if col == "title":
                return entry.title.lower()
            if col == "url":
                return entry.url.lower()
            if col == "visits":
                return entry.visit_count
            return entry.last_visit_chrome_us

        return sorted(entries, key=sort_key, reverse=rev)

    def _sort_by(self, column: str) -> None:
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = column in ("last_visited", "visits")
        self._apply_filter_and_render()

    def _clear_tree(self) -> None:
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        self.row_entry_map.clear()

    def _render_tree(self) -> None:
        self._clear_tree()
        for entry in self.displayed_results:
            profile_text = (
                entry.profile.display_name
                if entry.profile.display_name == entry.profile.dir_name
                else f"{entry.profile.display_name} [{entry.profile.dir_name}]"
            )
            item_id = self.tree.insert(
                "",
                tk.END,
                values=(
                    entry.last_visit_str,
                    profile_text,
                    entry.profile.email,
                    entry.title or "(No Title)",
                    entry.url,
                    entry.visit_count,
                ),
            )
            self.row_entry_map[item_id] = entry

        self._set_details_text("")
        self._update_action_buttons(enabled=False)

    def _get_selected_entry(self) -> HistoryEntry | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self.row_entry_map.get(sel[0])

    def _update_details(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            self._set_details_text("")
            self._update_action_buttons(enabled=False)
            return

        lines = [
            f"Title:        {entry.title or '(No Title)'}",
            f"URL:          {entry.url}",
            f"Profile:      {entry.profile.label}",
            f"Last Visited: {entry.last_visit_str}   |   Visits: {entry.visit_count}   |   Typed: {entry.typed_count}"
            + ("   |   Hidden" if entry.hidden else ""),
        ]
        if entry.matched_search_terms:
            lines.append(f"Search Terms: {', '.join(entry.matched_search_terms)}")
        self._set_details_text("\n".join(lines))
        self._update_action_buttons(enabled=True)

    def _set_details_text(self, text: str) -> None:
        self.detail_text.configure(state=tk.NORMAL)
        self.detail_text.delete("1.0", tk.END)
        if text:
            self.detail_text.insert("1.0", text)
        self.detail_text.configure(state=tk.DISABLED)

    def _update_action_buttons(self, enabled: bool) -> None:
        state = tk.NORMAL if enabled else tk.DISABLED
        self.open_chrome_btn.configure(state=state)
        self.open_default_btn.configure(state=state)
        self.copy_url_btn.configure(state=state)

    def _show_context_menu(self, event: tk.Event) -> None:
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.tree.selection_set(row_id)
            self._update_details()
            self.context_menu.tk_popup(event.x_root, event.y_root)

    def open_selected_in_chrome(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        try:
            open_url_in_chrome_profile(entry.url, entry.profile.dir_name)
        except OSError as exc:
            messagebox.showerror("Open Failed", f"Could not open URL in Chrome:\n{exc}")

    def open_selected_in_default_browser(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        webbrowser.open(entry.url)

    def copy_selected_url(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(entry.url)
        self.status_var.set(f"Copied URL to clipboard ({entry.profile.display_name}).")

    def copy_selected_title(self) -> None:
        entry = self._get_selected_entry()
        if entry is None:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(entry.title or "")
        self.status_var.set("Copied title to clipboard.")

    def export_csv(self) -> None:
        if not self.displayed_results:
            return
        path = filedialog.asksaveasfilename(
            title="Export Search Results to CSV",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")],
            initialfile="chrome_history_results.csv",
        )
        if not path:
            return

        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(
                    [
                        "last_visited",
                        "profile_name",
                        "profile_dir",
                        "account_email",
                        "title",
                        "url",
                        "visit_count",
                        "typed_count",
                        "hidden",
                        "search_terms",
                    ]
                )
                for entry in self.displayed_results:
                    writer.writerow(
                        [
                            entry.last_visit_str,
                            entry.profile.display_name,
                            entry.profile.dir_name,
                            entry.profile.email,
                            entry.title,
                            entry.url,
                            entry.visit_count,
                            entry.typed_count,
                            entry.hidden,
                            "; ".join(entry.matched_search_terms),
                        ]
                    )
            self.status_var.set(f"Exported {len(self.displayed_results)} row(s) to {path}")
        except OSError as exc:
            messagebox.showerror("Export Failed", f"Could not write CSV:\n{exc}")


def run_cli(args: argparse.Namespace) -> int:
    """Optional CLI mode when `--cli` is passed."""
    chrome_dir = Path(args.chrome_dir)
    try:
        profiles = discover_chrome_profiles(chrome_dir)
    except OSError as exc:
        print(chrome_access_error(chrome_dir, exc), file=sys.stderr)
        return 1
    if not profiles:
        print(f"No Chrome profiles found in {args.chrome_dir}", file=sys.stderr)
        return 1

    options = SearchOptions(
        query=args.keyword or "",
        case_sensitive=args.case_sensitive,
        use_regex=args.regex,
        include_hidden=not args.no_hidden,
    )
    entries, errors = search_all_profiles(profiles, options)
    for entry in entries[: args.limit if args.limit > 0 else len(entries)]:
        print(
            f"[{entry.last_visit_str}] [{entry.profile.label}] "
            f"{entry.title or '(No Title)'} -> {entry.url} (visits={entry.visit_count})"
        )
    if errors:
        for prof, err in errors:
            print(f"Error in {prof.dir_name}: {err}", file=sys.stderr)
    print(f"\nTotal matches: {len(entries)} across {len(profiles)} profiles", file=sys.stderr)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Search a keyword across every Google Chrome profile's history on macOS."
    )
    parser.add_argument("keyword", nargs="?", default="", help="Optional initial keyword to search")
    parser.add_argument(
        "--chrome-dir",
        default=str(DEFAULT_CHROME_DIR),
        help="Path to Google Chrome user data directory",
    )
    parser.add_argument("--cli", action="store_true", help="Print results in terminal instead of GUI")
    parser.add_argument("--case-sensitive", action="store_true", help="Case-sensitive matching")
    parser.add_argument("--regex", action="store_true", help="Treat keyword as regular expression")
    parser.add_argument("--no-hidden", action="store_true", help="Exclude hidden redirect URLs")
    parser.add_argument("--limit", type=int, default=0, help="Limit CLI output rows (0 = all)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.cli:
        return run_cli(args)

    root = tk.Tk()
    ChromeHistorySearchGUI(root, chrome_dir=Path(args.chrome_dir), initial_query=args.keyword)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
