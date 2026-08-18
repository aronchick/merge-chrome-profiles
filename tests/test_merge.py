from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from merge_chrome_profiles.merge import MergeOptions, merge_profiles


class MergeChromeProfilesTests(unittest.TestCase):
    def test_bookmarks_merge_deduplicates_within_a_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "Profile 1"
            target = root / "Default"
            source.mkdir()
            target.mkdir()

            write_bookmarks(
                source / "Bookmarks",
                {
                    "roots": {
                        "bookmark_bar": folder(
                            "Bookmarks bar",
                            [
                                folder(
                                    "Work",
                                    [
                                        url("OpenAI", "https://openai.com"),
                                        url("Docs", "https://docs.example.com"),
                                    ],
                                )
                            ],
                        )
                    }
                },
            )
            write_bookmarks(
                target / "Bookmarks",
                {
                    "roots": {
                        "bookmark_bar": folder(
                            "Bookmarks bar",
                            [
                                folder(
                                    "Work",
                                    [
                                        url("Docs", "https://docs.example.com"),
                                        url("Search", "https://google.com"),
                                    ],
                                )
                            ],
                        )
                    }
                },
            )

            report = merge_profiles([source], target, ["bookmarks"], MergeOptions())
            merged = json.loads((target / "Bookmarks").read_text(encoding="utf-8"))
            children = merged["roots"]["bookmark_bar"]["children"][0]["children"]
            labels = {(child["name"], child["url"]) for child in children}

            self.assertEqual(
                labels,
                {
                    ("Docs", "https://docs.example.com"),
                    ("OpenAI", "https://openai.com"),
                    ("Search", "https://google.com"),
                },
            )
            self.assertEqual(report.results["bookmarks"].added, 1)
            self.assertEqual(report.results["bookmarks"].skipped, 1)

    def test_history_merge_preserves_existing_visits_and_adds_new_ones(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "Profile 1"
            target = root / "Default"
            source.mkdir()
            target.mkdir()

            create_history_db(
                target / "History",
                urls=[
                    (1, "https://example.com", "Example", 1, 1, 100, 0),
                ],
                visits=[
                    (1, 1, 100, 0, 1, 0, 0),
                ],
            )
            create_history_db(
                source / "History",
                urls=[
                    (1, "https://example.com", "Example", 2, 1, 200, 0),
                    (2, "https://openai.com", "OpenAI", 1, 1, 300, 0),
                ],
                visits=[
                    (1, 1, 100, 0, 1, 0, 0),
                    (2, 1, 200, 1, 1, 0, 0),
                    (3, 2, 300, 0, 1, 0, 0),
                ],
            )

            report = merge_profiles([source], target, ["history"], MergeOptions())

            with sqlite3.connect(target / "History") as connection:
                urls = {
                    row[0]: row[1:]
                    for row in connection.execute(
                        "SELECT url, title, visit_count, typed_count, last_visit_time, hidden FROM urls"
                    )
                }
                visits = list(
                    connection.execute(
                        "SELECT urls.url, visits.visit_time, visits.transition "
                        "FROM visits JOIN urls ON visits.url = urls.id ORDER BY visits.visit_time"
                    )
                )

            self.assertEqual(len(urls), 2)
            self.assertEqual(len(visits), 3)
            self.assertEqual(urls["https://example.com"][3], 200)
            self.assertEqual(urls["https://openai.com"][0], "OpenAI")
            self.assertEqual(report.results["history"].added, 2)
            self.assertEqual(report.results["history"].updated, 2)
            self.assertEqual(report.results["history"].skipped, 1)

    def test_cookie_merge_prefers_newer_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "Profile 1"
            target = root / "Default"
            source.mkdir()
            target.mkdir()

            create_cookie_db(
                target / "Cookies",
                rows=[
                    (
                        ".example.com",
                        "session",
                        "/",
                        "old",
                        b"",
                        10,
                        20,
                        30,
                        1,
                        443,
                    )
                ],
            )
            create_cookie_db(
                source / "Cookies",
                rows=[
                    (
                        ".example.com",
                        "session",
                        "/",
                        "new",
                        b"",
                        20,
                        30,
                        40,
                        1,
                        443,
                    ),
                    (
                        ".openai.com",
                        "user",
                        "/",
                        "abc",
                        b"",
                        1,
                        2,
                        3,
                        1,
                        443,
                    ),
                ],
            )

            report = merge_profiles([source], target, ["cookies"], MergeOptions())

            with sqlite3.connect(target / "Cookies") as connection:
                cookies = list(
                    connection.execute(
                        "SELECT host_key, name, path, value, creation_utc, last_access_utc, expires_utc "
                        "FROM cookies ORDER BY host_key"
                    )
                )

            self.assertEqual(len(cookies), 2)
            self.assertEqual(cookies[0][3], "new")
            self.assertEqual(cookies[1][3], "abc")
            self.assertEqual(report.results["cookies"].added, 1)
            self.assertEqual(report.results["cookies"].updated, 1)
            self.assertEqual(report.results["cookies"].skipped, 0)


def write_bookmarks(path: Path, payload: dict) -> None:
    document = {
        "checksum": "",
        "roots": {
            "bookmark_bar": folder("Bookmarks bar", []),
            "other": folder("Other bookmarks", []),
            "synced": folder("Mobile bookmarks", []),
        },
        "version": 1,
    }
    document["roots"].update(payload.get("roots", {}))
    path.write_text(json.dumps(document), encoding="utf-8")


def folder(name: str, children: list[dict]) -> dict:
    return {
        "children": children,
        "date_added": "1",
        "date_modified": "1",
        "guid": f"folder-{name}",
        "id": "1",
        "name": name,
        "type": "folder",
    }


def url(name: str, link: str) -> dict:
    return {
        "date_added": "1",
        "guid": f"url-{name}",
        "id": "1",
        "name": name,
        "type": "url",
        "url": link,
    }


def create_history_db(path: Path, urls: list[tuple], visits: list[tuple]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE urls (
                id INTEGER PRIMARY KEY,
                url LONGVARCHAR,
                title LONGVARCHAR,
                visit_count INTEGER DEFAULT 0,
                typed_count INTEGER DEFAULT 0,
                last_visit_time INTEGER DEFAULT 0,
                hidden INTEGER DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE visits (
                id INTEGER PRIMARY KEY,
                url INTEGER NOT NULL,
                visit_time INTEGER NOT NULL,
                from_visit INTEGER DEFAULT 0,
                transition INTEGER DEFAULT 0,
                segment_id INTEGER DEFAULT 0,
                visit_duration INTEGER DEFAULT 0
            )
            """
        )
        connection.executemany(
            "INSERT INTO urls (id, url, title, visit_count, typed_count, last_visit_time, hidden) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            urls,
        )
        connection.executemany(
            "INSERT INTO visits (id, url, visit_time, from_visit, transition, segment_id, visit_duration) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            visits,
        )


def create_cookie_db(path: Path, rows: list[tuple]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE cookies (
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                path TEXT NOT NULL,
                value TEXT NOT NULL,
                encrypted_value BLOB NOT NULL,
                creation_utc INTEGER NOT NULL,
                last_access_utc INTEGER NOT NULL,
                expires_utc INTEGER NOT NULL,
                source_scheme INTEGER NOT NULL,
                source_port INTEGER NOT NULL
            )
            """
        )
        connection.executemany(
            "INSERT INTO cookies "
            "(host_key, name, path, value, encrypted_value, creation_utc, last_access_utc, expires_utc, source_scheme, source_port) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


if __name__ == "__main__":
    unittest.main()
