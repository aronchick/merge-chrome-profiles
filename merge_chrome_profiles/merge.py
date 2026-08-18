from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .utils import (
    backup_file,
    chrome_microseconds_now,
    chunked,
    connect_database,
    copy_sqlite_database,
    remove_sqlite_sidecars,
)

SUPPORTED_DATA_TYPES = ("bookmarks", "history", "cookies")

DATA_FILES = {
    "bookmarks": "Bookmarks",
    "history": "History",
    "cookies": "Cookies",
}

URL_COPY_COLUMNS = ("url", "title", "visit_count", "typed_count", "last_visit_time", "hidden")
VISIT_COPY_COLUMNS = (
    "url",
    "visit_time",
    "from_visit",
    "transition",
    "segment_id",
    "visit_duration",
    "incremented_omnibox_typed_score",
    "opener_visit",
)
COOKIE_KEY_CANDIDATES = (
    "host_key",
    "name",
    "path",
    "top_frame_site_key",
    "source_scheme",
    "source_port",
    "is_partitioned",
)
COOKIE_PREFERENCE_COLUMNS = (
    "last_update_utc",
    "last_access_utc",
    "creation_utc",
    "expires_utc",
)


@dataclass
class MergeStats:
    added: int = 0
    updated: int = 0
    skipped: int = 0

    def __iadd__(self, other: "MergeStats") -> "MergeStats":
        self.added += other.added
        self.updated += other.updated
        self.skipped += other.skipped
        return self

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated)


@dataclass
class MergeOptions:
    dry_run: bool = False
    backup: bool = True
    backup_dir: Path | None = None


@dataclass
class MergeReport:
    sources: list[Path]
    target: Path
    dry_run: bool
    results: dict[str, MergeStats] = field(default_factory=dict)

    def render(self) -> str:
        mode = "dry-run" if self.dry_run else "write"
        lines = [
            f"Mode: {mode}",
            f"Target: {self.target}",
            "Sources:",
        ]
        lines.extend(f"  - {source}" for source in self.sources)
        for data_type in SUPPORTED_DATA_TYPES:
            if data_type not in self.results:
                continue
            stats = self.results[data_type]
            lines.append(
                f"{data_type}: added={stats.added} updated={stats.updated} skipped={stats.skipped}"
            )
        return "\n".join(lines)


def merge_profiles(
    sources: Sequence[Path],
    target: Path,
    include: Iterable[str],
    options: MergeOptions,
) -> MergeReport:
    for source in sources:
        if not source.exists() or not source.is_dir():
            raise FileNotFoundError(f"Source profile directory does not exist: {source}")

    target.mkdir(parents=True, exist_ok=True)
    report = MergeReport(sources=list(sources), target=target, dry_run=options.dry_run)

    merger_map: dict[str, Callable[[Sequence[Path], Path, MergeOptions], MergeStats]] = {
        "bookmarks": merge_bookmarks,
        "history": merge_history,
        "cookies": merge_cookies,
    }
    for data_type in include:
        report.results[data_type] = merger_map[data_type](sources, target, options)
    return report


def merge_bookmarks(sources: Sequence[Path], target: Path, options: MergeOptions) -> MergeStats:
    stats = MergeStats()
    target_file = target / DATA_FILES["bookmarks"]
    source_files = [
        source / DATA_FILES["bookmarks"]
        for source in sources
        if (source / DATA_FILES["bookmarks"]).exists()
    ]

    if not source_files and not target_file.exists():
        return stats

    document = load_bookmarks(target_file) if target_file.exists() else default_bookmarks_document()
    id_state = BookmarkIdState.from_document(document)
    changed = False

    for source_file in source_files:
        source_document = load_bookmarks(source_file)
        for root_name, source_root in source_document.get("roots", {}).items():
            if not isinstance(source_root, dict):
                continue
            if source_root.get("type") != "folder":
                continue
            target_root = ensure_root(document, root_name, source_root, id_state)
            if merge_bookmark_folder(source_root, target_root, id_state, stats):
                changed = True

    if changed:
        document["checksum"] = ""
        if not options.dry_run:
            if target_file.exists() and options.backup:
                backup_file(target_file, options.backup_dir)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(json.dumps(document, indent=2, sort_keys=False), encoding="utf-8")
    return stats


