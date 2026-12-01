# Chrome Multi-Profile History Search (macOS)

Zero-dependency Python 3 + Tkinter desktop utility that searches a keyword across every Google Chrome profile's browsing history (`Default`, `Profile 1`, `Profile 2`, `Guest Profile`, etc.) on macOS.

## Features

- **Automatic profile discovery** in `~/Library/Application Support/Google/Chrome` (or any custom folder), resolving profile names and account emails from `Local State` / `Preferences`.
- **Safe concurrent reading** across all profiles even while Chrome is running (copies each `History` SQLite database and any `-wal`/`-shm`/`-journal` sidecars to a temporary directory before querying).
- **Rich search options**: multi-word matching (with quoted phrases), case-sensitive toggle, regular expressions, URL/Title/Search-terms field toggles, and hidden/redirect URL inclusion toggle.
- **Interactive GUI**:
  - Sortable table (`Last Visited`, `Profile`, `Account`, `Title`, `URL`, `Visits`).
  - Profile filter dropdown showing match counts per profile.
  - Full-entry detail panel at the bottom.
  - Double-click or use buttons / right-click context menu to open a result directly in its matched Chrome profile, open in your default browser, or copy the URL/title.
  - Export displayed results to CSV.

## Usage

Launch the GUI:

```bash
python3 chrome_history_search.py
```

Or pre-fill and run a search immediately:

```bash
python3 chrome_history_search.py "my keyword"
```

Optional terminal (CLI) mode:

```bash
python3 chrome_history_search.py "my keyword" --cli
```

## Running Tests

```bash
python3 -m unittest -v test_chrome_history_search.py
```

## macOS: Operation not permitted / PermissionError

macOS privacy protections can block reading Chrome's data even when the folder
belongs to your user. The GUI reports the error without exiting; CLI mode prints
recovery instructions and exits with status 1.

1. Open **System Settings > Privacy & Security > Full Disk Access**.
2. Enable the terminal or IDE that launches Python. Allow any macOS prompt asking
   that app to access Chrome's data.
3. Fully quit and reopen that terminal or IDE, then launch the script again.

`chmod` and `sudo` are not substitutes for macOS privacy permission. Alternatively,
select an accessible copy of Chrome's user data using **Choose Folder...** or
`--chrome-dir`; select the parent folder containing `Default`, `Profile 1`, etc.,
not an individual `History` file. Use **Rescan Profiles** to retry after access
becomes available.
