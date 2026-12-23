"""Regression tests for install/update dates (dpkg log + Flatpak history).

Focus: a removal ends the current installation, so a later reinstall
reports the reinstall as the Installed date.

Run from the repository root:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import gzip
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app_gui  # noqa: E402


def naive(dt):
    return dt.replace(tzinfo=None) if dt is not None else None


class DpkgLogDatesTest(unittest.TestCase):
    def setUp(self):
        app_gui._parse_dpkg_log.cache_clear()
        app_gui._dpkg_list_mtimes.cache_clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.log_dir = Path(self._tmp.name) / "log"
        self.info_dir = Path(self._tmp.name) / "info"
        self.log_dir.mkdir()
        self.info_dir.mkdir()

    def tearDown(self):
        self._tmp.cleanup()
        app_gui._parse_dpkg_log.cache_clear()
        app_gui._dpkg_list_mtimes.cache_clear()

    def write_log(self, name: str, lines: list[str]) -> None:
        path = self.log_dir / name
        text = "\n".join(lines) + "\n"
        if name.endswith(".gz"):
            with gzip.open(path, "wt", encoding="utf-8") as fh:
                fh.write(text)
        else:
            path.write_text(text, encoding="utf-8")

    def dates(self, name: str = "foo", arch: str = "amd64"):
        log_map, earliest = app_gui._parse_dpkg_log(self.log_dir)
        inst, upd, approx = app_gui._package_dates(
            name, arch, self.info_dir, log_map, earliest,
            by_name=app_gui._index_by_name(log_map))
        return naive(inst), naive(upd), approx

    def test_install_then_upgrade(self):
        self.write_log("dpkg.log", [
            "2026-01-01 10:00:00 install foo:amd64 1.0 <none>",
            "2026-01-01 10:00:01 status installed foo:amd64 1.0",
            "2026-01-01 10:00:02 configure foo:amd64 1.0 <none>",
            "2026-02-01 12:00:00 upgrade foo:amd64 1.0 2.0",
            "2026-02-01 12:00:01 status installed foo:amd64 2.0",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 1, 1, 10, 0),
            datetime(2026, 2, 1, 12, 0),
            False,
        ))

    def test_remove_then_reinstall_resets_install_date(self):
        self.write_log("dpkg.log", [
            "2026-01-01 10:00:00 install foo:amd64 1.0 <none>",
            "2026-01-01 10:00:05 upgrade foo:amd64 1.0 1.1",
            "2026-01-02 10:00:00 remove foo:amd64 1.1 <none>",
            "2026-03-01 09:00:00 install foo:amd64 2.0 <none>",
            "2026-03-05 09:00:00 upgrade foo:amd64 2.0 2.1",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 3, 1, 9, 0),
            datetime(2026, 3, 5, 9, 0),
            False,
        ))

    def test_purge_then_reinstall_resets_install_date(self):
        self.write_log("dpkg.log", [
            "2026-01-01 10:00:00 install foo:amd64 1.0 <none>",
            "2026-01-02 10:00:00 remove foo:amd64 1.0 <none>",
            "2026-01-02 10:00:01 purge foo:amd64 1.0 <none>",
            "2026-03-01 09:00:00 install foo:amd64 2.0 <none>",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 3, 1, 9, 0),
            datetime(2026, 3, 1, 9, 0),
            False,
        ))

    def test_prelog_upgrade_only_is_still_upper_bound(self):
        self.write_log("dpkg.log", [
            "2026-02-01 12:00:00 upgrade foo:amd64 1.0 2.0",
            "2026-02-01 12:00:01 status installed foo:amd64 2.0",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 2, 1, 12, 0),
            datetime(2026, 2, 1, 12, 0),
            True,
        ))

    def test_prelog_package_removed_then_reinstalled_is_exact(self):
        self.write_log("dpkg.log", [
            "2026-01-01 08:00:00 upgrade foo:amd64 0.9 1.0",
            "2026-01-02 08:00:00 remove foo:amd64 1.0 <none>",
            "2026-02-01 08:00:00 install foo:amd64 1.1 <none>",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 2, 1, 8, 0),
            datetime(2026, 2, 1, 8, 0),
            False,
        ))

    def test_install_without_removal_keeps_first_install(self):
        # e.g. apt reinstall / unpack over the same package: no removal
        # line, so the original install date is kept.
        self.write_log("dpkg.log", [
            "2026-01-01 10:00:00 install foo:amd64 1.0 <none>",
            "2026-01-05 10:00:00 install foo:amd64 1.0 <none>",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 1, 1, 10, 0),
            datetime(2026, 1, 5, 10, 0),
            False,
        ))

    def test_rotation_across_files_is_chronological(self):
        # Older history in the rotated .gz, remove there; reinstall in
        # the current dpkg.log. Files must be read oldest first for the
        # remove to clear the old epoch before the new install.
        self.write_log("dpkg.log.1.gz", [
            "2026-01-01 10:00:00 install foo:amd64 1.0 <none>",
            "2026-01-02 10:00:00 remove foo:amd64 1.0 <none>",
        ])
        self.write_log("dpkg.log", [
            "2026-03-01 09:00:00 install foo:amd64 2.0 <none>",
            "2026-03-02 09:00:00 upgrade foo:amd64 2.0 2.1",
        ])
        self.assertEqual(self.dates(), (
            datetime(2026, 3, 1, 9, 0),
            datetime(2026, 3, 2, 9, 0),
            False,
        ))

    def test_arch_less_log_tokens_reset_too(self):
        # Old dpkg logs have no :arch suffix; the by-name fallback in
        # _package_dates must see the post-reinstall epoch.
        self.write_log("dpkg.log", [
            "2026-01-01 10:00:00 install foo 1.0",
            "2026-01-02 10:00:00 remove foo 1.0",
            "2026-01-03 10:00:00 install foo 2.0",
        ])
        self.assertEqual(self.dates("foo", "amd64"), (
            datetime(2026, 1, 3, 10, 0),
            datetime(2026, 1, 3, 10, 0),
            False,
        ))


def flatpak_row(stamp: str, change: str, ref: str, installation: str) -> str:
    return f"{stamp}\t{change}\t{ref}\t{installation}"


class FlatpakHistoryTest(unittest.TestCase):
    NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    APP_REF = "app/org.example.App/x86_64/stable"

    def parse(self, *rows: str, now: datetime | None = None):
        return app_gui._parse_flatpak_history_text(
            "\n".join(rows) + ("\n" if rows else ""), now or self.NOW)

    def test_install_then_update(self):
        got = self.parse(
            flatpak_row("Dec 19 23:41:17", "deploy install",
                        self.APP_REF, "system"),
            flatpak_row("Dec 20 10:00:00", "deploy update",
                        self.APP_REF, "system"),
        )
        self.assertEqual(got, {"org.example.App": (
            datetime(2026, 12, 19, 23, 41, 17, tzinfo=timezone.utc),
            datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
        )})

    def test_uninstall_then_reinstall_resets_first_deploy(self):
        # Real sequence from this machine's `flatpak history` for
        # it.mijorus.gearlever.
        ref = "app/it.mijorus.gearlever/x86_64/stable"
        got = self.parse(
            flatpak_row("Dec 19 23:43:12", "deploy install", ref, "system"),
            flatpak_row("Dec 19 23:51:37", "uninstall", ref, "system"),
            flatpak_row("Dec 19 23:51:46", "deploy install", ref, "system"),
            flatpak_row("Dec 20 08:00:00", "deploy update", ref, "system"),
        )
        self.assertEqual(got, {"it.mijorus.gearlever": (
            datetime(2026, 12, 19, 23, 51, 46, tzinfo=timezone.utc),
            datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
        )})

    def test_uninstall_only_is_not_listed(self):
        got = self.parse(
            flatpak_row("Dec 19 23:51:37", "uninstall",
                        self.APP_REF, "system"),
        )
        self.assertEqual(got, {})

    def test_runtime_refs_are_ignored(self):
        got = self.parse(
            flatpak_row("Dec 19 23:41:17", "deploy install",
                        "runtime/org.gnome.Platform/x86_64/50", "system"),
            flatpak_row("Dec 19 23:42:00", "deploy install",
                        self.APP_REF, "system"),
        )
        self.assertEqual(list(got), ["org.example.App"])

    def test_year_rollover_and_feb_29(self):
        # Dec 30 seen on Jan 2 belongs to the previous year.
        got = self.parse(
            flatpak_row("Dec 30 23:00:00", "deploy install",
                        self.APP_REF, "system"),
            flatpak_row("Jan  1 09:00:00", "deploy update",
                        self.APP_REF, "system"),
            now=datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(got, {"org.example.App": (
            datetime(2026, 12, 30, 23, 0, tzinfo=timezone.utc),
            datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc),
        )})
        # Feb 29 in a non-leap current year resolves to the latest leap
        # year not after "now".
        leap = self.parse(
            flatpak_row("Feb 29 10:00:00", "deploy install",
                        self.APP_REF, "system"),
            now=datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(leap["org.example.App"][0].date().isoformat(),
                         "2024-02-29")

    def test_history_is_per_installation_scope(self):
        system_out = flatpak_row(
            "Dec 18 10:00:00", "deploy install", self.APP_REF, "system") + "\n"
        user_out = flatpak_row(
            "Dec 20 11:00:00", "deploy install", self.APP_REF, "user") + "\n"
        captured_commands = []

        def fake_run(cmd, **_kwargs):
            captured_commands.append(cmd)
            result = mock.Mock()
            result.stdout = system_out if "--system" in cmd else user_out
            return result

        with mock.patch.object(app_gui.shutil, "which",
                               return_value="/usr/bin/flatpak"), \
                mock.patch.object(app_gui.subprocess, "run",
                                  side_effect=fake_run):
            history = app_gui._parse_flatpak_history()

        self.assertEqual(set(history), {"system", "user"})
        sys_dt = history["system"]["org.example.App"][0]
        usr_dt = history["user"]["org.example.App"][0]
        self.assertNotEqual(sys_dt, usr_dt)
        self.assertEqual((sys_dt.month, sys_dt.day, sys_dt.hour), (12, 18, 10))
        self.assertEqual((usr_dt.month, usr_dt.day, usr_dt.hour), (12, 20, 11))
        for cmd in captured_commands:
            self.assertIn("--columns=time,change,ref,installation", cmd)

    def test_missing_flatpak_returns_empty_scopes(self):
        with mock.patch.object(app_gui.shutil, "which", return_value=None):
            self.assertEqual(app_gui._parse_flatpak_history(),
                             {"system": {}, "user": {}})


class CollectAppsScopeTest(unittest.TestCase):
    """End-to-end: collect_apps uses the history of the app's own scope."""

    def test_flatpak_entry_uses_its_scope_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            system_dir = root / "var/lib/flatpak/exports/share/applications"
            user_dir = (home / ".local/share/flatpak/exports/share/applications")
            system_dir.mkdir(parents=True)
            user_dir.mkdir(parents=True)

            desktop = ("[Desktop Entry]\nType=Application\n"
                       "Name={name}\nExec=true\n")

            def put(directory: Path, app_id: str, name: str) -> None:
                (directory / f"{app_id}.desktop").write_text(
                    desktop.format(name=name), encoding="utf-8")

            put(system_dir, "org.example.SystemOnly", "System Only")
            # Same app ID in both scopes: the user export wins the
            # desktop-file precedence and must use the user history.
            put(system_dir, "org.example.Shared", "Shared System")
            put(user_dir, "org.example.Shared", "Shared User")

            history = {
                "system": {
                    "org.example.SystemOnly": (
                        datetime(2026, 1, 10, 10, 0, tzinfo=timezone.utc),
                        datetime(2026, 1, 11, 10, 0, tzinfo=timezone.utc),
                    ),
                    "org.example.Shared": (
                        datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc),
                        datetime(2026, 1, 2, 10, 0, tzinfo=timezone.utc),
                    ),
                },
                "user": {
                    "org.example.Shared": (
                        datetime(2026, 2, 20, 10, 0, tzinfo=timezone.utc),
                        datetime(2026, 2, 21, 10, 0, tzinfo=timezone.utc),
                    ),
                },
            }

            with mock.patch.object(app_gui.Path, "home", return_value=home), \
                    mock.patch.object(app_gui, "_parse_flatpak_history",
                                      return_value=history):
                entries = app_gui.collect_apps([system_dir, user_dir])

            by_id = {e.app_id: e for e in entries}
            self.assertEqual(set(by_id),
                             {"org.example.SystemOnly", "org.example.Shared"})

            only = by_id["org.example.SystemOnly"]
            self.assertEqual(only.source, "Flatpak")
            self.assertEqual(only.install_date, "2026-01-10")
            self.assertEqual(only.update_date, "2026-01-11")

            shared = by_id["org.example.Shared"]
            self.assertEqual(shared.source, "Flatpak")
            self.assertEqual(shared.path, str(user_dir
                                              / "org.example.Shared.desktop"))
            self.assertEqual(shared.install_date, "2026-02-20")
            self.assertEqual(shared.update_date, "2026-02-21")


if __name__ == "__main__":
    unittest.main()