def merge_history(sources: Sequence[Path], target: Path, options: MergeOptions) -> MergeStats:
    return merge_sqlite_dataset(
        sources=sources,
        target=target,
        options=options,
        data_type="history",
        counter=count_history_rows,
        merger=merge_history_database,
    )


def merge_cookies(sources: Sequence[Path], target: Path, options: MergeOptions) -> MergeStats:
    return merge_sqlite_dataset(
        sources=sources,
        target=target,
        options=options,
        data_type="cookies",
        counter=count_cookie_rows,
        merger=merge_cookies_database,
    )


def merge_sqlite_dataset(
    sources: Sequence[Path],
    target: Path,
    options: MergeOptions,
    data_type: str,
    counter: Callable[[Path], MergeStats],
    merger: Callable[[Path, Path], MergeStats],
) -> MergeStats:
    stats = MergeStats()
    file_name = DATA_FILES[data_type]
    target_file = target / file_name
    source_files = [source / file_name for source in sources if (source / file_name).exists()]

    if not source_files and not target_file.exists():
        return stats

    with tempfile.TemporaryDirectory(prefix=f"merge-{data_type}-") as temp_dir:
        working_file = Path(temp_dir) / file_name
        changed = False
        remaining_sources = source_files

        if target_file.exists():
            copy_sqlite_database(target_file, working_file)
        elif source_files:
            copy_sqlite_database(source_files[0], working_file)
            stats += counter(working_file)
            remaining_sources = source_files[1:]
            changed = True
        else:
            return stats

        for source_file in remaining_sources:
            delta = merger(working_file, source_file)
            stats += delta
            changed = changed or delta.changed

        if changed and not options.dry_run:
            if target_file.exists() and options.backup:
                backup_file(target_file, options.backup_dir)
            remove_sqlite_sidecars(target_file)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(working_file, target_file)

    return stats


def count_history_rows(database_path: Path) -> MergeStats:
    with connect_database(database_path) as connection:
        if not table_exists(connection, "urls") or not table_exists(connection, "visits"):
            return MergeStats()
        url_count = int(connection.execute("SELECT COUNT(*) FROM urls").fetchone()[0])
        visit_count = int(connection.execute("SELECT COUNT(*) FROM visits").fetchone()[0])
    return MergeStats(added=visit_count, updated=url_count, skipped=0)


def count_cookie_rows(database_path: Path) -> MergeStats:
    with connect_database(database_path) as connection:
        if not table_exists(connection, "cookies"):
            return MergeStats()
        cookie_count = int(connection.execute("SELECT COUNT(*) FROM cookies").fetchone()[0])
    return MergeStats(added=cookie_count, updated=0, skipped=0)


