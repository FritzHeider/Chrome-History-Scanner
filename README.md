# Chrome History Scanner

Zero-dependency Python 3 + Tkinter desktop utility that searches a keyword across every Google Chrome profile's browsing history (`Default`, `Profile 1`, `Profile 2`, `Guest Profile`, etc.) on macOS.

Search locally using either an interactive desktop window or terminal output.
By default, profiles are discovered in
`~/Library/Application Support/Google/Chrome`.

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

## Quick start

Clone the repository and launch the application:

```bash
git clone https://github.com/FritzHeider/Chrome-History-Scanner.git
cd Chrome-History-Scanner
python3 chrome_history_search.py
```

Enter a keyword and click **Search**. Select a result to inspect its details,
double-click it to open it in the matching Chrome profile, or use **Export CSV...**
to save the displayed results.

If access is denied, follow the macOS permission instructions below.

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

### Command-line options

- `keyword`: optional query; quote multi-word queries in your shell.
- `--cli`: print matches in the terminal instead of opening the GUI.
- `--chrome-dir PATH`: use a different Chrome user data directory.
- `--case-sensitive`: enable case-sensitive matching in CLI mode.
- `--regex`: interpret the CLI query as a regular expression.
- `--no-hidden`: exclude history records marked hidden in CLI mode.
- `--limit N`: print at most N CLI matches; 0 means all matches. This limits
  output, not the amount of history searched.
- `-h`, `--help`: display the command-line help.

For example:

```bash
python3 chrome_history_search.py "python documentation" --cli --limit 20
python3 chrome_history_search.py 'github\.com/.+/cpython' --cli --regex
python3 chrome_history_search.py --help
```

In GUI mode, configure matching with the window's checkboxes. The matching flags
above apply to CLI searches; they do not initialize GUI checkboxes.

### Search behavior

- Non-regex queries require every term to match somewhere in the enabled fields.
  Use double quotes within the query to group a phrase.
- Matching is case-insensitive unless case sensitivity is enabled.
- The GUI can search URL, title, and stored search terms independently.
- Results are initially ordered by most recent visit, and timestamps use local
  time.
- An empty CLI query loads all matching history records. The GUI asks for
  confirmation before searching with an empty keyword.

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

## Privacy and limitations

- Searches query temporary local copies of history databases rather than
  modifying Chrome's original history. Copying a live database is not an atomic
  snapshot; concurrent Chrome writes can still cause a read failure.
- The search itself does not upload history. Opening a result launches Chrome
  or your default browser and may make network requests.
- History and CSV exports may contain sensitive URLs, account emails, titles,
  and search terms. Keep exports and database copies out of version control;
  custom export filenames may need additional ignore rules.
- Only history saved in the selected local profiles can be searched. This tool
  does not recover deleted history or Incognito browsing sessions.
- Tkinter is imported even in CLI mode, so the Python installation must include
  it for either mode.

## Project files

- `chrome_history_search.py`: profile discovery, history queries, GUI, and CLI.
- `test_chrome_history_search.py`: synthetic-database and permission-error tests.
- `.gitignore`: local caches, environments, and default history-output exclusions.
