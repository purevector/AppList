#!/usr/bin/env python3
"""Installed Apps by Date -- applications and apt packages, by date.

Single-file app with a graphical interface and a command-line mode:

* Run with no arguments for the GUI: an "Applications" tab (visible
  apps incl. Flatpak/Snap, double-click to launch) and an "APT
  Packages" tab (every apt/dpkg package; pacman/rpm where present,
  double-click for details). Click column headers to sort -- Installed
  defaults to newest first; Installed and Updated are shown separately.
  Apps (Flatpak, and System apps via their owning apt package) and apt
  packages can also be uninstalled from the GUI, after a confirmation
  that previews exactly what will be removed; Essential dpkg packages
  are refused. Local, Snap, pacman and rpm entries cannot be
  uninstalled from here.
* Pass any option for terminal output (see ``--help``): ``--packages``
  lists apt packages instead of applications, ``--gui`` forces the GUI.

Installed and Updated dates are shown separately. For apt packages --
and for system applications, via their owning dpkg package -- both
come from ``/var/log/dpkg.log`` (first ``install`` line vs. last
``install``/``upgrade`` line; monthly log rotations are included).
A ``remove``/``purge`` line ends the current installation, so a
package removed and later reinstalled shows the reinstall as its
Installed date (the same epoch reset applies to Flatpak via
``flatpak history``'s ``uninstall`` rows). Packages installed before
the retained logs begin show "≤" plus the earliest retained log date,
since their exact install date is no longer recorded anywhere. (A
system app's own ``.desktop`` file time is *not* used: dpkg preserves
the timestamp baked into the .deb when it was built, which can be
years before installation.) Flatpak apps use ``flatpak history``
(first vs. last deploy of the current installation, per installation
scope). Snap, local, pacman and rpm entries fall back to a single
file/transaction time shown for both dates.

Note: GUI searching uses a Gtk.TreeModelFilter over each list store;
typing only refilters the existing rows (~20ms for ~2000 packages,
debounced per typing pause). Rebuilding the stores per keystroke
cost ~0.2s each, which made the search box freeze while typing.
The filter model is not Gtk.TreeSortable, so column-header clicks
sort the child list store instead (the filter preserves child order)
and the sort indicator is maintained manually. (Wrapping the filter
in a Gtk.TreeModelSort was tried first, but that combination crashed
intermittently on this GTK/PyGObject build.)

The CLI needs only the standard library. The GUI additionally needs
GTK 3 via PyGObject (``python3-gi``, pre-installed on Linux
Mint/Ubuntu); it is imported optionally so the CLI still works
without it.
"""

from __future__ import annotations

import argparse
import calendar
import gzip
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, time, timezone
from functools import lru_cache
from pathlib import Path

try:
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, Gio, Gtk, GLib

    _GTK_IMPORT_ERROR = None
except (ImportError, ValueError) as exc:  # GUI unavailable; CLI still works
    Gdk = GdkPixbuf = Gio = Gtk = GLib = None  # type: ignore[assignment]
    _GTK_IMPORT_ERROR = exc


@dataclass
class AppEntry:
    name: str
    app_id: str  # .desktop file name without the .desktop suffix
    date: str | None  # ISO update date (YYYY-MM-DD); kept for compatibility
    source: str  # System | Local | Flatpak | Snap
    path: str
    icon: str = ""  # Icon= value from the .desktop file (name or path)
    install_date: str | None = None  # first recorded install (ISO date)
    update_date: str | None = None  # last install/upgrade (ISO date)
    # True when install_date is only an upper bound (installed before
    # the retained dpkg logs begin); displayed with a "≤" prefix.
    install_approx: bool = False
    size_bytes: int | None = None  # installed size (manager-reported)

    # Filled in during collection for uninstall support; excluded from
    # JSON output, like the sort keys below.
    _flatpak_scope: str | None = None  # "user" | "system" (Flatpak apps)
    _owner_packages: tuple[tuple[str, str], ...] = ()  # dpkg owners (name, arch)
    # True when this (non-System) entry shadows a System .desktop file
    # of the same name, so _owner_packages/dates/size above were copied
    # from that system file's dpkg owner (see collect_apps).
    _shadows_system: bool = False

    # sort keys filled in during collection; excluded from JSON output
    _dt: datetime | None = None  # update datetime
    _install_dt: datetime | None = None  # install datetime

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "id": self.app_id,
            "date": self.date,
            "install_date": self.install_date,
            "update_date": self.update_date,
            "install_approx": self.install_approx,
            "source": self.source,
            "path": self.path,
            "icon": self.icon,
            "size_bytes": self.size_bytes,
        }


@dataclass
class PackageEntry:
    name: str
    version: str
    arch: str
    date: str | None  # ISO update date; kept for compatibility
    source: str  # apt | pacman | rpm
    install_date: str | None = None  # first recorded install (ISO date)
    update_date: str | None = None  # last install/upgrade (ISO date)
    install_approx: bool = False  # install_date is a "≤" upper bound
    size_bytes: int | None = None  # installed size (manager-reported)

    _dt: datetime | None = None  # update datetime
    _install_dt: datetime | None = None  # install datetime

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "arch": self.arch,
            "date": self.date,
            "install_date": self.install_date,
            "update_date": self.update_date,
            "install_approx": self.install_approx,
            "source": self.source,
            "size_bytes": self.size_bytes,
        }


def _mtime_dt(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def _iso_date(dt: datetime | None) -> str | None:
    return dt.date().isoformat() if dt else None


def _fmt_date(iso: str | None, approx: bool = False) -> str:
    """Display form of an ISO date; '≤' marks an upper-bound install date."""
    if not iso:
        return "Unknown"
    return f"≤{iso}" if approx else iso


def _fmt_size(num_bytes: int | None) -> str:
    """Display form of a byte count in MB; '—' when the size is unknown."""
    if num_bytes is None or num_bytes < 0:
        return "—"
    return f"{num_bytes / 1024**2:.2f} MB"


def _set_both_dates(entry, install_dt, update_dt, approx: bool = False) -> None:
    """Fill install/update fields (and the legacy ``date`` alias) on an entry."""
    entry._install_dt = install_dt
    entry._dt = update_dt
    entry.install_date = _iso_date(install_dt)
    entry.update_date = _iso_date(update_dt)
    entry.install_approx = approx
    entry.date = entry.update_date


# ---------------------------------------------------------------------------
# Applications (.desktop entries)
# ---------------------------------------------------------------------------

def desktop_dirs() -> list[Path]:
    """Application directories, lowest precedence first.

    Later entries override earlier ones with the same file name, per
    the XDG basedir spec (a user install shadows a system one).
    """
    dirs: list[Path] = []

    def add(p: Path) -> None:
        if p not in dirs:
            dirs.append(p)

    home = Path.home()
    # System-wide (lowest first)
    add(Path("/usr/share/applications"))
    add(Path("/usr/local/share/applications"))
    add(Path("/var/lib/snapd/desktop/applications"))  # snaps, system install
    add(Path("/var/lib/flatpak/exports/share/applications"))  # flatpaks, system
    # $XDG_DATA_DIRS (default /usr/local/share:/usr/share)
    for d in os.environ.get("XDG_DATA_DIRS", "").split(":"):
        if d:
            add(Path(d) / "applications")
    # Per-user (appended last, so they shadow system entries)
    add(home / "snap" / "applications")
    add(home / ".local/share/flatpak/exports/share/applications")
    xdg_home = os.environ.get("XDG_DATA_HOME")
    if xdg_home:
        add(Path(xdg_home) / "applications")
    add(home / ".local/share/applications")
    return dirs


def source_for(path: Path, home: Path) -> str:
    parts = set(path.parts)
    if "flatpak" in parts:
        return "Flatpak"
    if "snap" in parts or "snapd" in parts:
        return "Snap"
    try:
        path.relative_to(home)
        return "Local"
    except ValueError:
        return "System"


def _flatpak_scope_for_path(path: Path, home: Path) -> str | None:
    """Installation scope ("user"/"system") implied by a .desktop path."""
    user_dir = home / ".local/share/flatpak/exports/share/applications"
    try:
        path.relative_to(user_dir)
        return "user"
    except ValueError:
        pass
    if str(path).startswith("/var/lib/flatpak/exports/share/applications"):
        return "system"
    if "flatpak" in path.parts:  # any other Flatpak export location
        try:
            path.relative_to(home)
            return "user"
        except ValueError:
            return "system"
    return None


def parse_desktop(path: Path) -> dict[str, str] | None:
    """Parse the [Desktop Entry] group; return None on read failure."""
    entry: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_entry = False
    for raw in lines:
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or "=" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        # Keep only the un-localized key (Name, not Name[en_GB]).
        if "[" in key:
            continue
        entry[key] = value.strip()
    return entry


def collect_apps(dirs: list[Path] | None = None) -> list[AppEntry]:
    """Collect visible applications, de-duplicated by .desktop file name."""
    if dirs is None:
        dirs = desktop_dirs()
    home = Path.home()
    by_id: dict[str, AppEntry] = {}  # later (higher-precedence) dirs win
    # Highest-precedence System entry per file name, kept even when a
    # later Local/Flatpak/Snap entry shadows it (see below).
    shadowed_system_by_name: dict[str, AppEntry] = {}

    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.desktop")):
            meta = parse_desktop(path)
            if meta is None:
                continue
            if meta.get("Type", "Application") != "Application":
                continue
            if meta.get("Hidden", "").lower() == "true":
                continue
            if meta.get("NoDisplay", "").lower() == "true":
                continue
            dt = _mtime_dt(path)
            entry = AppEntry(
                name=meta.get("Name") or path.stem,
                app_id=path.stem,
                date=_iso_date(dt),
                source=source_for(path, home),
                path=str(path),
                icon=meta.get("Icon", ""),
            )
            # Default: locally generated files (Flatpak/Snap/local, and
            # system files with no dpkg owner) have no separate install
            # record, so install == update == file time. The overrides
            # below refine this where transaction logs exist.
            _set_both_dates(entry, dt, dt)
            if entry.source == "System":
                shadowed_system_by_name[path.name] = entry
            by_id[path.name] = entry

    # Record each Flatpak app's installation scope (needed to uninstall
    # from the right installation) ...
    for entry in by_id.values():
        if entry.source == "Flatpak":
            entry._flatpak_scope = _flatpak_scope_for_path(Path(entry.path), home)

    # A user-local .desktop file (e.g. a copy of firefox.desktop with
    # a tweaked Exec=) shadows the system one of the same name. Keep
    # the winning entry for launching, but enrich it from the shadowed
    # system file's dpkg owner below: dates, size and uninstall then
    # follow the package that actually provides the app.
    for filename, system_entry in shadowed_system_by_name.items():
        winner = by_id.get(filename)
        if winner is not None and winner is not system_entry \
                and winner.source != "System":
            winner._shadows_system = True

    # System (.desktop) files shipped in a .deb keep the timestamp from
    # when the package was *built*, not when it was installed here --
    # it can predate this OS installation by years. For dpkg-owned
    # files, use the owning package's install/update date instead
    # (the same date shown for that package in the APT tab), and keep
    # the owner package(s) themselves for uninstall support.
    system_paths = [Path(e.path) for e in by_id.values()
                    if e.source == "System"]
    _seen_system_paths = set(system_paths)
    for filename, system_entry in shadowed_system_by_name.items():
        if by_id.get(filename) is system_entry:
            continue  # the shadowed candidate is the winner itself
        shadowed_path = Path(system_entry.path)
        if shadowed_path not in _seen_system_paths:
            system_paths.append(shadowed_path)
            _seen_system_paths.add(shadowed_path)
    owners_by_path = _dpkg_owners_for_paths(system_paths)
    for path_str, owners in owners_by_path.items():
        by_id[Path(path_str).name]._owner_packages = owners
    # Only pay for the sizes query when an app actually has a
    # dpkg owner to size from; indexed by name once for the fallback
    # below instead of scanning the whole size map per owner.
    if any(e._owner_packages for e in by_id.values()):
        manager_sizes = _dpkg_manager_sizes()
        sizes_by_name: dict[str, set[int]] = {}
        for (pkg_name, _arch), size in manager_sizes.items():
            sizes_by_name.setdefault(pkg_name, set()).add(size)

        def _owner_size(owner):
            # dpkg-query -S omits the arch when only one variant is
            # installed ("blueman" vs "blueman:amd64"); fall back to
            # the unique installed variant with that name.
            if owner in manager_sizes:
                return manager_sizes[owner]
            name, arch = owner
            if arch:
                return None
            matches = sizes_by_name.get(name)
            return next(iter(matches)) if matches and len(matches) == 1 else None

        for entry in by_id.values():
            if entry._owner_packages:
                known = [v for v in (_owner_size(o)
                                     for o in entry._owner_packages)
                         if v is not None]
                if known:
                    entry.size_bytes = sum(known)
    for path_str, (inst_dt, upd_dt, approx) in \
            _dpkg_owner_dates(system_paths, owners_by_path=owners_by_path).items():
        _set_both_dates(by_id[Path(path_str).name], inst_dt, upd_dt, approx)

    # Flatpak records every deploy in its history, so install and
    # update dates are exact there too. History is per installation
    # scope and an uninstall starts a new epoch (see
    # _parse_flatpak_history), so a reinstalled app shows its current
    # installation rather than the removed one.
    if any(e.source == "Flatpak" for e in by_id.values()):
        history = _parse_flatpak_history()
        for entry in by_id.values():
            if entry.source != "Flatpak":
                continue
            scope_history = history.get(entry._flatpak_scope or "", {})
            if entry.app_id in scope_history:
                inst_dt, upd_dt = scope_history[entry.app_id]
                _set_both_dates(entry, inst_dt, upd_dt)
    return list(by_id.values())


# ---------------------------------------------------------------------------
# Packages (dpkg / pacman / rpm)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=4)
def _dpkg_list_mtimes(info_dir: Path) -> dict[str, datetime]:
    """Map of ``<package>.list`` file name -> mtime for an info dir.

    One directory scan instead of one or two ``stat()`` calls per
    package (thousands of packages). Cached; callers that reload
    clear it alongside the dpkg-log cache.
    """
    mtimes: dict[str, datetime] = {}
    try:
        scan = os.scandir(info_dir)
    except OSError:
        return mtimes
    with scan:
        for entry in scan:
            if not entry.name.endswith(".list"):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            mtimes[entry.name] = datetime.fromtimestamp(
                st.st_mtime, tz=timezone.utc)
    return mtimes


def _dpkg_list_dt(name: str, arch: str = "",
                  info_dir: Path = Path("/var/lib/dpkg/info")) -> datetime | None:
    """Install/update time of a dpkg package (its .list file's mtime)."""
    mtimes = _dpkg_list_mtimes(info_dir)
    candidates = [f"{name}:{arch}.list", f"{name}.list"] if arch else [f"{name}.list"]
    for candidate in candidates:
        dt = mtimes.get(candidate)
        if dt is not None:
            return dt
    return None


# One regex for a dpkg.log line: timestamp groups 1-6, then optionally
# the action (group 7) and package token (group 8) of an
# install/upgrade/remove/purge line. Any timestamped line still counts
# towards the retained-logs window even when groups 7/8 are absent.
_DPKG_LINE_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2}) "
    r"(?:(install|upgrade|remove|purge) (\S+))?")