def merge_history_database(working_file: Path, source_file: Path) -> MergeStats:
    stats = MergeStats()
    with connect_database(working_file) as target_connection, connect_database(source_file) as source_connection:
        if not all(
            table_exists(connection, table)
            for connection in (target_connection, source_connection)
            for table in ("urls", "visits")
        ):
            return stats

        target_url_columns = get_table_columns(target_connection, "urls")
        source_url_columns = get_table_columns(source_connection, "urls")
        target_visit_columns = get_table_columns(target_connection, "visits")
        source_visit_columns = get_table_columns(source_connection, "visits")

        if not {"id", "url"}.issubset(target_url_columns) or not {"id", "url"}.issubset(source_url_columns):
            return stats
        if not {"id", "url", "visit_time"}.issubset(target_visit_columns) or not {
            "id",
            "url",
            "visit_time",
        }.issubset(source_visit_columns):
            return stats

        target_connection.execute("BEGIN")
        target_urls = {
            row["url"]: dict(row)
            for row in target_connection.execute(
                "SELECT id, url, title, last_visit_time, hidden FROM urls"
            )
        }
        target_visits = load_target_visit_index(target_connection, target_visit_columns)
        impacted_url_ids: set[int] = set()

        insert_url_columns = [
            column
            for column in URL_COPY_COLUMNS
            if column in target_url_columns and column in source_url_columns
        ]
        if not insert_url_columns:
            target_connection.rollback()
            return stats

        insert_visit_columns = [
            column
            for column in VISIT_COPY_COLUMNS
            if column in target_visit_columns and column in source_visit_columns
        ]
        if "url" not in insert_visit_columns:
            insert_visit_columns.insert(0, "url")

        visit_id_map: dict[int, int] = {}
        target_cursor = target_connection.cursor()

        for source_row in source_connection.execute(
            f"SELECT {', '.join(insert_url_columns + ['id'])} FROM urls"
        ):
            source_url = source_row["url"]
            existing_row = target_urls.get(source_url)
            if existing_row is None:
                placeholders = ", ".join("?" for _ in insert_url_columns)
                target_cursor.execute(
                    f"INSERT INTO urls ({', '.join(insert_url_columns)}) VALUES ({placeholders})",
                    [source_row[column] for column in insert_url_columns],
                )
                target_url_id = int(target_cursor.lastrowid)
                target_urls[source_url] = {
                    "id": target_url_id,
                    "url": source_url,
                    "title": source_row["title"] if "title" in source_row.keys() else None,
                    "last_visit_time": source_row["last_visit_time"]
                    if "last_visit_time" in source_row.keys()
                    else None,
                    "hidden": source_row["hidden"] if "hidden" in source_row.keys() else None,
                }
                impacted_url_ids.add(target_url_id)
                stats.updated += 1
                continue

            updates: dict[str, Any] = {}
            source_title = source_row["title"] if "title" in source_row.keys() else None
            target_title = existing_row.get("title")
            if source_title and not target_title and "title" in target_url_columns:
                updates["title"] = source_title

            if "last_visit_time" in source_row.keys() and "last_visit_time" in target_url_columns:
                source_time = source_row["last_visit_time"] or 0
                target_time = existing_row.get("last_visit_time") or 0
                if source_time > target_time:
                    updates["last_visit_time"] = source_time

            if "hidden" in source_row.keys() and "hidden" in target_url_columns:
                source_hidden = source_row["hidden"]
                target_hidden = existing_row.get("hidden")
                if source_hidden is not None and (target_hidden is None or source_hidden < target_hidden):
                    updates["hidden"] = source_hidden

            if updates:
                assignments = ", ".join(f"{column} = ?" for column in updates)
                values = list(updates.values()) + [existing_row["id"]]
                target_cursor.execute(f"UPDATE urls SET {assignments} WHERE id = ?", values)
                existing_row.update(updates)
                stats.updated += 1

            impacted_url_ids.add(int(existing_row["id"]))

        source_visit_query = build_visit_query(source_visit_columns)
        for source_row in source_connection.execute(source_visit_query):
            url_value = source_row["url_value"]
            target_url = target_urls.get(url_value)
            if target_url is None:
                continue

            visit_key = (
                url_value,
                source_row["visit_time"],
                source_row["transition"] or 0,
            )
            existing_visit_id = target_visits.get(visit_key)
            if existing_visit_id is not None:
                visit_id_map[int(source_row["source_visit_id"])] = existing_visit_id
                stats.skipped += 1
                continue

            values = []
            for column in insert_visit_columns:
                if column == "url":
                    values.append(target_url["id"])
                    continue
                if column == "from_visit":
                    source_from_visit = source_row["from_visit"] if "from_visit" in source_row.keys() else 0
                    values.append(visit_id_map.get(int(source_from_visit or 0), 0))
                    continue
                values.append(source_row[column])

            placeholders = ", ".join("?" for _ in insert_visit_columns)
            target_cursor.execute(
                f"INSERT INTO visits ({', '.join(insert_visit_columns)}) VALUES ({placeholders})",
                values,
            )
            inserted_visit_id = int(target_cursor.lastrowid)
            source_visit_id = int(source_row["source_visit_id"])
            visit_id_map[source_visit_id] = inserted_visit_id
            target_visits[visit_key] = inserted_visit_id
            impacted_url_ids.add(int(target_url["id"]))
            stats.added += 1

        recompute_history_metrics(target_connection, impacted_url_ids, target_url_columns, target_visit_columns)
        target_connection.commit()

    return stats


