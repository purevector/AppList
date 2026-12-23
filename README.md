# AppList — Installed Apps by Date

> **Vibe-coded disclosure:** This project was written ("vibe-coded")
> largely with AI coding assistance, with human direction and testing.
> It is published as-is, without warranty. Please review the source —
> especially the uninstall feature — before running it with
> administrator rights.

A simple single-file app that lists everything installed on your machine
sorted by install/update date (newest first). Everything — GUI, CLI and
data collection — lives in **`app_gui.py`**; there are no other files to install.

```bash
chmod +x app_gui.py     # once
./app_gui.py            # GUI (default when run with no arguments)
```

## GUI

![AppList GUI — Applications tab, sorted by Installed date (newest first)](screenshot.png)

Two tabs:

- **Applications** — user-visible apps from the XDG application
  directories, including Flatpak and Snap apps, with icons.
  Double-click (or select + **Launch App**) to launch one.
- **APT Packages** — every package installed via apt/dpkg
  (on Arch: pacman, on Fedora/RHEL: rpm). Double-click (or select +
  **Package Details**) to see the full `dpkg -s` details.

Click any column header to sort by it — the Installed column defaults
to newest first. Installed and Updated dates are shown separately;
`≤2026-11-25` in Installed means "installed before records begin"
(see Dates below). The search box filters both tabs live.
The **Size** column shows the installed size of each app/package
as reported by the package manager (dpkg `Installed-Size`, pacman
`%SIZE%`, rpm `SIZE`; for System apps, the owning package's size),
also available as `size_bytes` in `--json` output.

**Uninstalling:** the **Uninstall App** button (Applications tab)
removes Flatpak apps and System apps (via their owning apt package);
the **Remove Package** button (APT Packages tab) removes apt
packages. A confirmation dialog first previews exactly what will
happen — for apt it runs an `apt-get` simulation listing every
affected package (computed in the background and cached, so toggling
options is instant; the first result can take a few seconds for
large packages) — with options to purge configuration files and
remove unused dependencies (apt), or delete app data and unused
runtimes (Flatpak). Essential dpkg packages are refused outright,
and Local/Snap/pacman/rpm entries can't be uninstalled from here
(the button stays disabled and its tooltip explains why). Removal
shows a live log; administrator actions ask via PolicyKit (`pkexec`).
System-wide removals affect all users on the machine.

Requires GTK 3 via PyGObject (`python3-gi`, pre-installed on
Linux Mint/Ubuntu).

## CLI

Passing any option switches to terminal output:

```bash
./app_gui.py -n 10                    # 10 most recently installed apps
./app_gui.py --oldest                 # oldest installed first
./app_gui.py --sort updated -n 10     # sort by Updated date instead
./app_gui.py --search firefox
./app_gui.py --since 2026-01-01
./app_gui.py --source flatpak
./app_gui.py --json                   # machine-readable output
./app_gui.py --packages               # every installed apt package
./app_gui.py --packages --oldest -n 20
./app_gui.py --gui                    # force the GUI
./app_gui.py --help
```

The CLI needs nothing beyond Python 3.8+ (standard library only) and
works even where GTK is not installed.

## How it works / dates

Installed and Updated are shown separately, taken from each system's
transaction history where available:

- **APT packages:** parsed from `/var/log/dpkg.log` and its monthly
  rotations (about a year is retained). Installed = first `install`
  transaction of the current installation; Updated = last
  `install`/`upgrade` transaction. A `remove`/`purge` ends that
  installation, so a package that is removed and later reinstalled
  shows the reinstall as its Installed date.
  Packages that shipped with the OS (or predate the retained logs)
  have no install line, so Installed shows `≤` plus the earliest
  retained log date — an upper bound, since the exact date is no
  longer recorded. Packages never touched since they landed on the
  machine show their `/var/lib/dpkg/info/<package>.list` time for both.
- **Applications:** collected from `/usr/share/applications`,
  `/usr/local/share/applications`, `~/.local/share/applications`, and
  the Flatpak/Snap export directories. Only visible
  `Type=Application` entries are shown; same-named entries are
  de-duplicated (user installs shadow system ones). System apps
  inherit both dates from their owning dpkg package — *not* the
  `.desktop` file's own timestamp, which dpkg preserves from when
  the `.deb` was built and can predate the OS installation by years.
  Flatpak apps use `flatpak history` (first vs. last deploy of the
  current installation, per installation scope; an `uninstall` resets
  it, so a reinstalled app shows the reinstall date).
  Snap and local apps have no transaction history, so both dates
  fall back to the `.desktop` file time.
- **pacman / rpm packages:** no separate history is parsed; the
  recorded install time (`%INSTALLDATE%` / `%{INSTALLTIME}`, which
  is rewritten on upgrade) is shown for both dates.