_ARCH_RE = re.compile(r"[a-z0-9-]+")


def _local_tz():
    return datetime.now().astimezone().tzinfo


@lru_cache(maxsize=4)
def _parse_dpkg_log(log_dir: Path = Path("/var/log")):
    """Parse dpkg.log and its rotations (oldest retained first).

    Returns ``(per_package, earliest)`` where per_package maps
    ``(name, arch)`` to ``(first_install_dt, last_transaction_dt)`` of
    the package's *current* installation (either may be None) and
    earliest is the oldest transaction datetime present in the retained
    logs, or None if there are none. A ``remove``/``purge`` line ends
    the current installation: any later ``install`` starts a fresh
    epoch, so a reinstalled package reports the reinstall as its
    install date rather than the removed installation. Log timestamps
    are local time; they are interpreted as such.
    """
    per_package: dict[tuple[str, str], tuple[datetime | None, datetime | None]] = {}
    earliest: datetime | None = None
    local_tz = _local_tz()

    def rotation_key(p: Path) -> int:
        suffix = p.name[len("dpkg.log"):]
        suffix = suffix[:-3] if suffix.endswith(".gz") else suffix
        return int(suffix[1:]) if suffix.startswith(".") and suffix[1:].isdigit() else 0

    files = sorted(log_dir.glob("dpkg.log*"), key=rotation_key, reverse=True)
    for path in files:
        opener = gzip.open if path.name.endswith(".gz") else open
        try:
            fh = opener(path, "rt", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                # Any timestamped line counts towards the retained-logs
                # window (used as the install-date bound for pre-log
                # packages); only install/upgrade/remove/purge lines
                # update packages. Files are oldest-rotation first and
                # lines are chronological, so a remove/purge simply
                # drops the current epoch and a later install starts a
                # new one.
                # The timestamp fields are fixed-width digits, so build
                # the datetime from int() groups -- strptime() per line
                # (with its per-call locale lookups) dominated the parse.
                match = _DPKG_LINE_RE.match(line)
                if not match:
                    continue
                try:
                    dt = datetime(
                        int(match.group(1)), int(match.group(2)),
                        int(match.group(3)), int(match.group(4)),
                        int(match.group(5)), int(match.group(6)),
                        tzinfo=local_tz)
                except ValueError:
                    continue
                if earliest is None or dt < earliest:
                    earliest = dt
                action, token = match.group(7), match.group(8)
                if action is None:
                    continue
                name, sep, arch = token.rpartition(":")
                if not sep or not _ARCH_RE.fullmatch(arch):
                    name, arch = token, ""
                key = (name, arch)
                if action in ("remove", "purge"):
                    # End of the current installation (a following
                    # purge after remove is a harmless no-op).
                    per_package.pop(key, None)
                    continue
                first_install, last_txn = per_package.get(key, (None, None))
                if action == "install" and (
                        first_install is None or dt < first_install):
                    first_install = dt
                if last_txn is None or dt > last_txn:
                    last_txn = dt
                per_package[key] = (first_install, last_txn)
    return per_package, earliest


def _index_by_name(log_map: dict) -> dict[str, list]:
    """Map package name -> its ``log_map`` values across all arches.

    Built once per collection so the arch-fallback in
    :func:`_package_dates` is a dict lookup instead of a scan of the
    whole log map for every package that misses its exact arch
    (the common case: most packages have no arch-suffixed log line).
    """
    by_name: dict[str, list] = {}
    for (pkg_name, _arch), value in log_map.items():
        by_name.setdefault(pkg_name, []).append(value)
    return by_name


def _package_dates(name: str, arch: str, info_dir: Path,
                   log_map: dict, earliest_log_dt: datetime | None,
                   *, by_name: dict[str, list] | None = None):
    """(install_dt, update_dt, install_is_upper_bound) for a dpkg package.

    Exact when the package's current installation began within the
    retained dpkg logs (a remove/purge before it does not affect the
    date: a reinstall is exact). Packages that predate those logs
    (e.g. shipped with the OS) have no install line, so their install
    date is bounded above by the earliest retained log entry. Packages
    with no log entries at all have not been touched since they landed
    here, so their .list file time serves as both dates.
    """
    list_dt = _dpkg_list_dt(name, arch, info_dir)
    entry = log_map.get((name, arch))
    if entry is None:  # fall back to any arch of the same package
        if by_name is not None:
            candidates = by_name.get(name, [])
        else:
            candidates = [v for (n, _a), v in log_map.items() if n == name]
        if candidates:
            entry = max(candidates, key=lambda v: v[1] or datetime.min.replace(tzinfo=timezone.utc))
    if entry is None:
        return list_dt, list_dt, False
    first_install, last_txn = entry
    known = [d for d in (first_install, last_txn, list_dt) if d is not None]
    updated = max(known) if known else None
    if first_install is not None:
        return first_install, updated, False
    if earliest_log_dt is not None:
        return earliest_log_dt, updated, True
    return list_dt, updated, True


def _flatpak_history_dt(stamp: str, now_local: datetime,
                        local_tz) -> datetime | None:
    """Parse a year-less ``flatpak history`` time (e.g. ``Dec 19 23:41:17``).

    ``flatpak history`` prints no year, so the current year is assumed,
    shifted back a year for entries that would otherwise be in the
    future. Feb 29 in a non-leap current year uses the most recent leap
    year not after today. Returns None for an unparseable stamp.
    """
    try:
        naive = datetime.strptime(f"{stamp} {now_local.year}",
                                  "%b %d %H:%M:%S %Y")
    except ValueError:
        # Feb 29 in a non-leap current year: use the most
        # recent leap year not after today.
        try:
            naive = datetime.strptime(f"{stamp} 2000",
                                      "%b %d %H:%M:%S %Y")
        except ValueError:
            return None
        year = now_local.year
        while not calendar.isleap(year):
            year -= 1
        naive = naive.replace(year=year)
    dt = naive.replace(tzinfo=local_tz)
    if dt > now_local:
        try:
            dt = dt.replace(year=dt.year - 1)
        except ValueError:  # Feb 29 -> previous year has no Feb 29
            dt = dt.replace(year=dt.year - 1, day=28)
    return dt


def _parse_flatpak_history_text(
        out: str, now_local: datetime | None = None,
) -> dict[str, tuple[datetime, datetime]]:
    """Parse one installation's history into app ID -> (first, last) deploy.

    Expects the output of
    ``flatpak history --columns=time,change,ref,installation`` (tab-
    separated; change is ``deploy install``, ``deploy update`` or
    ``uninstall``; ref is ``app/<id>/<arch>/<branch>``).

    Rows are oldest first (flatpak history's default order). An
    ``uninstall`` row drops the app's current epoch, so a reinstall
    starts a fresh first deploy instead of inheriting the dates of the
    removed installation. Runtime refs are ignored.
    """
    if now_local is None:
        now_local = datetime.now().astimezone()
    local_tz = now_local.tzinfo or _local_tz()
    apps: dict[str, tuple[datetime, datetime]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        stamp = parts[0].strip()
        change = parts[1].strip()
        ref = parts[2].strip()
        ref_parts = ref.split("/")
        if len(ref_parts) < 4 or ref_parts[0] != "app":
            continue  # runtime refs and malformed rows
        app_id = ref_parts[1]
        if change == "uninstall":
            apps.pop(app_id, None)
            continue
        if change not in ("deploy install", "deploy update"):
            continue
        dt = _flatpak_history_dt(stamp, now_local, local_tz)
        if dt is None:
            continue
        if app_id in apps:
            first, last = apps[app_id]
            apps[app_id] = (min(first, dt), max(last, dt))
        else:
            # First deploy seen for this epoch (a deploy update with no
            # earlier install row in history keeps the previous
            # first-seen behaviour).
            apps[app_id] = (dt, dt)
    return apps


def _parse_flatpak_history() -> dict[str, dict[str, tuple[datetime, datetime]]]:
    """Map installation scope ("system"/"user") -> app ID ->
    (first_deploy, last_deploy) of the app's current installation.

    Each installation's history is parsed separately: the same app can
    be installed in both scopes with different dates, and the caller
    picks the history matching the app's scope. An ``uninstall`` drops
    the app's earlier epoch within that scope (see
    :func:`_parse_flatpak_history_text`).
    """
    history: dict[str, dict[str, tuple[datetime, datetime]]] = {
        "system": {}, "user": {}}
    if shutil.which("flatpak") is None:
        return history
    now_local = datetime.now().astimezone()
    for scope in ("system", "user"):
        try:
            out = subprocess.run(
                ["flatpak", "history", f"--{scope}",
                 "--columns=time,change,ref,installation"],
                capture_output=True, text=True, timeout=60, check=False,
                env={**os.environ, "LC_ALL": "C"},
            ).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        history[scope] = _parse_flatpak_history_text(out, now_local)
    return history


def _dpkg_owners_for_paths(
        paths: list[Path],
        info_dir: Path = Path("/var/lib/dpkg/info"),
) -> dict[str, tuple[tuple[str, str], ...]]:
    """Map file paths to their dpkg owner package(s) as (name, arch).

    Uses one batched ``dpkg-query -S`` call. Paths with no dpkg owner
    (e.g. manually dropped into /usr/local/share) are simply absent
    from the result.
    """
    if not paths or shutil.which("dpkg-query") is None \
            or not info_dir.is_dir():
        return {}
    try:
        out = subprocess.run(
            ["dpkg-query", "-S", *[str(p) for p in paths]],
            capture_output=True, text=True, timeout=120, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    owners_by_path: dict[str, tuple[tuple[str, str], ...]] = {}
    for line in out.splitlines():
        owners_str, sep, path = line.rpartition(": ")
        if not sep:
            continue
        owners = []
        for owner in owners_str.split(","):
            name, _, arch = owner.strip().partition(":")
            if name and (name, arch) not in owners:
                owners.append((name, arch))
        if owners:
            owners_by_path[path] = tuple(owners)
    return owners_by_path


def _dpkg_owner_dates(
        paths: list[Path],
        info_dir: Path = Path("/var/lib/dpkg/info"),
        owners_by_path: dict[str, tuple[tuple[str, str], ...]] | None = None,
) -> dict[str, tuple[datetime | None, datetime | None, bool]]:
    """Map file paths to (install, update, install_is_bound) of their owner.

    Callers that also need the owner packages themselves (uninstall)
    can pass ``owners_by_path`` from :func:`_dpkg_owners_for_paths` to
    avoid a second ``dpkg-query -S`` call.
    """
    if owners_by_path is None:
        owners_by_path = _dpkg_owners_for_paths(paths, info_dir)
    if not owners_by_path:
        return {}
    log_map, earliest = _parse_dpkg_log()
    by_name = _index_by_name(log_map)
    dates: dict[str, tuple[datetime | None, datetime | None, bool]] = {}
    for path, owners in owners_by_path.items():
        best = None
        for name, arch in owners:
            candidate = _package_dates(name, arch, info_dir, log_map,
                                         earliest, by_name=by_name)
            if candidate[1] is not None and (
                    best is None or candidate[1] > (best[1] or candidate[1])):
                best = candidate  # several owners: latest update wins
        if best is not None:
            dates[path] = best
    return dates


@lru_cache(maxsize=1)
def _dpkg_installed_rows() -> tuple[tuple[str, str, str, str, str], ...]:
    """Every ``dpkg-query -W`` row in one call, shared by the package
    list and the app-size lookup (previously two near-identical
    queries per GUI reload). Each row is (name, version, arch,
    status, installed-size KiB). Cached like the dpkg-log parse;
    cleared on reload.
    """
    if shutil.which("dpkg-query") is None:
        return ()
    fmt = "${Package}\t${Version}\t${Architecture}\t${Status}\t${Installed-Size}\n"
    try:
        out = subprocess.run(
            ["dpkg-query", "-W", "-f=" + fmt],
            capture_output=True, text=True, timeout=120, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ()
    rows: list[tuple[str, str, str, str, str]] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 5:
            rows.append((parts[0], parts[1], parts[2], parts[3], parts[4]))
    return tuple(rows)


def collect_dpkg_packages(info_dir: Path = Path("/var/lib/dpkg/info"),
                          log_dir: Path = Path("/var/log")) -> list[PackageEntry]:
    if shutil.which("dpkg-query") is None:
        return []
    log_map, earliest_log_dt = _parse_dpkg_log(log_dir)
    by_name = _index_by_name(log_map)
    packages: list[PackageEntry] = []
    for name, version, arch, status, installed_size in _dpkg_installed_rows():
        if status != "install ok installed":
            continue
        inst_dt, upd_dt, approx = _package_dates(
            name, arch, info_dir, log_map, earliest_log_dt, by_name=by_name)
        entry = PackageEntry(name, version, arch, _iso_date(upd_dt), "apt")
        if installed_size.isdigit():
            entry.size_bytes = int(installed_size) * 1024  # KiB -> bytes
        _set_both_dates(entry, inst_dt, upd_dt, approx)
        packages.append(entry)
    return packages


def collect_pacman_packages(local_dir: Path = Path("/var/lib/pacman/local")) -> list[PackageEntry]:
    packages: list[PackageEntry] = []
    if not local_dir.is_dir():
        return packages
    for desc in sorted(local_dir.glob("*/desc")):
        fields: dict[str, str] = {}
        current = None
        try:
            lines = desc.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if line.startswith("%") and line.endswith("%"):
                current = line.strip("%")
                fields.setdefault(current, "")
            elif current and line.strip() and not fields[current]:
                fields[current] = line.strip()
        name = fields.get("NAME")
        if not name:
            continue
        dt = None
        raw = fields.get("INSTALLDATE")
        if raw and raw.isdigit():
            dt = datetime.fromtimestamp(int(raw), tz=timezone.utc)
        entry = PackageEntry(name, fields.get("VERSION", ""),
                             fields.get("ARCH", ""), _iso_date(dt), "pacman")
        if fields.get("SIZE", "").isdigit():
            entry.size_bytes = int(fields["SIZE"])
        # %INSTALLDATE% is rewritten on upgrade, so it serves as both.
        _set_both_dates(entry, dt, dt)
        packages.append(entry)
    return packages


def collect_rpm_packages() -> list[PackageEntry]:
    if shutil.which("rpm") is None:
        return []
    fmt = "%{NAME}\t%{VERSION}-%{RELEASE}\t%{ARCH}\t%{INSTALLTIME}\t%{SIZE}\n"
    try:
        out = subprocess.run(
            ["rpm", "-qa", "--queryformat", fmt],
            capture_output=True, text=True, timeout=300, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    packages: list[PackageEntry] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        name, version, arch, installtime, size = parts
        dt = None
        if installtime.isdigit() and int(installtime) > 0:
            dt = datetime.fromtimestamp(int(installtime), tz=timezone.utc)
        entry = PackageEntry(name, version, arch, _iso_date(dt), "rpm")
        if size.isdigit():  # rpm SIZE is already in bytes
            entry.size_bytes = int(size)
        # rpm replaces the record on upgrade; INSTALLTIME is both dates.
        _set_both_dates(entry, dt, dt)
        packages.append(entry)
    return packages


def collect_packages() -> list[PackageEntry]:
    if Path("/var/lib/dpkg/info").is_dir():
        return collect_dpkg_packages()
    if Path("/var/lib/pacman/local").is_dir():
        return collect_pacman_packages()
    return collect_rpm_packages()


# ---------------------------------------------------------------------------
# Sizes
# ---------------------------------------------------------------------------

def _dpkg_manager_sizes() -> dict[tuple[str, str], int]:
    """(name, arch) -> installed size in bytes (shared dpkg-query)."""
    sizes: dict[tuple[str, str], int] = {}
    for name, _version, arch, _status, installed_size in _dpkg_installed_rows():
        if installed_size.isdigit():
            sizes[(name, arch)] = int(installed_size) * 1024  # KiB -> bytes
    return sizes


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def sort_entries(entries, oldest_first: bool, by: str = "installed"):
    """Newest first by default; unknown dates always sort last.

    ``by`` selects the date to sort by: "installed" (default) or "updated".
    """
    def sort_dt(entry):
        return entry._install_dt if by == "installed" else entry._dt

    dated = [e for e in entries if sort_dt(e) is not None]
    undated = [e for e in entries if sort_dt(e) is None]
    dated.sort(key=lambda e: (sort_dt(e), e.name.lower()),
               reverse=not oldest_first)
    undated.sort(key=lambda e: e.name.lower())
    return dated + undated


def filter_entries(entries, query: str):
    """Keep entries whose name/id (apps) or name/version (packages)
    contains ``query`` (case-insensitive).  Empty query keeps all."""
    needle = query.strip().lower()
    if not needle:
        return list(entries)

    def haystack(entry) -> str:
        if isinstance(entry, AppEntry):
            return f"{entry.name} {entry.app_id}".lower()
        return f"{entry.name} {entry.version}".lower()

    return [e for e in entries if needle in haystack(e)]


def print_apps(entries: list[AppEntry]) -> None:
    print(f"{'Installed':<12} {'Updated':<12} {'Name':<40} {'Source':<10} ID")
    print(f"{'-' * 9:<12} {'-' * 7:<12} {'-' * 4:<40} {'-' * 6:<10} {'-' * 2}")
    for e in entries:
        name = e.name if len(e.name) <= 40 else e.name[:37] + "..."
        print(f"{_fmt_date(e.install_date, e.install_approx):<12} "
              f"{_fmt_date(e.update_date):<12} "
              f"{name:<40} {e.source:<10} {e.app_id}")


def print_packages(entries: list[PackageEntry]) -> None:
    print(f"{'Installed':<12} {'Updated':<12} {'Package':<40} {'Version':<28} Arch")
    print(f"{'-' * 9:<12} {'-' * 7:<12} {'-' * 7:<40} {'-' * 7:<28} {'-' * 4}")
    for e in entries:
        name = e.name if len(e.name) <= 40 else e.name[:37] + "..."
        version = e.version if len(e.version) <= 28 else e.version[:25] + "..."
        print(f"{_fmt_date(e.install_date, e.install_approx):<12} "
              f"{_fmt_date(e.update_date):<12} "
              f"{name:<40} {version:<28} {e.arch}")



# ---------------------------------------------------------------------------
# GUI (GTK 3; imported optionally above so the CLI works without it)
# ---------------------------------------------------------------------------

# Applications store columns
(A_ICON, A_INSTALLED, A_INSTALLED_TS, A_UPDATED, A_UPDATED_TS,
 A_NAME, A_SOURCE, A_ID, A_PATH, A_SIZE, A_SIZE_BYTES) = range(11)
A_SEARCH = 11  # hidden: lowercased "name id" for the filter model
# Packages store columns
(P_INSTALLED, P_INSTALLED_TS, P_UPDATED, P_UPDATED_TS,
 P_NAME, P_VERSION, P_ARCH, P_SOURCE, P_SIZE, P_SIZE_BYTES) = range(10)
P_SEARCH = 10  # hidden: lowercased "name version" for the filter model

PACKAGE_MANAGERS = {"apt": "APT", "dpkg": "APT", "pacman": "Pacman", "rpm": "RPM"}


def package_details(entry: PackageEntry) -> str:
    """Human-readable details for one package (read-only queries only)."""
    commands = {
        "apt": ["dpkg", "-s", entry.name],
        "dpkg": ["dpkg", "-s", entry.name],
        "pacman": ["pacman", "-Qi", entry.name],
        "rpm": ["rpm", "-qi", entry.name],
    }
    cmd = commands.get(entry.source)
    if cmd is None:
        return f"{entry.name} {entry.version}".strip()
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return f"No details available for {entry.name}."
    return (result.stdout or result.stderr or f"No details for {entry.name}.").strip()


# ---------------------------------------------------------------------------
# Uninstall (apt packages / Flatpak apps; GUI only)
# ---------------------------------------------------------------------------
#
# Uninstalling is deliberately split into a pure "builder" step (which
# entry + options -> exact command, or a refusal) and an execution
# step, so the risky decisions -- command construction, Essential
# package refusal, unsupported sources -- are unit-testable without
# touching the real package databases. Commands are argument arrays
# (never a shell), and every target name is validated first.

_UNINSTALL_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:\-]*$")


class UnsupportedUninstallError(ValueError):
    """This entry cannot be uninstalled by AppList (see message)."""


class EssentialPackageError(ValueError):
    """Refusing to uninstall an Essential dpkg package."""


@dataclass(frozen=True)
class UninstallAction:
    """One fully-built uninstall operation, ready to execute."""

    engine: str  # "apt" | "flatpak"
    title: str  # human-readable name being removed
    targets: tuple[str, ...]  # apt specs ("name[:arch]") or Flatpak IDs
    scope_label: str  # e.g. "system — affects all users on this machine"
    requires_auth: bool
    command: tuple[str, ...]
    summary: str  # multi-line confirmation text
    follow_up_command: tuple[str, ...] | None = None  # run only on success
    # Optional prominent warning shown as its own bold label in the
    # confirmation dialog (kept out of ``summary`` so it cannot be
    # lost in that wall of text), e.g. a shadowed local override
    # file that the package transaction will not remove.
    warning: str | None = None


@lru_cache(maxsize=1024)
def _dpkg_is_essential(spec: str) -> bool:
    """True if dpkg marks ``spec`` ("name[:arch]") as Essential: yes.

    Fails closed: any failure to verify raises
    :class:`EssentialPackageError` (refusing the uninstall) rather
    than silently allowing it. A bare multiarch spec can match
    several variants (one line each), so any ``yes`` line counts.
    """
    if shutil.which("dpkg-query") is None:
        raise EssentialPackageError(
            f"Refusing to uninstall {spec}: cannot verify whether it "
            "is an Essential package (dpkg-query not found).")
    try:
        out = subprocess.run(
            ["dpkg-query", "-W", "-f=${Essential}", spec],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EssentialPackageError(
            f"Refusing to uninstall {spec}: cannot verify whether it "
            f"is an Essential package ({exc}).") from exc
    if out.returncode != 0:
        raise EssentialPackageError(
            f"Refusing to uninstall {spec}: cannot verify whether it "
            "is an Essential package (dpkg-query failed).")
    return any(line.strip().lower() == "yes"
               for line in out.stdout.splitlines())


def _apt_spec(name: str, arch: str) -> str:
    return f"{name}:{arch}" if arch and arch != "all" else name


def _check_target(value: str, what: str) -> None:
    if not _UNINSTALL_TARGET_RE.fullmatch(value):
        raise UnsupportedUninstallError(
            f"Refusing to uninstall: invalid {what} name {value!r}.")


def _with_pkexec(command: list[str]) -> tuple[str, ...]:
    if shutil.which("pkexec") is None:
        raise UnsupportedUninstallError(
            "pkexec (PolicyKit) is not available, so administrator "
            "actions cannot be authorised from the GUI.")
    return ("pkexec", *command)


def _build_apt_action(title: str, targets: list[tuple[str, str]], *,
                      purge: bool, auto_remove: bool,
                      detail_lines: tuple[str, ...] = (),
                      warning: str | None = None) -> UninstallAction:
    if shutil.which("apt-get") is None:
        raise UnsupportedUninstallError("apt-get is not available.")
    specs = []
    for name, arch in targets:
        _check_target(name, "package")
        if arch:
            _check_target(arch, "architecture")
        specs.append(_apt_spec(name, arch))
    essential = [s for s in specs if _dpkg_is_essential(s)]
    if essential:
        raise EssentialPackageError(
            "Refusing to uninstall Essential package(s): "
            + ", ".join(essential)
            + ".\nRemoving these would break the system.")
    verb = "purge" if purge else "remove"
    command = ["env", "DEBIAN_FRONTEND=noninteractive",
               "apt-get", verb, "-y"]
    if auto_remove:
        command.append("--auto-remove")
    command.extend(specs)
    summary_lines = [f"APT package(s): {', '.join(specs)}", *detail_lines,
                     "This is a system-wide change: it affects all users "
                     "on this machine.",
                     "Configuration files will also be deleted."
                     if purge else "Configuration files will be kept."]
    if auto_remove:
        summary_lines.append(
            "Unused dependencies will also be removed (apt autoremove).")
    return UninstallAction(
        engine="apt", title=title, targets=tuple(specs),
        scope_label="system — affects all users on this machine",
        requires_auth=True,
        command=_with_pkexec(command),
        summary="\n".join(summary_lines), warning=warning)


def _build_flatpak_action(entry: AppEntry, *, delete_data: bool,
                          remove_unused: bool) -> UninstallAction:
    if shutil.which("flatpak") is None:
        raise UnsupportedUninstallError("flatpak is not available.")
    _check_target(entry.app_id, "Flatpak app")
    scope = entry._flatpak_scope or _flatpak_scope_for_path(
        Path(entry.path), Path.home())
    if scope not in ("user", "system"):
        raise UnsupportedUninstallError(
            f"Cannot determine the Flatpak installation for {entry.name}.")
    base = ["flatpak", "uninstall", "-y", f"--{scope}"]
    if delete_data:
        base.append("--delete-data")
    base.append(entry.app_id)
    requires_auth = scope == "system"
    command = _with_pkexec(base) if requires_auth else tuple(base)
    follow_up = None
    if remove_unused:
        unused = ["flatpak", "uninstall", "-y", f"--{scope}", "--unused"]
        follow_up = _with_pkexec(unused) if requires_auth else tuple(unused)
    if scope == "user":
        scope_label = "your user installation only"
    else:
        scope_label = "the system installation — affects all users on this machine"
    summary_lines = [
        f"Flatpak app: {entry.app_id}",
        f"Installed: {_fmt_date(entry.install_date, entry.install_approx)}"
        f" · Updated: {_fmt_date(entry.update_date)}",
        "App data will be deleted." if delete_data
        else "App data will be kept.",
    ]
    if remove_unused:
        summary_lines.append("Unused Flatpak runtimes will also be removed.")
    return UninstallAction(
        engine="flatpak", title=entry.name, targets=(entry.app_id,),
        scope_label=scope_label, requires_auth=requires_auth,
        command=command, summary="\n".join(summary_lines),
        follow_up_command=follow_up)


def build_app_uninstall_action(entry: AppEntry, *, purge: bool = False,
                               auto_remove: bool = False,
                               delete_data: bool = False,
                               remove_unused: bool = False) -> UninstallAction:
    """Build the uninstall action for an application entry.

    Raises :class:`UnsupportedUninstallError` for sources with no safe
    package-manager transaction (Local, Snap -- unless they shadow a
    dpkg-owned System entry, in which case the owning apt package is
    the transaction) and :class:`EssentialPackageError` when the
    owning apt package is Essential.
    """
    if entry.source == "Flatpak":
        return _build_flatpak_action(entry, delete_data=delete_data,
                                     remove_unused=remove_unused)
    if entry.source == "System" or entry._owner_packages:
        if not entry._owner_packages:
            raise UnsupportedUninstallError(
                f"{entry.name} is not owned by any apt package, so "
                "AppList has no package transaction to undo.\n"
                "It may have been installed manually (e.g. copied to "
                "/usr/local/share/applications).")
        detail_lines = [
            f"Installed: {_fmt_date(entry.install_date, entry.install_approx)}"
            f" · Updated: {_fmt_date(entry.update_date)}",
            "Uninstalling the owning apt package(s) removes every "
            "file they provide, not just this app's menu entry.",
        ]
        warning = None
        if entry._shadows_system:
            warning = (f"Your local override at {entry.path} is not "
                       "removed by this; delete it manually or a "
                       "broken menu entry will remain.")
        return _build_apt_action(
            entry.name, list(entry._owner_packages), purge=purge,
            auto_remove=auto_remove,
            detail_lines=tuple(detail_lines), warning=warning)
    raise UnsupportedUninstallError(
        f"{entry.source} apps cannot be uninstalled from AppList: "
        "they are not managed by apt or Flatpak's transaction history.")


def build_package_uninstall_action(entry: PackageEntry, *, purge: bool = False,
                                   auto_remove: bool = False,
                                   delete_data: bool = False,
                                   remove_unused: bool = False) -> UninstallAction:
    """Build the uninstall action for a package entry (apt only for now).

    ``delete_data``/``remove_unused`` are accepted (and ignored) so the
    GUI can share one options set across engines.
    """
    if entry.source != "apt":
        raise UnsupportedUninstallError(
            f"Only apt packages can be removed from AppList for now, "
            f"not {entry.source} packages.")
    return _build_apt_action(
        entry.name, [(entry.name, entry.arch)], purge=purge,
        auto_remove=auto_remove,
        detail_lines=(
            f"Version: {entry.version}"
            + (f" · Architecture: {entry.arch}" if entry.arch else ""),
            f"Installed: {_fmt_date(entry.install_date, entry.install_approx)}"
            f" · Updated: {_fmt_date(entry.update_date)}"))


def _uninstall_eligibility(entry, is_app: bool) -> tuple[bool, str]:
    """(eligible, tooltip) for the Uninstall button, decided cheaply.

    This runs on every selection change, so it must not build a
    command or spawn subprocesses (no Essential check, no tool
    availability checks): eligibility is purely a function of the
    entry's source/owners. The full validation -- Essential refusal
    included, failing closed -- still happens in the builders when
    the user actually confirms an uninstall, so an ineligible-at-
    confirm-time entry (e.g. an Essential package, whose button is
    now enabled) is refused there with the same message.
    """
    if is_app:
        if entry.source == "Flatpak":
            scope = entry._flatpak_scope or _flatpak_scope_for_path(
                Path(entry.path), Path.home())
            if scope not in ("user", "system"):
                return False, (f"Cannot determine the Flatpak "
                               f"installation for {entry.name}.")
            scope_label = ("your user installation only" if scope == "user"
                           else "the system installation — affects all "
                           "users on this machine")
            return True, (f"Uninstall {entry.name} "
                          f"({scope_label.split(' —')[0]})")
        if entry._owner_packages:
            # Includes Local/Snap entries shadowing a dpkg-owned
            # System entry (owners copied during collection).
            return True, f"Uninstall {entry.name} (system)"
        if entry.source == "System":
            return False, (
                f"{entry.name} is not owned by any apt package, so "
                "AppList has no package transaction to undo.\n"
                "It may have been installed manually (e.g. copied to "
                "/usr/local/share/applications).")
        if entry._shadows_system:
            return False, (
                f"{entry.name} overrides a system app that is not "
                "owned by any apt package, so AppList has no package "
                "transaction to undo.")
        return False, (f"{entry.source} apps cannot be uninstalled "
                       "from AppList: they are not managed by apt or "
                       "Flatpak's transaction history.")
    if entry.source != "apt":
        return False, (f"Only apt packages can be removed from "
                       f"AppList for now, not {entry.source} packages.")
    return True, f"Uninstall {entry.name} (system)"


def _parse_apt_removed_packages(output: str) -> list[str]:
    """Extract the "will be REMOVED" list from apt-get simulation output."""
    removed: list[str] = []
    in_section = False
    for line in output.splitlines():
        if "will be REMOVED:" in line:
            in_section = True
            continue
        if in_section:
            if not line.strip() or re.match(r"^\d+ upgraded", line.strip()):
                break
            removed.extend(line.split())
    return removed


# apt-get -s is expensive (it loads the full package lists/status and
# runs the dependency solver: ~1s for a small package, ~10s when the
# removal would break half the desktop). Cache previews by
# (targets, auto_remove) -- notably *ignoring* purge, because for
# installed packages remove and purge delete exactly the same set of
# packages (purge only differs in config files). Toggling
# Remove<->Purge in the confirmation dialog is then instant instead
# of re-running the solver. The cache is cleared when a confirmation
# dialog opens and after a successful uninstall.
_APT_PREVIEW_CACHE: dict[tuple[tuple[str, ...], bool], str] = {}


def _apt_preview_cache_get(targets, auto_remove: bool) -> str | None:
    return _APT_PREVIEW_CACHE.get((tuple(targets), bool(auto_remove)))


def _clear_apt_preview_cache() -> None:
    _APT_PREVIEW_CACHE.clear()


def _apt_removal_preview_uncached(targets: tuple[str, ...], *,
                                  auto_remove: bool = False) -> str:
    if shutil.which("apt-get") is None:
        return "apt simulation unavailable (apt-get not found)."
    # Always simulate "remove": as noted above, the removed-package
    # set is the same for purge.
    cmd = ["apt-get", "-s", "remove", "-y"]
    if auto_remove:
        cmd.append("--auto-remove")
    cmd.extend(targets)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=120, check=False,
                                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"apt simulation failed: {exc}"
    combined = f"{result.stdout}\n{result.stderr}"
    if result.returncode != 0:
        tail = "\n".join(combined.strip().splitlines()[-15:])
        return f"apt simulation failed (exit {result.returncode}):\n{tail}"
    removed = _parse_apt_removed_packages(result.stdout)
    if removed:
        return "apt would remove:\n" + ", ".join(removed)
    return "apt simulation found no packages to remove."


def apt_removal_preview(targets: tuple[str, ...], *, purge: bool = False,
                        auto_remove: bool = False) -> str:
    """Human-readable (cached) preview via ``apt-get -s`` (no root).

    ``purge`` is accepted for call-site clarity but deliberately not
    part of the cache/simulation key: it does not change which
    packages are removed.
    """
    key = (tuple(targets), bool(auto_remove))
    cached = _APT_PREVIEW_CACHE.get(key)
    if cached is not None:
        return cached
    text = _apt_removal_preview_uncached(key[0], auto_remove=key[1])
    if len(_APT_PREVIEW_CACHE) >= 64:
        _APT_PREVIEW_CACHE.pop(next(iter(_APT_PREVIEW_CACHE)))
    _APT_PREVIEW_CACHE[key] = text
    return text


def _execute_uninstall(action: UninstallAction, emit_line) -> int:
    """Run an uninstall action, streaming output lines to ``emit_line``.

    Returns the failing command's exit code, or 0 when every command
    (including any follow-up) succeeded. stdin is /dev/null and no
    shell is involved, so commands can never block waiting for input.
    """
    commands = [action.command]
    if action.follow_up_command:
        commands.append(action.follow_up_command)
    for command in commands:
        emit_line("$ " + " ".join(command))
        try:
            process = subprocess.Popen(
                list(command), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                text=True, bufsize=1)
        except OSError as exc:
            emit_line(f"Could not run {' '.join(command)}: {exc}")
            return 127
        if process.stdout is None:
            return 127
        for line in process.stdout:
            emit_line(line.rstrip("\n"))
        return_code = process.wait()
        if return_code != 0:
            return return_code
    return 0


# Gtk is None when PyGObject is missing; the class is then never
# instantiated (gui_main reports the import error first).
_WindowBase = Gtk.Window if Gtk is not None else object


class AppListWindow(_WindowBase):
    def __init__(self):
        super().__init__(title="Installed Apps by Date")
        self.set_default_size(1040, 620)
        self.set_position(Gtk.WindowPosition.CENTER)
        self._query = ""
        self._apps: list[AppEntry] = []
        self._packages: list[PackageEntry] = []
        # O(1) selection lookups, rebuilt whenever data is applied.
        self._apps_by_key: dict[tuple[str, str], AppEntry] = {}
        self._packages_by_key: dict[tuple[str, str, str], PackageEntry] = {}
        # Background collection state (see reload/_start_load).
        self._loading = False
        self._loading_which: str | None = None
        self._pending_which: str | None = None
        self._packages_loaded = False
        # Notebook page as last reported by switch-page; get_current_
        # page() is stale during that signal (and -1 while unrealized).
        self._current_page = 0
        self._icon_cache: dict[str, GdkPixbuf.Pixbuf | None] = {}
        self._search_timeout_id = 0
        self._query_holder = [""]
        self._column_sort_info = []  # [(column, sort_col_id)] refs kept alive

        self._build_layout()
        self.reload("apps")  # Packages tab loads lazily on first visit

    # -- layout ---------------------------------------------------------

    def _build_layout(self) -> None:
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        vbox.set_border_width(10)
        self.add(vbox)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        vbox.pack_start(toolbar, False, False, 0)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Search by name or ID…")
        self.search_entry.set_hexpand(True)
        # "changed" (GtkEntry) rather than "search-changed": the latter
        # is not emitted for programmatic set_text() calls.
        self.search_entry.connect("changed", self._on_search_changed)
        toolbar.pack_start(self.search_entry, True, True, 0)

        refresh_btn = Gtk.Button.new_with_mnemonic("_Refresh")
        refresh_btn.set_image(Gtk.Image.new_from_icon_name(
            "view-refresh", Gtk.IconSize.BUTTON))
        refresh_btn.connect("clicked", lambda *_: self.reload())
        toolbar.pack_start(refresh_btn, False, False, 0)

        self.notebook = Gtk.Notebook()
        vbox.pack_start(self.notebook, True, True, 0)
        self.notebook.connect("switch-page", self._on_page_switched)

        self.apps_tree, self.apps_store, self.apps_filter = \
            self._make_apps_page()
        self.notebook.append_page(self._wrap(self.apps_tree), Gtk.Label(label="Applications"))

        self.pkgs_tree, self.pkgs_store, self.pkgs_filter = \
            self._make_packages_page()
        self.pkgs_page = self._wrap(self.pkgs_tree)
        self.notebook.append_page(self.pkgs_page, Gtk.Label(label="APT Packages"))

        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        vbox.pack_start(bottom, False, False, 0)

        self.status_label = Gtk.Label()
        self.status_label.set_xalign(0.0)
        self.status_label.set_hexpand(True)
        bottom.pack_start(self.status_label, True, True, 0)

        self.details_btn = Gtk.Button.new_with_mnemonic("Package _Details")
        self.details_btn.connect("clicked", lambda *_: self._show_selected_details())
        bottom.pack_start(self.details_btn, False, False, 0)

        self.launch_btn = Gtk.Button.new_with_mnemonic("_Launch App")
        self.launch_btn.set_image(Gtk.Image.new_from_icon_name(
            "media-play", Gtk.IconSize.BUTTON))
        self.launch_btn.connect("clicked", lambda *_: self.launch_selected_app())
        bottom.pack_start(self.launch_btn, False, False, 0)

        # One contextual uninstall button: "Uninstall App" on the
        # Applications tab, "Remove Package" on the Packages tab.
        self.uninstall_btn = Gtk.Button.new_with_mnemonic("_Uninstall")
        self.uninstall_btn.set_image(Gtk.Image.new_from_icon_name(
            "edit-delete", Gtk.IconSize.BUTTON))
        self.uninstall_btn.connect(
            "clicked", lambda *_: self._uninstall_selected())
        bottom.pack_start(self.uninstall_btn, False, False, 0)
        self._update_buttons()

    @staticmethod
    def _wrap(tree: Gtk.TreeView) -> Gtk.ScrolledWindow:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.add(tree)
        return scrolled

    def _text_column(self, tree: Gtk.TreeView, title: str, text_col: int,
                     sort_col: int, expand: bool = False,
                     min_width: int = 0,
                     align: float = 0.0) -> Gtk.TreeViewColumn:
        column = Gtk.TreeViewColumn(title)
        renderer = Gtk.CellRendererText()
        if align:
            renderer.set_property("xalign", align)
        column.pack_start(renderer, True)
        column.add_attribute(renderer, "text", text_col)
        # NOTE: do not call column.set_sort_column_id() -- the tree's
        # filter model is not TreeSortable, and Gtk would emit criticals
        # trying (and failing) to sort it on header clicks. Remember
        # the sort column ourselves instead (keeping a reference to the
        # column wrapper so identity lookups stay valid).
        column._sort_col = sort_col
        self._column_sort_info.append((column, sort_col))
        # set_sort_column_id() (not called here, see above) is what
        # normally makes a header clickable; without it real clicks
        # never emit "clicked" (programmatic emit() still works, which
        # hid this bug from tests). Enable it explicitly.
        column.set_clickable(True)
        column.connect("clicked", self._on_column_clicked)
        # FIXED sizing + fixed-height mode (enabled at the end of the
        # page builders): rows are uniform single-line text, and this
        # lets Gtk process refilter row insert/delete in O(1) instead
        # of measuring/scrolling over ~2000 rows per search pause.
        column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        column.set_expand(expand)
        column.set_resizable(True)
        if min_width:
            column.set_min_width(min_width)
        tree.append_column(column)
        return column

    @staticmethod
    def _mark_sort_column(tree, marked, order) -> None:
        for col in tree.get_columns():
            col.set_sort_indicator(col is marked)
            if col is marked:
                col.set_sort_order(order)

    def _mark_sort_by_id(self, tree, sort_col_id, order) -> None:
        for col in tree.get_columns():
            marked = getattr(col, "_sort_col", None) == sort_col_id
            col.set_sort_indicator(marked)
            if marked:
                col.set_sort_order(order)

    def _on_column_clicked(self, column) -> None:
        # The tree's model is a Gtk.TreeModelFilter (not TreeSortable),
        # so sort the child ListStore ourselves; the filter preserves
        # the child order, and the header indicator is set manually.
        for tree, store in ((self.apps_tree, self.apps_store),
                            (self.pkgs_tree, self.pkgs_store)):
            if column in tree.get_columns():
                break
        sort_col = column._sort_col
        cur_id, cur_order = store.get_sort_column_id()
        if sort_col == cur_id and cur_order == Gtk.SortType.ASCENDING:
            order = Gtk.SortType.DESCENDING
        else:
            order = Gtk.SortType.ASCENDING
        store.set_sort_column_id(sort_col, order)
        self._mark_sort_column(tree, column, order)
        self._update_buttons()

    def _make_apps_page(self):
        store = Gtk.ListStore(GdkPixbuf.Pixbuf, str, int, str, int,
                              str, str, str, str, str, int, str)
        store.set_sort_column_id(A_INSTALLED_TS, Gtk.SortType.DESCENDING)
        apps_filter = Gtk.TreeModelFilter(child_model=store)
        query_holder = self._query_holder

        def app_visible(model, tree_iter, _data):
            query = query_holder[0]
            return not query or query in model[tree_iter][A_SEARCH]

        apps_filter.set_visible_func(app_visible, None)

        tree = Gtk.TreeView.new_with_model(apps_filter)
        tree.set_search_column(A_NAME)

        icon_col = Gtk.TreeViewColumn("")
        renderer = Gtk.CellRendererPixbuf()
        icon_col.pack_start(renderer, False)
        icon_col.add_attribute(renderer, "pixbuf", A_ICON)
        icon_col.set_fixed_width(40)
        icon_col.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        tree.append_column(icon_col)

        installed_col = self._text_column(
            tree, "Installed", A_INSTALLED, A_INSTALLED_TS, min_width=120)
        self._text_column(tree, "Updated", A_UPDATED, A_UPDATED_TS,
                          min_width=115)
        self._text_column(tree, "Name", A_NAME, A_NAME, expand=True)
        self._text_column(tree, "Size (MB)", A_SIZE, A_SIZE_BYTES,
                          min_width=105, align=1.0)
        self._text_column(tree, "Source", A_SOURCE, A_SOURCE, min_width=90)
        self._text_column(tree, "ID", A_ID, A_ID, expand=True)
        self._mark_sort_column(tree, installed_col, Gtk.SortType.DESCENDING)

        tree.get_selection().connect("changed", lambda *_: self._update_buttons())
        tree.connect("row-activated", lambda *_: self.launch_selected_app())
        tree.set_fixed_height_mode(True)  # after all columns inserted
        return tree, store, apps_filter

    def _make_packages_page(self):
        store = Gtk.ListStore(str, int, str, int, str, str, str, str,
                              str, int, str)
        store.set_sort_column_id(P_INSTALLED_TS, Gtk.SortType.DESCENDING)
        pkgs_filter = Gtk.TreeModelFilter(child_model=store)
        query_holder = self._query_holder

        def pkg_visible(model, tree_iter, _data):
            query = query_holder[0]
            return not query or query in model[tree_iter][P_SEARCH]

        pkgs_filter.set_visible_func(pkg_visible, None)

        tree = Gtk.TreeView.new_with_model(pkgs_filter)
        tree.set_search_column(P_NAME)

        installed_col = self._text_column(
            tree, "Installed", P_INSTALLED, P_INSTALLED_TS, min_width=120)
        self._text_column(tree, "Updated", P_UPDATED, P_UPDATED_TS,
                          min_width=115)
        self._text_column(tree, "Package", P_NAME, P_NAME, expand=True)
        self._text_column(tree, "Size (MB)", P_SIZE, P_SIZE_BYTES,
                          min_width=105, align=1.0)
        self._text_column(tree, "Version", P_VERSION, P_VERSION, expand=True)
        self._text_column(tree, "Architecture", P_ARCH, P_ARCH, min_width=100)
        self._text_column(tree, "Source", P_SOURCE, P_SOURCE, min_width=80)
        self._mark_sort_column(tree, installed_col, Gtk.SortType.DESCENDING)

        tree.get_selection().connect("changed", lambda *_: self._update_buttons())
        tree.connect("row-activated", lambda *_: self._show_selected_details())
        tree.set_fixed_height_mode(True)  # after all columns inserted
        return tree, store, pkgs_filter

    # -- data -----------------------------------------------------------

    def reload(self, which: str = "both") -> None:
        """(Re)collect in a worker thread, newest first, apply search.

        ``which`` is "both", "apps" or "pkgs". Collection used to run
        synchronously here (~0.5s of subprocesses/file I/O on the UI
        thread, including before the window was even shown); it now
        runs in a daemon thread and applies via GLib.idle_add, like
        the uninstall progress dialog. The Packages tab is loaded
        lazily on first visit (see _on_page_switched). A reload
        requested while one is running is queued via _pending_which
        and starts when the current one applies, so collectors never
        run concurrently. No Python-side sort is needed afterwards:
        _populate() fills stores whose sort column is already
        Installed/Descending, so Gtk orders the rows (tie order
        within an equal timestamp may differ from the CLI's).
        """
        self._cancel_pending_search()
        self._query = self.search_entry.get_text().strip().lower()
        self._query_holder[0] = self._query
        if self._loading:
            self._queue_pending(which)
            return
        self._start_load(which)

    def _queue_pending(self, which: str) -> None:
        """Remember a load requested mid-load (strongest scope wins)."""
        if self._pending_which is None:
            self._pending_which = which
        elif self._pending_which != which:
            self._pending_which = "both"

    def _start_load(self, which: str) -> None:
        self._loading = True
        self._loading_which = which
        # Dates/sizes may have changed on disk since the last collect.
        _parse_dpkg_log.cache_clear()
        _dpkg_installed_rows.cache_clear()
        _dpkg_list_mtimes.cache_clear()
        self.status_label.set_text("Loading…")
        threading.Thread(target=self._load_worker, args=(which,),
                         daemon=True).start()

    def _load_worker(self, which: str) -> None:
        apps = pkgs = None
        error = None
        try:
            if which in ("both", "apps"):
                apps = collect_apps()
            if which in ("both", "pkgs"):
                pkgs = collect_packages()
        except Exception as exc:  # surfaced via _apply_load, never raised
            error = f"{type(exc).__name__}: {exc}"
        GLib.idle_add(self._apply_load, which, apps, pkgs, error)

    def _apply_load(self, which, apps, pkgs, error) -> bool:
        self._loading = False
        self._loading_which = None
        if error is not None:
            self.status_label.set_text("Load failed — see dialog.")
            self._error("Could not load installed software", error)
        else:
            if apps is not None:
                self._apps = apps
                self._apps_by_key = {(a.app_id, a.path): a for a in apps}
            if pkgs is not None:
                self._packages = pkgs
                self._packages_loaded = True
                self._packages_by_key = {
                    (p.name, p.version, p.arch): p for p in pkgs}
                manager = (PACKAGE_MANAGERS.get(pkgs[0].source, "Packages")
                           if pkgs else "Packages")
                self.notebook.set_tab_label_text(
                    self.pkgs_page, f"{manager} Packages")
            self._populate(which)
            self._reset_sort(which)
            self._update_status()
            self._update_buttons()
        if self._pending_which is not None:
            pending, self._pending_which = self._pending_which, None
            self._start_load(pending)
        return False  # one-shot idle callback

    def _reset_sort(self, which: str) -> None:
        if which in ("both", "apps"):
            self.apps_store.set_sort_column_id(
                A_INSTALLED_TS, Gtk.SortType.DESCENDING)
            self._mark_sort_by_id(self.apps_tree, A_INSTALLED_TS,
                                  Gtk.SortType.DESCENDING)
        if which in ("both", "pkgs"):
            self.pkgs_store.set_sort_column_id(
                P_INSTALLED_TS, Gtk.SortType.DESCENDING)
            self._mark_sort_by_id(self.pkgs_tree, P_INSTALLED_TS,
                                  Gtk.SortType.DESCENDING)

    def _update_status(self) -> None:
        if self._packages_loaded:
            manager = (PACKAGE_MANAGERS.get(self._packages[0].source,
                                            "Packages")
                       if self._packages else "Packages")
            self.status_label.set_text(
                f"{len(self._apps)} applications · {len(self._packages)} "
                f"{manager.lower()} packages · click a column to sort · "
                f"≤Installed = installed before records begin)")
        else:
            self.status_label.set_text(
                f"{len(self._apps)} applications · click a column "
                f"to sort · ≤Installed = installed before records begin")

    def _populate(self, which: str = "both") -> None:
        """(Re)load the given tab(s)' stores with every entry, then refilter.

        Row building happens only here (reload). Searching just
        refilters these rows via the filter models, matching against
        each row's pre-lowercased hidden search-key column.
        """
        if which in ("both", "apps"):
            self.apps_store.clear()
            for app in self._apps:
                self.apps_store.append([
                    self._icon_pixbuf(app.icon),
                    _fmt_date(app.install_date, app.install_approx),
                    int(app._install_dt.timestamp()) if app._install_dt else 0,
                    _fmt_date(app.update_date),
                    int(app._dt.timestamp()) if app._dt else 0,
                    app.name,
                    app.source,
                    app.app_id,
                    app.path,
                    _fmt_size(app.size_bytes),
                    app.size_bytes if app.size_bytes is not None else -1,
                    f"{app.name} {app.app_id}".lower(),
                ])

        if which in ("both", "pkgs"):
            packages = self._packages
            manager = (PACKAGE_MANAGERS.get(self._packages[0].source, "Packages")
                       if self._packages else "Packages")
            self.pkgs_store.clear()
            for pkg in packages:
                self.pkgs_store.append([
                    _fmt_date(pkg.install_date, pkg.install_approx),
                    int(pkg._install_dt.timestamp()) if pkg._install_dt else 0,
                    _fmt_date(pkg.update_date),
                    int(pkg._dt.timestamp()) if pkg._dt else 0,
                    pkg.name,
                    pkg.version,
                    pkg.arch,
                    manager,
                    _fmt_size(pkg.size_bytes),
                    pkg.size_bytes if pkg.size_bytes is not None else -1,
                    f"{pkg.name} {pkg.version}".lower(),
                ])

        if which in ("both", "apps"):
            self.apps_filter.refilter()
        if which in ("both", "pkgs"):
            self.pkgs_filter.refilter()

    def _icon_pixbuf(self, icon_name: str) -> GdkPixbuf.Pixbuf | None:
        if icon_name in self._icon_cache:
            return self._icon_cache[icon_name]
        pixbuf = None
        theme = Gtk.IconTheme.get_default()
        try:
            if icon_name.startswith("/") and Path(icon_name).is_file():
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(icon_name, 24, 24)
            elif icon_name:
                pixbuf = theme.load_icon(icon_name, 24, 0)
        except GLib.Error:
            pixbuf = None
        if pixbuf is None:
            try:
                pixbuf = theme.load_icon("application-x-executable", 24, 0)
            except GLib.Error:
                pixbuf = None
        self._icon_cache[icon_name] = pixbuf
        return pixbuf

    # -- filtering / buttons --------------------------------------------

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        # Debounce: coalesce a burst of keystrokes into a single
        # refilter shortly after typing pauses, instead of refiltering
        # on every character.
        self._cancel_pending_search()
        self._search_timeout_id = GLib.timeout_add(150, self._apply_search)

    def _cancel_pending_search(self) -> None:
        if self._search_timeout_id:
            GLib.source_remove(self._search_timeout_id)
            self._search_timeout_id = 0

    def _apply_search(self) -> bool:
        self._search_timeout_id = 0
        self._query = self.search_entry.get_text().strip().lower()
        self._query_holder[0] = self._query
        # Refilter only the visible tab; the other tab refilters when
        # it becomes visible (see _on_page_switched).
        if self._current_page == 0:
            self.apps_filter.refilter()
        elif self._packages_loaded:
            self.pkgs_filter.refilter()
        self._update_buttons()
        return False  # one-shot timeout

    def _on_page_switched(self, _notebook, _page, page_num) -> None:
        # NOTE: "switch-page" fires before get_current_page() reflects
        # the new page, so pass the signal's page number explicitly --
        # reading the notebook here would use the stale page.
        if getattr(self, "launch_btn", None) is None:
            return  # layout still being built
        self._current_page = page_num
        if page_num == 0:
            self.apps_filter.refilter()
        elif not self._packages_loaded:
            # First visit: collect packages in the background.
            if self._loading:
                if self._loading_which == "apps":
                    self._queue_pending("pkgs")
                # "both"/"pkgs" already in flight covers this visit.
            else:
                self.reload("pkgs")
        else:
            self.pkgs_filter.refilter()
        self._update_buttons(on_apps=(page_num == 0))

    @staticmethod
    def _selected_iter(tree: Gtk.TreeView):
        """(model, iter) of the selection, or None -- without copying
        the whole row (this runs inside _update_buttons, i.e. on
        every selection change)."""
        model, tree_iter = tree.get_selection().get_selected()
        return (model, tree_iter) if tree_iter is not None else None

    @staticmethod
    def _selected_row(tree: Gtk.TreeView):
        selected = AppListWindow._selected_iter(tree)
        if selected is None:
            return None
        model, tree_iter = selected
        return list(model[tree_iter])

    def _selected_app(self) -> AppEntry | None:
        """The full AppEntry for the selected Applications row (if any)."""
        selected = self._selected_iter(self.apps_tree)
        if selected is None:
            return None
        model, tree_iter = selected
        app_id = model.get_value(tree_iter, A_ID)
        path = model.get_value(tree_iter, A_PATH)
        entry = self._apps_by_key.get((app_id, path))
        if entry is not None:
            return entry
        # Fallback (e.g. row not from the current collection): a bare
        # entry without owner/scope data -- uninstall will refuse it.
        return AppEntry(name=model.get_value(tree_iter, A_NAME),
                        app_id=app_id,
                        date=model.get_value(tree_iter, A_UPDATED),
                        source=model.get_value(tree_iter, A_SOURCE),
                        path=path)

    def _selected_package(self) -> PackageEntry | None:
        """The full PackageEntry for the selected Packages row (if any)."""
        selected = self._selected_iter(self.pkgs_tree)
        if selected is None:
            return None
        model, tree_iter = selected
        key = (model.get_value(tree_iter, P_NAME),
               model.get_value(tree_iter, P_VERSION),
               model.get_value(tree_iter, P_ARCH))
        entry = self._packages_by_key.get(key)
        if entry is not None:
            return entry
        return PackageEntry(name=key[0], version=key[1], arch=key[2],
                            date=model.get_value(tree_iter, P_UPDATED),
                            source=model.get_value(
                                tree_iter, P_SOURCE).lower())

    def _uninstall_context(self, on_apps: bool | None = None):
        """(entry, is_app, default_action, error) for the current selection.

        ``default_action`` is built with default options purely to
        validate support (and the Essential-package refusal) with the
        real options applied later, after confirmation. Exactly one
        of ``default_action``/``error`` is set when an entry is
        selected; both are None when nothing is selected.
        """
        if on_apps is None:
            on_apps = self.notebook.get_current_page() == 0
        entry = self._selected_app() if on_apps else self._selected_package()
        if entry is None:
            return None, on_apps, None, None
        builder = build_app_uninstall_action if on_apps \
            else build_package_uninstall_action
        try:
            return entry, on_apps, builder(entry), None
        except (UnsupportedUninstallError, EssentialPackageError) as exc:
            return entry, on_apps, None, str(exc)

    def _update_buttons(self, on_apps: bool | None = None) -> None:
        if getattr(self, "launch_btn", None) is None:
            return  # switch-page can fire while the layout is being built
        if on_apps is None:
            on_apps = self.notebook.get_current_page() == 0
        self.launch_btn.set_sensitive(
            on_apps and self._selected_iter(self.apps_tree) is not None)
        self.details_btn.set_sensitive(
            not on_apps and self._selected_iter(self.pkgs_tree) is not None)
        if getattr(self, "uninstall_btn", None) is None:
            return
        # Cheap eligibility only (see _uninstall_eligibility): no
        # command building and no subprocess on this hot path. The
        # full validation, Essential refusal included, happens when
        # the uninstall dialog is actually opened (_uninstall_context).
        entry = (self._selected_app() if on_apps
                 else self._selected_package())
        self.uninstall_btn.set_label(
            "Uninstall _App" if on_apps else "_Remove Package")
        if entry is None:
            self.uninstall_btn.set_sensitive(False)
            self.uninstall_btn.set_tooltip_text(
                "Uninstall the selected app" if on_apps
                else "Remove the selected package")
        else:
            eligible, tooltip = _uninstall_eligibility(entry, on_apps)
            self.uninstall_btn.set_sensitive(eligible)
            self.uninstall_btn.set_tooltip_text(tooltip)

    # -- actions ----------------------------------------------------------

    def launch_selected_app(self) -> None:
        row = self._selected_row(self.apps_tree)
        if not row or not row[A_PATH]:
            return
        # PyGObject raises TypeError (not a None return, and not
        # necessarily GLib.Error) when the constructor returns NULL
        # for a missing/invalid .desktop file.
        try:
            info = Gio.DesktopAppInfo.new_from_filename(row[A_PATH])
        except (GLib.Error, TypeError):
            info = None
        if info is None:
            self._error("Could not launch this app",
                        f"No desktop entry could be loaded from:\n{row[A_PATH]}")
            return
        try:
            info.launch([], None)
        except GLib.Error as exc:
            self._error("Could not launch this app", str(exc))

    def _show_selected_details(self) -> None:
        entry = self._selected_package()
        if entry is None:
            return
        # NOTE: PyGObject's Gtk.Dialog buttons= takes flat pairs, not a
        # list of tuples -- passing [("_Close", ...)] raises ValueError
        # ("Must pass an even number of arguments") and no dialog opens.
        dialog = Gtk.Dialog(title=f"{entry.name} — details", transient_for=self,
                            flags=0)
        dialog.add_button("_Close", Gtk.ResponseType.CLOSE)
        dialog.set_default_size(640, 420)
        text = Gtk.TextView()
        text.set_editable(False)
        text.set_monospace(True)
        # Fetch details off-thread: package_details() is a subprocess
        # (30s timeout) and used to block before the dialog appeared.
        # The result is applied only if the dialog is still open.
        text.get_buffer().set_text("Loading details…")
        scrolled = Gtk.ScrolledWindow()
        scrolled.add(text)
        dialog.get_content_area().pack_start(scrolled, True, True, 0)
        state = {"alive": True}
        dialog.connect("destroy", lambda *_: state.update(alive=False))

        def worker() -> None:
            details = package_details(entry)

            def apply() -> bool:
                if state["alive"]:
                    text.get_buffer().set_text(details)
                return False

            GLib.idle_add(apply)

        dialog.show_all()
        threading.Thread(target=worker, daemon=True).start()
        dialog.run()
        dialog.destroy()

    def _uninstall_selected(self) -> None:
        entry, is_app, action, error = self._uninstall_context()
        if entry is None:
            return
        if error or action is None:
            self._error("Cannot uninstall", error or "Nothing is selected.")
            return
        builder = build_app_uninstall_action if is_app \
            else build_package_uninstall_action
        if action.engine == "apt":
            # Fresh simulation for this dialog; the cache then makes
            # option toggles within it instant (see apt_removal_preview).
            _clear_apt_preview_cache()

        dialog = Gtk.Dialog(title=f"Uninstall {action.title}?",
                            transient_for=self, flags=Gtk.DialogFlags.MODAL)
        dialog.set_default_size(640, 540)
        dialog.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        uninstall_btn = dialog.add_button("_Uninstall", Gtk.ResponseType.ACCEPT)
        uninstall_btn.get_style_context().add_class("destructive-action")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        content = dialog.get_content_area()
        content.set_border_width(12)
        content.set_spacing(10)

        heading = Gtk.Label()
        heading.set_markup(
            "<big><b>Uninstall "
            f"{GLib.markup_escape_text(action.title)}</b></big>")
        heading.set_xalign(0.0)
        content.pack_start(heading, False, False, 0)

        summary = Gtk.Label(label=action.summary)
        summary.set_line_wrap(True)
        summary.set_xalign(0.0)
        content.pack_start(summary, False, False, 0)

        if action.warning:
            # Prominent standalone warning (not buried in the summary
            # text above), placed before the options so it is read
            # before any choice is made.
            override_warning = Gtk.Label()
            override_warning.set_markup(
                "<b>Warning: "
                f"{GLib.markup_escape_text(action.warning)}</b>")
            override_warning.set_line_wrap(True)
            override_warning.set_xalign(0.0)
            content.pack_start(override_warning, False, False, 0)

        options_label = Gtk.Label()
        options_label.set_markup("<b>Options</b>")
        options_label.set_xalign(0.0)
        content.pack_start(options_label, False, False, 0)

        options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.pack_start(options, False, False, 0)

        remove_radio = purge_radio = auto_check = None
        data_check = unused_check = None
        toggles = []
        if action.engine == "apt":
            remove_radio = Gtk.RadioButton.new_with_label(
                None, "Remove package (keep configuration files)")
            remove_radio.set_active(True)
            purge_radio = Gtk.RadioButton.new_with_label_from_widget(
                remove_radio,
                "Purge package (also delete configuration files)")
            auto_check = Gtk.CheckButton(
                label="Also remove unused dependencies")
            for widget in (remove_radio, purge_radio, auto_check):
                options.pack_start(widget, False, False, 0)
            toggles = [remove_radio, purge_radio, auto_check]
        else:  # flatpak
            data_check = Gtk.CheckButton(label="Also delete app data")
            unused_check = Gtk.CheckButton(
                label="Also remove unused Flatpak runtimes")
            for widget in (data_check, unused_check):
                options.pack_start(widget, False, False, 0)
            toggles = [data_check, unused_check]

        warning = Gtk.Label()
        warning.set_markup("<b>This cannot be undone.</b>")
        warning.set_xalign(0.0)
        content.pack_start(warning, False, False, 0)

        preview_label = consequence_label = None
        if action.engine == "apt":
            preview_label = Gtk.Label(label="Running apt simulation…")
            preview_label.set_line_wrap(True)
            preview_label.set_xalign(0.0)
            preview_label.set_selectable(True)
            preview_scroll = Gtk.ScrolledWindow()
            preview_scroll.set_policy(Gtk.PolicyType.AUTOMATIC,
                                      Gtk.PolicyType.AUTOMATIC)
            preview_scroll.set_min_content_height(90)
            preview_scroll.add(preview_label)
            content.pack_start(preview_scroll, True, True, 0)
        else:
            consequence_label = Gtk.Label(label="")
            consequence_label.set_line_wrap(True)
            consequence_label.set_xalign(0.0)
            content.pack_start(consequence_label, False, False, 0)

        # apt previews are expensive (apt-get -s runs the full solver),
        # so they must never run synchronously in a toggled handler:
        # radio groups fire toggled twice per click, which used to
        # freeze the dialog for seconds (10s+ for large packages).
        # Instead: cache hits apply instantly, misses show "Running…"
        # and compute in a worker thread after a short debounce that
        # coalesces bursts of toggles into a single simulation.
        preview_job = {"id": 0, "source": 0}

        def _cancel_preview_job() -> None:
            preview_job["id"] += 1
            if preview_job["source"]:
                GLib.source_remove(preview_job["source"])
                preview_job["source"] = 0

        def refresh_consequences(*_args) -> None:
            if action.engine != "apt":
                lines = ["App data will be deleted."
                         if data_check.get_active()
                         else "App data will be kept."]
                if unused_check.get_active():
                    lines.append(
                        "Unused Flatpak runtimes will also be removed.")
                consequence_label.set_text("\n".join(lines))
                return
            _cancel_preview_job()
            job = preview_job["id"]
            cached = _apt_preview_cache_get(
                action.targets, bool(auto_check.get_active()))
            if cached is not None:
                preview_label.set_text(cached)
                return
            preview_label.set_text("Running apt simulation…")

            def run_preview() -> bool:
                preview_job["source"] = 0
                latest_auto = bool(auto_check.get_active())
                targets = action.targets

                def worker() -> None:
                    text = apt_removal_preview(targets,
                                               auto_remove=latest_auto)

                    def apply() -> bool:
                        if job == preview_job["id"]:
                            preview_label.set_text(text)
                        return False

                    GLib.idle_add(apply)

                threading.Thread(target=worker, daemon=True).start()
                return False

            preview_job["source"] = GLib.timeout_add(250, run_preview)

        dialog.connect("destroy", lambda *_: _cancel_preview_job())
        for widget in toggles:
            widget.connect("toggled", refresh_consequences)
        refresh_consequences()

        dialog.show_all()
        response = dialog.run()
        options_state = {
            "purge": bool(purge_radio.get_active()) if purge_radio else False,
            "auto_remove": bool(auto_check.get_active()) if auto_check else False,
            "delete_data": bool(data_check.get_active()) if data_check else False,
            "remove_unused": bool(unused_check.get_active())
            if unused_check else False,
        }
        dialog.destroy()
        if response != Gtk.ResponseType.ACCEPT:
            return
        try:
            final_action = builder(entry, **options_state)
        except (UnsupportedUninstallError, EssentialPackageError) as exc:
            self._error("Cannot uninstall", str(exc))
            return
        self._run_uninstall_progress(final_action)

    def _run_uninstall_progress(self, action: UninstallAction) -> None:
        """Run ``action`` in a worker thread, streaming output to a dialog."""
        dialog = Gtk.Dialog(title=f"Uninstalling {action.title}…",
                            transient_for=self, flags=Gtk.DialogFlags.MODAL)
        dialog.set_deletable(False)  # cannot close mid-transaction
        dialog.set_default_size(720, 420)
        content = dialog.get_content_area()
        content.set_border_width(12)
        content.set_spacing(10)

        heading = Gtk.Label(label=f"Uninstalling {action.title}…")
        heading.set_line_wrap(True)
        heading.set_xalign(0.0)
        content.pack_start(heading, False, False, 0)
        if action.requires_auth:
            auth_note = Gtk.Label(
                label="Administrator authentication may appear.")
            auth_note.set_xalign(0.0)
            content.pack_start(auth_note, False, False, 0)

        text = Gtk.TextView()
        text.set_editable(False)
        text.set_monospace(True)
        text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        scrolled = Gtk.ScrolledWindow()
        scrolled.add(text)
        content.pack_start(scrolled, True, True, 0)
        dialog.show_all()

        output_lines: list[str] = []
        finished = False

        def append_line(line: str) -> bool:
            buffer = text.get_buffer()
            buffer.insert(buffer.get_end_iter(), line + "\n")
            text.scroll_to_iter(buffer.get_end_iter(), 0.0, False, 0.0, 0.0)
            return False

        def finish(return_code: int) -> bool:
            nonlocal finished
            if finished:
                return False
            finished = True
            dialog.destroy()
            if return_code == 0:
                _clear_apt_preview_cache()  # package database changed
                self.reload()
                self.status_label.set_text(f"Removed {action.title}.")
            else:
                tail = "\n".join(output_lines[-80:])
                self._error(
                    f"Uninstall failed (exit {return_code})",
                    tail or "The uninstall command produced no output.")
            return False

        def worker() -> None:
            def emit(line: str) -> None:
                output_lines.append(line)
                GLib.idle_add(append_line, line)

            try:
                return_code = _execute_uninstall(action, emit)
            except Exception as exc:  # surfaced in the dialog, never raised
                emit(f"Unexpected error: {exc}")
                return_code = 127
            GLib.idle_add(finish, return_code)

        threading.Thread(target=worker, daemon=True).start()

    def _error(self, title: str, message: str) -> None:
        dialog = Gtk.MessageDialog(self, Gtk.DialogFlags.MODAL,
                                   Gtk.MessageType.ERROR, Gtk.ButtonsType.OK, title)
        dialog.format_secondary_text(message)
        dialog.run()
        dialog.destroy()


def gui_main() -> int:
    """Run the GTK interface (the default when run with no arguments)."""
    if Gtk is None:
        print(f"Cannot start the GUI: {_GTK_IMPORT_ERROR}\n"
              "The GUI needs GTK 3 via PyGObject (package: python3-gi). "
              "For the command-line version, pass an option such as "
              "--packages or -n 10.", file=sys.stderr)
        return 1
    if Gdk.Display.get_default() is None:
        print("Cannot open the GUI: no display found "
              "(DISPLAY is not set). For the command-line version, "
              "pass an option such as --packages or -n 10.",
              file=sys.stderr)
        return 1
    window = AppListWindow()
    window.connect("destroy", Gtk.main_quit)
    window.show_all()
    Gtk.main()
    return 0


# ---------------------------------------------------------------------------
# Command-line interface
# ---------------------------------------------------------------------------

def parse_since(text: str) -> datetime:
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid date {text!r} (expected YYYY-MM-DD)")
    return datetime.combine(parsed, time.min, tzinfo=timezone.utc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="List installed applications sorted by install/update date.")
    parser.add_argument("--oldest", action="store_true",
                        help="oldest first (default: newest first)")
    parser.add_argument("--sort", choices=["installed", "updated"],
                        default="installed",
                        help="sort by the Installed date (default) or the "
                             "Updated date")
    parser.add_argument("--packages", action="store_true",
                        help="list every installed OS package instead of "
                             "user-visible applications")
    parser.add_argument("--source", choices=["system", "local", "flatpak", "snap"],
                        help="only show applications from this source "
                             "(default: all)")
    parser.add_argument("--search", metavar="TEXT",
                        help="only show entries whose name or id contains TEXT")
    parser.add_argument("--since", metavar="YYYY-MM-DD", type=parse_since,
                        help="only show entries updated on or after this date")
    parser.add_argument("--limit", "-n", metavar="N", type=int,
                        help="show at most N entries")
    parser.add_argument("--json", action="store_true",
                        help="output JSON instead of a table")
    parser.add_argument("--gui", action="store_true",
                        help="open the graphical interface instead of "
                             "printing to the terminal (the default with no arguments)")
    args = parser.parse_args(argv)

    if args.gui:
        return gui_main()

    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be >= 0")

    if args.packages:
        if args.source:
            parser.error("--source only applies to application mode")
        entries = collect_packages()
        if args.search:
            entries = filter_entries(entries, args.search)
    else:
        entries = collect_apps()
        if args.source:
            wanted = args.source.capitalize()
            entries = [e for e in entries if e.source == wanted]
        if args.search:
            entries = filter_entries(entries, args.search)

    if args.since is not None:
        entries = [e for e in entries if e._dt is not None and e._dt >= args.since]

    entries = sort_entries(entries, args.oldest, by=args.sort)
    if args.limit is not None:
        entries = entries[: args.limit]

    if args.json:
        print(json.dumps([e.to_dict() for e in entries], indent=2))
    elif not entries:
        print("No installed apps found.", file=sys.stderr)
        return 1
    elif args.packages:
        print_packages(entries)
        sys.stdout.flush()
        print(f"\n{len(entries)} package(s). Installed = first recorded "
              f"install, Updated = last install/upgrade (from dpkg.log; "
              f"≤ = installed before retained logs begin).",
              file=sys.stderr)
    else:
        print_apps(entries)
        sys.stdout.flush()
        print(f"\n{len(entries)} app(s). Installed = first recorded "
              f"install, Updated = last install/upgrade (from dpkg.log / "
              f"flatpak history where available; ≤ = before records "
              f"begin).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    # No arguments: open the GUI. Any argument: command-line mode.
    # Restore the default SIGPIPE disposition so piping the CLI to
    # e.g. `head` kills it silently (standard Unix filter behaviour)
    # instead of raising BrokenPipeError with a traceback.
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    except (AttributeError, ValueError, OSError):
        pass
    try:
        raise SystemExit(gui_main() if len(sys.argv) == 1 else main())
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        raise SystemExit(1)