def merge_cookies_database(working_file: Path, source_file: Path) -> MergeStats:
    stats = MergeStats()
    with connect_database(working_file) as target_connection, connect_database(source_file) as source_connection:
        if not all(
            table_exists(connection, "cookies")
            for connection in (target_connection, source_connection)
        ):
            return stats

        source_columns = get_table_columns(source_connection, "cookies")
        target_columns = get_table_columns(target_connection, "cookies")
        key_columns = [column for column in COOKIE_KEY_CANDIDATES if column in source_columns and column in target_columns]
        if not {"host_key", "name", "path"}.issubset(key_columns):
            return stats

        common_columns = [column for column in source_columns if column in target_columns]
        if not common_columns:
            return stats

        ranking_columns = [column for column in COOKIE_PREFERENCE_COLUMNS if column in common_columns]
        target_rows = {}
        target_query_columns = key_columns + ranking_columns + [
            column
            for column in ("value", "encrypted_value")
            if column in common_columns and column not in ranking_columns
        ]
        select_sql = f"SELECT {', '.join(target_query_columns)} FROM cookies"
        for row in target_connection.execute(select_sql):
            target_rows[cookie_key(row, key_columns)] = dict(row)

        target_connection.execute("BEGIN")
        target_cursor = target_connection.cursor()
        insert_sql = build_insert_sql("cookies", common_columns)

        for source_row in source_connection.execute(f"SELECT {', '.join(common_columns)} FROM cookies"):
            key = cookie_key(source_row, key_columns)
            existing_row = target_rows.get(key)
            if existing_row is None:
                target_cursor.execute(insert_sql, [source_row[column] for column in common_columns])
                target_rows[key] = dict(source_row)
                stats.added += 1
                continue

            if cookie_is_preferred(source_row, existing_row):
                delete_sql = " AND ".join(f"{column} IS ?" for column in key_columns)
                target_cursor.execute(
                    f"DELETE FROM cookies WHERE {delete_sql}",
                    [source_row[column] for column in key_columns],
                )
                target_cursor.execute(insert_sql, [source_row[column] for column in common_columns])
                target_rows[key] = dict(source_row)
                stats.updated += 1
            else:
                stats.skipped += 1

        target_connection.commit()

    return stats


def build_insert_sql(table_name: str, columns: Sequence[str]) -> str:
    placeholders = ", ".join("?" for _ in columns)
    return f"INSERT INTO {table_name} ({', '.join(columns)}) VALUES ({placeholders})"


