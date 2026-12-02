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

## Permission-error fix summary

Previously, denied access to the Chrome data directory raised an unhandled
`PermissionError` during startup and closed the application. The update:

- Keeps the GUI open when profile discovery fails, showing an error dialog with
  recovery instructions instead of a traceback.
- Handles filesystem errors during profile rescans and clears the profile list
  so inaccessible profiles are not retained.
- Avoids automatically starting an initial keyword search when discovery fails.
- Reports discovery failures in CLI mode on standard error and exits with status 1.
- Distinguishes missing or non-directory paths from denied access rather than
  silently reporting a protected folder as empty.
- Adds regression tests for permission denial, recovery after access is restored,
  missing paths, and other filesystem errors.

This fixes error handling; it does **not** grant or bypass macOS privacy
permissions. Reading Chrome data still requires your authorization.

## Requirements

- macOS with Google Chrome profile data available locally.
- Python 3.10 or newer with Tkinter installed and working.
- Permission for the terminal or IDE launching Python to read Chrome's data.

No third-party Python packages are required. If Python reports
`ModuleNotFoundError: No module named 'tkinter'`, install Tkinter support for
your Python distribution before launching the application or running its tests.

## Usage

Run these commands from the directory containing `chrome_history_search.py`.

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

Use a different Chrome user data directory or an accessible local copy:

```bash
python3 chrome_history_search.py --chrome-dir "/path/to/Chrome"
```

Select the parent directory containing profile folders such as `Default` and
`Profile 1`, not a profile folder or an individual `History` file.
In the GUI, **Choose Folder...** changes this directory.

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

## Verify the fix

### Automated tests

From the project directory, run:

```bash
python3 -m unittest -v test_chrome_history_search.py
```

Expect all 11 tests to pass when a Tk display is available. The GUI smoke test
is skipped if Tk cannot create a display. The tests use synthetic Chrome data,
not your browsing history, and simulate permission denial without changing
your system permissions.

Optionally check Python syntax:

```bash
python3 -m py_compile chrome_history_search.py test_chrome_history_search.py
```

### Manual verification

1. Launch `python3 chrome_history_search.py`.
2. If Chrome access is blocked, confirm that a **Chrome Data Access Failed**
   dialog explains how to grant access and that the application stays open
   after you dismiss it. You can retry with **Rescan Profiles** or select an
   accessible data directory with **Choose Folder...**.
3. Follow the macOS permission steps above, fully restart the launching terminal
   or IDE, and launch the script again.
4. Confirm the status bar reports discovered profiles. Enter a keyword known to
   appear in your saved history and click **Search**; matching entries should
   appear without the original startup traceback.
5. To check CLI discovery-error handling while access is blocked, run:

   ```bash
   python3 chrome_history_search.py "my keyword" --cli
   ```

   Expect recovery instructions on standard error and exit status 1, not a
   traceback. This applies to profile discovery failures; errors reading an
   individual profile during a search are reported separately.

If no profiles are found without an access error, confirm the selected directory
contains profile subfolders with `History` databases. An incorrect path or data
without saved history is different from denied access.