def load_bookmarks(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def default_bookmarks_document() -> dict[str, Any]:
    now = chrome_microseconds_now()
    return {
        "checksum": "",
        "roots": {
            "bookmark_bar": {
                "children": [],
                "date_added": now,
                "date_modified": now,
                "guid": str(uuid.uuid4()),
                "id": "1",
                "name": "Bookmarks bar",
                "type": "folder",
            },
            "other": {
                "children": [],
                "date_added": now,
                "date_modified": now,
                "guid": str(uuid.uuid4()),
                "id": "2",
                "name": "Other bookmarks",
                "type": "folder",
            },
            "synced": {
                "children": [],
                "date_added": now,
                "date_modified": now,
                "guid": str(uuid.uuid4()),
                "id": "3",
                "name": "Mobile bookmarks",
                "type": "folder",
            },
        },
        "version": 1,
    }


@dataclass
class BookmarkIdState:
    next_id: int

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> "BookmarkIdState":
        maximum_id = 0
        for root in document.get("roots", {}).values():
            if isinstance(root, dict):
                maximum_id = max(maximum_id, walk_max_bookmark_id(root))
        return cls(next_id=maximum_id + 1 if maximum_id else 1)

    def allocate(self) -> str:
        value = str(self.next_id)
        self.next_id += 1
        return value


def walk_max_bookmark_id(node: dict[str, Any]) -> int:
    maximum_id = int(node.get("id", 0) or 0)
    for child in node.get("children", []):
        if isinstance(child, dict):
            maximum_id = max(maximum_id, walk_max_bookmark_id(child))
    return maximum_id


def ensure_root(
    document: dict[str, Any],
    root_name: str,
    source_root: dict[str, Any],
    id_state: BookmarkIdState,
) -> dict[str, Any]:
    roots = document.setdefault("roots", {})
    existing = roots.get(root_name)
    if isinstance(existing, dict) and existing.get("type") == "folder":
        existing.setdefault("children", [])
        return existing

    now = chrome_microseconds_now()
    root = {
        "children": [],
        "date_added": source_root.get("date_added", now),
        "date_modified": source_root.get("date_modified", now),
        "guid": source_root.get("guid") or str(uuid.uuid4()),
        "id": source_root.get("id") or id_state.allocate(),
        "name": source_root.get("name", root_name),
        "type": "folder",
    }
    roots[root_name] = root
    return root


def merge_bookmark_folder(
    source_folder: dict[str, Any],
    target_folder: dict[str, Any],
    id_state: BookmarkIdState,
    stats: MergeStats,
) -> bool:
    changed = False
    target_children = target_folder.setdefault("children", [])
    folders_by_name = {
        child.get("name"): child
        for child in target_children
        if isinstance(child, dict) and child.get("type") == "folder"
    }
    bookmark_keys = {
        (child.get("name"), child.get("url"))
        for child in target_children
        if isinstance(child, dict) and child.get("type") == "url"
    }
    misc_keys = {
        (child.get("type"), child.get("name"), child.get("url"))
        for child in target_children
        if isinstance(child, dict) and child.get("type") not in {"folder", "url"}
    }

    for child in source_folder.get("children", []):
        if not isinstance(child, dict):
            continue
        child_type = child.get("type")
        if child_type == "folder":
            existing_folder = folders_by_name.get(child.get("name"))
            if existing_folder is None:
                cloned_child = clone_bookmark_node(child, id_state)
                target_children.append(cloned_child)
                folders_by_name[cloned_child.get("name")] = cloned_child
                stats.added += count_bookmark_nodes(cloned_child)
                changed = True
                continue
            if merge_bookmark_folder(child, existing_folder, id_state, stats):
                changed = True
            continue

        if child_type == "url":
            key = (child.get("name"), child.get("url"))
            if key in bookmark_keys:
                stats.skipped += 1
                continue
            target_children.append(clone_bookmark_node(child, id_state))
            bookmark_keys.add(key)
            stats.added += 1
            changed = True
            continue

        key = (child.get("type"), child.get("name"), child.get("url"))
        if key in misc_keys:
            stats.skipped += 1
            continue
        target_children.append(clone_bookmark_node(child, id_state))
        misc_keys.add(key)
        stats.added += 1
        changed = True

    if changed:
        target_folder["date_modified"] = chrome_microseconds_now()
    return changed


def count_bookmark_nodes(node: dict[str, Any]) -> int:
    count = 1
    for child in node.get("children", []):
        if isinstance(child, dict):
            count += count_bookmark_nodes(child)
    return count


def clone_bookmark_node(node: dict[str, Any], id_state: BookmarkIdState) -> dict[str, Any]:
    clone = {key: value for key, value in node.items() if key != "children"}
    clone["id"] = id_state.allocate()
    clone["guid"] = str(uuid.uuid4())
    if node.get("type") == "folder":
        clone["children"] = [clone_bookmark_node(child, id_state) for child in node.get("children", []) if isinstance(child, dict)]
        clone["date_modified"] = chrome_microseconds_now()
    return clone


def table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def get_table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        row["name"]
        for row in connection.execute(f"PRAGMA table_info({table_name})")
    }


def build_visit_query(visit_columns: set[str]) -> str:
    select_columns = [
        "visits.id AS source_visit_id",
        "urls.url AS url_value",
        "visits.visit_time AS visit_time",
    ]
    if "from_visit" in visit_columns:
        select_columns.append("visits.from_visit AS from_visit")
    else:
        select_columns.append("0 AS from_visit")

    if "transition" in visit_columns:
        select_columns.append("visits.transition AS transition")
    else:
        select_columns.append("0 AS transition")

    for column in VISIT_COPY_COLUMNS:
        if column in {"url", "visit_time", "from_visit", "transition"}:
            continue
        if column in visit_columns:
            select_columns.append(f"visits.{column} AS {column}")

    return (
        f"SELECT {', '.join(select_columns)} "
        "FROM visits JOIN urls ON visits.url = urls.id ORDER BY visits.id"
    )


def load_target_visit_index(
    connection: sqlite3.Connection,
    visit_columns: set[str],
) -> dict[tuple[str, int, int], int]:
    transition_sql = "visits.transition AS transition" if "transition" in visit_columns else "0 AS transition"
    query = (
        "SELECT visits.id AS visit_id, urls.url AS url_value, visits.visit_time AS visit_time, "
        f"{transition_sql} "
        "FROM visits JOIN urls ON visits.url = urls.id"
    )
    return {
        (row["url_value"], row["visit_time"], row["transition"] or 0): int(row["visit_id"])
        for row in connection.execute(query)
    }


def recompute_history_metrics(
    connection: sqlite3.Connection,
    impacted_url_ids: set[int],
    url_columns: set[str],
    visit_columns: set[str],
) -> None:
    if not impacted_url_ids:
        return

    needs_visit_count = "visit_count" in url_columns
    needs_typed_count = "typed_count" in url_columns
    needs_last_visit_time = "last_visit_time" in url_columns
    if not any((needs_visit_count, needs_typed_count, needs_last_visit_time)):
        return

    typed_count_sql = (
        "SUM(CASE WHEN (transition & 255) = 1 THEN 1 ELSE 0 END) AS typed_count"
        if needs_typed_count and "transition" in visit_columns
        else "0 AS typed_count"
    )

    for url_chunk in chunked(sorted(impacted_url_ids), 500):
        placeholders = ", ".join("?" for _ in url_chunk)
        query = (
            "SELECT url AS url_id, COUNT(*) AS visit_count, "
            f"{typed_count_sql}, MAX(visit_time) AS last_visit_time "
            f"FROM visits WHERE url IN ({placeholders}) GROUP BY url"
        )
        rows = {
            int(row["url_id"]): row
            for row in connection.execute(query, url_chunk)
        }

        for url_id in url_chunk:
            row = rows.get(url_id)
            if row is None:
                continue
            assignments = []
            values = []
            if needs_visit_count:
                assignments.append("visit_count = ?")
                values.append(int(row["visit_count"]))
            if needs_typed_count:
                assignments.append("typed_count = ?")
                values.append(int(row["typed_count"]))
            if needs_last_visit_time:
                assignments.append("last_visit_time = ?")
                values.append(int(row["last_visit_time"]))
            if not assignments:
                continue
            values.append(url_id)
            connection.execute(
                f"UPDATE urls SET {', '.join(assignments)} WHERE id = ?",
                values,
            )


def cookie_key(row: sqlite3.Row | dict[str, Any], key_columns: Sequence[str]) -> tuple[Any, ...]:
    return tuple(row[column] for column in key_columns)


def cookie_is_preferred(
    source_row: sqlite3.Row | dict[str, Any],
    target_row: sqlite3.Row | dict[str, Any],
) -> bool:
    source_rank = tuple(int(row_value(source_row, column) or 0) for column in COOKIE_PREFERENCE_COLUMNS)
    target_rank = tuple(int(row_value(target_row, column) or 0) for column in COOKIE_PREFERENCE_COLUMNS)
    if source_rank != target_rank:
        return source_rank > target_rank

    source_has_value = bool(row_value(source_row, "value")) or bool(
        row_value(source_row, "encrypted_value")
    )
    target_has_value = bool(row_value(target_row, "value")) or bool(
        row_value(target_row, "encrypted_value")
    )
    return source_has_value and not target_has_value


def row_value(row: sqlite3.Row | dict[str, Any], key: str) -> Any:
    if isinstance(row, sqlite3.Row):
        return row[key] if key in row.keys() else None
    return row.get(key)
