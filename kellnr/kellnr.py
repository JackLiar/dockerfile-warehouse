#!/usr/bin/env python3
"""Offline crates.io cache and private registry helper for Kellnr.

Subcommands:
  seed    warm the staging Kellnr cache from Cargo.lock files
  export  export a full or delta cache bundle as a .tar.gz
  import  merge a .tar.gz bundle into the intranet Kellnr
  check   verify a bundle without changing anything
  status  show container status and cache statistics

Only the crates.io cache of Kellnr is exported/imported:

  * tables: cratesio_crate, cratesio_index, cratesio_meta
  * files:  <data-dir>/cratesio/

Private crates, users, Cargo tokens, owners and <data-dir>/crates/ are left
untouched. Both Kellnr instances must run the same version.

Requires Python 3.7+.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

VERSION = "2.0.0"
DB_FILE = "db.sqlite"
CACHE_DIR = "cratesio"
MANIFEST_FILE = "manifest.json"
CACHE_TABLES = ("cratesio_crate", "cratesio_index", "cratesio_meta")
CACHE_DELETE_ORDER = ("cratesio_index", "cratesio_meta", "cratesio_crate")
ARCHIVE_FORMAT = 1

SCRIPT_DIR = Path(__file__).resolve().parent
INVOCATION_CWD = Path.cwd()

ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class KellnrError(Exception):
    """Expected user-facing error."""


def info(message: str) -> None:
    print(f"[kellnr] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[kellnr] WARNING: {message}", file=sys.stderr, flush=True)


def resolve_path(value, base: Path = SCRIPT_DIR) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def parse_env_file(path: Path) -> Dict[str, str]:
    """Parse a simple docker-compose style .env file without external deps."""
    values: Dict[str, str] = {}
    if not path.is_file():
        return values

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        if not ENV_KEY.match(key):
            continue

        value = value.strip()
        if value[:1] in ("'", '"'):
            quote = value[0]
            chars: List[str] = []
            escaped = False
            for char in value[1:]:
                if escaped:
                    chars.append(char)
                    escaped = False
                    continue
                if char == "\\" and quote == '"':
                    escaped = True
                    chars.append(char)
                    continue
                if char == quote:
                    break
                chars.append(char)
            value = "".join(chars)
        else:
            match = re.search(r"\s+#", value)
            if match:
                value = value[: match.start()].rstrip()

        values[key] = value

    return values


def setting(cli_value, key: str, default: str, env_values: Dict[str, str]) -> str:
    """Precedence: CLI > process env > .env > default."""
    if cli_value is not None:
        return str(cli_value)
    if key in os.environ:
        return os.environ[key]
    if key in env_values:
        return env_values[key]
    return default


def require_docker() -> None:
    if shutil.which("docker") is None:
        raise KellnrError("docker was not found in PATH")


def compose(
    args: List[str],
    compose_file: Path,
    env_file: Optional[Path],
    extra_env: Optional[Dict[str, str]] = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    if not compose_file.is_file():
        raise KellnrError(f"compose file not found: {compose_file}")

    command = ["docker-compose"]
    if env_file is not None and env_file.is_file():
        command.extend(["--env-file", str(env_file)])
    command.extend(["-f", str(compose_file), *args])

    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    try:
        result = subprocess.run(command, env=env, check=False)
    except FileNotFoundError as error:
        raise KellnrError("docker was not found in PATH") from error
    if check and result.returncode != 0:
        raise KellnrError(f"command failed ({result.returncode}): {' '.join(command)}")
    return result


@contextmanager
def stopped_service(
    enabled: bool,
    compose_file: Path,
    service: str,
    env_file: Optional[Path],
    extra_env: Dict[str, str],
):
    if not enabled:
        yield
        return

    info(f"stopping {service}")
    compose(["stop", "-t", "30", service], compose_file, env_file, extra_env)

    try:
        yield
    finally:
        info(f"starting {service}")
        try:
            compose(["start", service], compose_file, env_file, extra_env)
        except Exception as error:  # noqa: BLE001 - do not mask the original error
            warn(f"failed to start {service}: {error}")


def database(data_dir: Path) -> Path:
    return data_dir / DB_FILE


def connect(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise KellnrError(f"database not found: {path}")
    con = sqlite3.connect(str(path), isolation_level=None, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def backup_database(source: Path, destination: Path) -> None:
    """Create a consistent single-file SQLite backup, even with WAL enabled."""
    if not source.is_file():
        raise KellnrError(f"database not found: {source}")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(source), timeout=30)) as src:
        with closing(sqlite3.connect(str(destination))) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")


def latest_migration(con: sqlite3.Connection) -> Optional[str]:
    try:
        row = con.execute(
            "SELECT version FROM seaql_migrations ORDER BY version DESC LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError as error:
        raise KellnrError(f"not a Kellnr database: {error}") from error
    return row[0] if row else None


def table_info(con: sqlite3.Connection, table: str) -> List[Tuple]:
    try:
        return [tuple(row) for row in con.execute(f"PRAGMA table_info({table})")]
    except sqlite3.OperationalError as error:
        raise KellnrError(f"cannot inspect table {table}: {error}") from error


def table_columns(
    con: sqlite3.Connection, table: str, schema: Optional[str] = None
) -> List[str]:
    prefix = f"{schema}." if schema else ""
    rows = con.execute(f"PRAGMA {prefix}table_info({table})").fetchall()
    return [row[1] for row in rows]


def cache_tables(con: sqlite3.Connection) -> List[str]:
    return [
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name LIKE 'cratesio_%' ORDER BY name"
        )
    ]


def check_schema(staging_db: Path, target_db: Path) -> str:
    with closing(connect(staging_db)) as staging, closing(connect(target_db)) as target:
        staging_version = latest_migration(staging)
        target_version = latest_migration(target)
        if staging_version != target_version:
            raise KellnrError(
                "Kellnr schema version mismatch: "
                f"staging={staging_version!r}, target={target_version!r}. "
                "Upgrade both instances to the same Kellnr version first."
            )

        staging_tables = cache_tables(staging)
        target_tables = cache_tables(target)
        if staging_tables != target_tables:
            raise KellnrError(
                "crates.io cache tables differ: "
                f"staging={staging_tables}, target={target_tables}"
            )

        unsupported = sorted(set(staging_tables) - set(CACHE_TABLES))
        if unsupported:
            raise KellnrError(
                "unsupported crates.io cache tables "
                f"{unsupported}; update kellnr.py for this Kellnr version"
            )

        for table in CACHE_TABLES:
            if table_info(staging, table) != table_info(target, table):
                raise KellnrError(
                    f"table schema mismatch: {table}. "
                    "Both instances must run the same Kellnr version."
                )

    return staging_version or "unknown"


def parse_since(value: str) -> Tuple[str, float]:
    """Return (Kellnr DB timestamp in UTC, epoch seconds)."""
    raw = value.strip()
    if not raw:
        raise KellnrError("--since must not be empty")

    text = raw
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as error:
        raise KellnrError(
            f"invalid --since value: {value!r}; use ISO 8601, "
            "e.g. 2026-12-10 or '2026-12-10 08:00:00'"
        ) from error

    # Naive timestamps are interpreted in the local timezone, because file
    # mtimes are shown in local time. Use a trailing Z or +/-HH:MM for UTC.
    if parsed.tzinfo is None:
        parsed = parsed.astimezone(dt.timezone.utc)
    else:
        parsed = parsed.astimezone(dt.timezone.utc)

    return parsed.strftime("%Y-%m-%d %H:%M:%S"), parsed.timestamp()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checksum_sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def write_checksum(path: Path) -> str:
    digest = sha256_file(path)
    checksum_sidecar(path).write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    return digest


def verify_checksum(path: Path) -> Optional[str]:
    sidecar = checksum_sidecar(path)
    if not sidecar.is_file():
        return None

    try:
        expected = sidecar.read_text(encoding="utf-8").split()[0].strip().lower()
    except (OSError, IndexError) as error:
        raise KellnrError(f"cannot read checksum file {sidecar}: {error}") from error

    actual = sha256_file(path)
    if expected != actual:
        raise KellnrError(
            f"checksum mismatch for {path.name}: expected {expected}, got {actual}"
        )
    info(f"checksum OK: {path.name}")
    return actual


def copy_tree(source: Path, destination: Path) -> None:
    """Copy new or changed files. Old files are never deleted."""
    if not source.exists():
        info(f"{source} does not exist, skipping crate files")
        return

    destination.mkdir(parents=True, exist_ok=True)
    rsync = shutil.which("rsync")
    if rsync:
        info(f"copying {source}/ -> {destination}/")
        result = subprocess.run(
            [rsync, "-a", f"{source}/", f"{destination}/"],
            check=False,
        )
        if result.returncode != 0:
            raise KellnrError(f"rsync failed with exit code {result.returncode}")
        return

    info("rsync not found, copying crate files with python")
    for root, _dirs, files in os.walk(source):
        relative = Path(root).relative_to(source)
        target_dir = destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            src_file = Path(root) / name
            dst_file = target_dir / name
            try:
                if (
                    dst_file.exists()
                    and dst_file.stat().st_size == src_file.stat().st_size
                    and int(dst_file.stat().st_mtime) == int(src_file.stat().st_mtime)
                ):
                    continue
            except OSError:
                pass
            shutil.copy2(src_file, dst_file)


def copy_files_exact(files: List[Path], destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for source in files:
        shutil.copy2(source, destination / source.name)


def cache_counts(db: Path) -> Dict[str, int]:
    try:
        with closing(sqlite3.connect(str(db))) as con:
            return {
                table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in CACHE_TABLES
            }
    except sqlite3.Error as error:
        raise KellnrError(f"cannot read cache database {db}: {error}") from error


def bundle_counts(bundle_dir: Path) -> Dict[str, int]:
    counts = cache_counts(database(bundle_dir))
    crate_dir = bundle_dir / CACHE_DIR
    files = list(crate_dir.rglob("*.crate")) if crate_dir.is_dir() else []
    counts["files"] = len(files)
    return counts


def db_counts(db: Path) -> Dict[str, int]:
    if not db.is_file():
        return {}
    try:
        return cache_counts(db)
    except (sqlite3.Error, KellnrError):
        return {}


def cache_stats(data_dir: Path) -> Tuple[Dict[str, int], int, int]:
    counts = db_counts(database(data_dir))
    crate_dir = data_dir / CACHE_DIR
    files = list(crate_dir.rglob("*.crate")) if crate_dir.is_dir() else []
    total_size = sum(file.stat().st_size for file in files)
    return counts, len(files), total_size


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{num} B"


def print_stats(label: str, data_dir: Path) -> None:
    counts, files, total_size = cache_stats(data_dir)
    suffix = (
        f", cratesio_crate={counts.get('cratesio_crate', '?')}"
        f", cratesio_index={counts.get('cratesio_index', '?')}"
        if counts
        else ""
    )
    info(f"{label}: {files} crate files, {human_size(total_size)}{suffix}")


def index_file_map(con: sqlite3.Connection) -> Dict[str, str]:
    rows = con.execute(
        "SELECT i.name, i.vers, c.name "
        "FROM cratesio_index i JOIN cratesio_crate c ON c.id = i.crates_io_fk"
    ).fetchall()
    return {f"{index_name}-{version}.crate": crate_name for index_name, version, crate_name in rows}


def select_new_crates(
    data_dir: Path, since_epoch: float
) -> Tuple[List[str], List[Path], List[str]]:
    """Select crates whose .crate files were written at or after since_epoch."""
    crate_dir = data_dir / CACHE_DIR
    if not crate_dir.is_dir():
        return [], [], []

    with closing(connect(database(data_dir))) as con:
        mapping = index_file_map(con)

    selected: set = set()
    new_files: List[Path] = []
    unknown: List[str] = []

    for path in sorted(crate_dir.rglob("*.crate")):
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if modified < since_epoch:
            continue

        crate_name = mapping.get(path.name)
        if crate_name is None:
            unknown.append(path.name)
            continue

        selected.add(crate_name)
        new_files.append(path)

    return sorted(selected), new_files, unknown


def files_for_crates(data_dir: Path, crate_names: List[str]) -> List[Path]:
    crate_dir = data_dir / CACHE_DIR
    if not crate_dir.is_dir() or not crate_names:
        return []

    wanted = set(crate_names)
    with closing(connect(database(data_dir))) as con:
        rows = con.execute(
            "SELECT i.name, i.vers, c.name "
            "FROM cratesio_index i JOIN cratesio_crate c ON c.id = i.crates_io_fk"
        ).fetchall()

    filenames = {
        f"{index_name}-{version}.crate"
        for index_name, version, crate_name in rows
        if crate_name in wanted
    }
    return [
        path
        for path in sorted(crate_dir.rglob("*.crate"))
        if path.name in filenames
    ]


def build_bundle_db(
    source_db: Path, destination_db: Path, crate_names: Optional[List[str]]
) -> str:
    """Create a cache-only SQLite DB for a full or delta bundle."""
    source = sqlite3.connect(str(source_db), timeout=30)
    destination = sqlite3.connect(str(destination_db), isolation_level=None, timeout=30)
    destination.execute("PRAGMA busy_timeout=30000")

    try:
        schema_version = latest_migration(source)
        destination.execute("PRAGMA foreign_keys=OFF")
        destination.execute("ATTACH DATABASE ? AS src", (str(source_db),))

        try:
            destination.execute("BEGIN IMMEDIATE")

            for table in ("seaql_migrations", "cratesio_crate", "cratesio_index", "cratesio_meta"):
                row = source.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if not row or not row[0]:
                    raise KellnrError(f"table not found in source database: {table}")
                destination.execute(row[0])

            destination.execute(
                "INSERT INTO seaql_migrations SELECT * FROM src.seaql_migrations"
            )

            if crate_names is None:
                destination.execute(
                    "INSERT INTO cratesio_crate SELECT * FROM src.cratesio_crate"
                )
            else:
                destination.execute(
                    "CREATE TEMP TABLE selected(name TEXT PRIMARY KEY)"
                )
                destination.executemany(
                    "INSERT OR IGNORE INTO selected(name) VALUES (?)",
                    [(name,) for name in crate_names],
                )
                destination.execute(
                    "INSERT INTO cratesio_crate "
                    "SELECT * FROM src.cratesio_crate "
                    "WHERE name IN (SELECT name FROM selected)"
                )

            destination.execute(
                "INSERT INTO cratesio_index "
                "SELECT * FROM src.cratesio_index "
                "WHERE crates_io_fk IN (SELECT id FROM cratesio_crate)"
            )
            destination.execute(
                "INSERT INTO cratesio_meta "
                "SELECT * FROM src.cratesio_meta "
                "WHERE crates_io_fk IN (SELECT id FROM cratesio_crate)"
            )
            destination.execute("COMMIT")
        except Exception:
            try:
                destination.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise
        finally:
            destination.execute("DETACH DATABASE src")

        destination.execute("VACUUM")
    finally:
        destination.close()
        source.close()

    return schema_version or "unknown"


def create_archive(bundle_dir: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    if temporary.exists():
        temporary.unlink()

    try:
        with tarfile.open(temporary, "w:gz") as archive:
            archive.add(bundle_dir / MANIFEST_FILE, arcname=MANIFEST_FILE)
            archive.add(bundle_dir / DB_FILE, arcname=DB_FILE)
            archive.add(bundle_dir / CACHE_DIR, arcname=CACHE_DIR)
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()


def safe_extract(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()

    try:
        tar = tarfile.open(archive, "r:gz")
    except (OSError, tarfile.TarError) as error:
        raise KellnrError(f"cannot open archive {archive}: {error}") from error

    with tar:
        for member in tar:
            name = member.name
            if not name or name.startswith(("/", "\\")):
                raise KellnrError(f"unsafe path in archive: {name!r}")

            parts = Path(name).parts
            if any(part == ".." for part in parts):
                raise KellnrError(f"unsafe path in archive: {name!r}")

            target = (root / name).resolve()
            if str(target) != str(root) and not str(target).startswith(str(root) + os.sep):
                raise KellnrError(f"unsafe path in archive: {name!r}")

            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise KellnrError(f"cannot extract {name!r}")
                with closing(extracted) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
            else:
                raise KellnrError(f"unsupported tar member: {name!r}")


def load_manifest(bundle_dir: Path, required: bool) -> Dict:
    path = bundle_dir / MANIFEST_FILE
    if not path.is_file():
        if required:
            raise KellnrError(f"manifest not found in bundle: {path}")
        return {
            "format": ARCHIVE_FORMAT,
            "mode": "full",
            "selection": "all",
            "since": None,
            "kellnr_schema": "unknown",
            "counts": {},
        }

    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise KellnrError(f"cannot read manifest {path}: {error}") from error

    if manifest.get("format") != ARCHIVE_FORMAT:
        raise KellnrError(
            f"unsupported bundle format: {manifest.get('format')!r}"
        )
    if manifest.get("mode") not in ("full", "delta"):
        raise KellnrError(f"unsupported bundle mode: {manifest.get('mode')!r}")
    return manifest


def verify_manifest_counts(bundle_dir: Path, manifest: Dict) -> None:
    expected = manifest.get("counts") or {}
    if not expected:
        return

    actual = bundle_counts(bundle_dir)
    key_map = {
        "crates": "cratesio_crate",
        "versions": "cratesio_index",
        "meta": "cratesio_meta",
        "files": "files",
    }
    for key, actual_key in key_map.items():
        if key in expected and expected[key] != actual.get(actual_key):
            raise KellnrError(
                f"manifest count mismatch for {key}: "
                f"manifest={expected[key]}, actual={actual.get(actual_key)}"
            )


@contextmanager
def open_bundle(bundle_path: Path):
    if bundle_path.is_dir():
        bundle_db = database(bundle_path)
        if not bundle_db.is_file():
            raise KellnrError(f"bundle database not found: {bundle_db}")
        if not (bundle_path / CACHE_DIR).is_dir():
            raise KellnrError(f"bundle cache directory not found: {bundle_path / CACHE_DIR}")
        manifest = load_manifest(bundle_path, required=False)
        verify_manifest_counts(bundle_path, manifest)
        yield bundle_path, manifest
        return

    if not bundle_path.is_file():
        raise KellnrError(f"bundle not found: {bundle_path}")

    verify_checksum(bundle_path)

    with tempfile.TemporaryDirectory(prefix="kellnr-import-") as temporary:
        bundle_dir = Path(temporary)
        safe_extract(bundle_path, bundle_dir)

        bundle_db = database(bundle_dir)
        if not bundle_db.is_file():
            raise KellnrError("db.sqlite not found in archive")
        if not (bundle_dir / CACHE_DIR).is_dir():
            raise KellnrError("cratesio/ not found in archive")

        manifest = load_manifest(bundle_dir, required=True)
        verify_manifest_counts(bundle_dir, manifest)
        yield bundle_dir, manifest


def resolve_archive_destination(value, mode: str) -> Path:
    raw = str(value) if value else "./transfer/kellnr-cache.tar.gz"
    path = resolve_path(raw)

    if (path.exists() and path.is_dir()) or raw.endswith(("/", os.sep)):
        path.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        prefix = "kellnr-cache-delta" if mode == "delta" else "kellnr-cache-full"
        return path / f"{prefix}-{stamp}.tar.gz"

    if path.name.endswith(".tar.gz") or path.suffix == ".tgz":
        return path

    return Path(str(path) + ".tar.gz")


def export_archive(
    destination,
    data_dir: Path,
    since_value: Optional[str],
    full_crate_files: bool,
    dry_run: bool,
    compose_file: Path,
    service: str,
    env_file: Optional[Path],
    no_compose: bool,
) -> None:
    source_db = database(data_dir)
    if not source_db.is_file():
        raise KellnrError(f"database not found: {source_db}")

    if since_value:
        mode = "delta"
        since_db, since_epoch = parse_since(since_value)
    else:
        mode = "full"
        since_db = None
        since_epoch = 0.0

    destination = resolve_archive_destination(destination, mode)

    if dry_run:
        if mode == "full":
            with closing(sqlite3.connect(str(source_db))) as con:
                crates = con.execute("SELECT COUNT(*) FROM cratesio_crate").fetchone()[0]
                versions = con.execute("SELECT COUNT(*) FROM cratesio_index").fetchone()[0]
            crate_dir = data_dir / CACHE_DIR
            files = list(crate_dir.rglob("*.crate")) if crate_dir.is_dir() else []
            info(
                f"full export would include {crates} crates, "
                f"{versions} versions, {len(files)} files"
            )
            return

        crate_names, new_files, unknown = select_new_crates(data_dir, since_epoch)
        for name in unknown:
            warn(f"crate file has no matching index row: {name}")

        files = files_for_crates(data_dir, crate_names) if full_crate_files else new_files
        info(
            f"delta export since {since_value} ({since_db} UTC) would include "
            f"{len(crate_names)} crates, {len(files)} files"
        )
        if crate_names:
            info("crates: " + ", ".join(crate_names[:20]) + (" ..." if len(crate_names) > 20 else ""))
        return

    # Avoid stopping Kellnr when a delta export has nothing to do.
    if mode == "delta":
        pre_names, _pre_files, _pre_unknown = select_new_crates(data_dir, since_epoch)
        if not pre_names:
            info(
                f"no new crates since {since_value} "
                f"({since_db} UTC); nothing to export"
            )
            return

    if no_compose:
        warn("--no-compose: make sure the staging service is stopped")

    extra_env = {"STAGING_DATA_DIR": str(data_dir)}

    with tempfile.TemporaryDirectory(prefix="kellnr-bundle-") as temporary:
        bundle_dir = Path(temporary)
        (bundle_dir / CACHE_DIR).mkdir(parents=True, exist_ok=True)

        with stopped_service(not no_compose, compose_file, service, env_file, extra_env):
            if mode == "full":
                crate_names = None
                files = (
                    list((data_dir / CACHE_DIR).rglob("*.crate"))
                    if (data_dir / CACHE_DIR).is_dir()
                    else []
                )
            else:
                crate_names, new_files, unknown = select_new_crates(data_dir, since_epoch)
                for name in unknown:
                    warn(f"crate file has no matching index row: {name}")
                if not crate_names:
                    info(
                        f"no new crates since {since_value} "
                        f"({since_db} UTC); nothing to export"
                    )
                    return

                files = (
                    files_for_crates(data_dir, crate_names)
                    if full_crate_files
                    else new_files
                )

            schema_version = build_bundle_db(
                source_db, database(bundle_dir), crate_names
            )
            copy_files_exact(files, bundle_dir / CACHE_DIR)

        counts = bundle_counts(bundle_dir)
        manifest = {
            "format": ARCHIVE_FORMAT,
            "mode": mode,
            "selection": "all" if mode == "full" else "file_mtime",
            "since": since_db,
            "since_input": since_value,
            "created_at": dt.datetime.now(dt.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "kellnr_schema": schema_version,
            "counts": {
                "crates": counts["cratesio_crate"],
                "versions": counts["cratesio_index"],
                "meta": counts["cratesio_meta"],
                "files": counts["files"],
            },
        }
        (bundle_dir / MANIFEST_FILE).write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        create_archive(bundle_dir, destination)

    digest = write_checksum(destination)
    size = destination.stat().st_size
    info(f"archive: {destination} ({human_size(size)})")
    info(f"sha256: {digest}")
    info(
        f"mode={mode}, crates={manifest['counts']['crates']}, "
        f"versions={manifest['counts']['versions']}, files={manifest['counts']['files']}"
    )


def replace_cache(staging_db: Path, target_db: Path) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    con = connect(target_db)
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("ATTACH DATABASE ? AS src", (str(staging_db),))
        try:
            con.execute("BEGIN IMMEDIATE")
            for table in CACHE_DELETE_ORDER:
                con.execute(f"DELETE FROM {table}")
            con.execute("INSERT INTO cratesio_crate SELECT * FROM src.cratesio_crate")
            con.execute("INSERT INTO cratesio_index SELECT * FROM src.cratesio_index")
            con.execute("INSERT INTO cratesio_meta SELECT * FROM src.cratesio_meta")
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise
        finally:
            con.execute("DETACH DATABASE src")

        con.execute("PRAGMA foreign_keys=ON")
        check_database(con)
        counts = {
            table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in CACHE_TABLES
        }
    finally:
        con.close()

    return counts


def merge_delta_cache(staging_db: Path, target_db: Path) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    con = connect(target_db)
    try:
        con.execute("PRAGMA foreign_keys=OFF")
        con.execute("ATTACH DATABASE ? AS src", (str(staging_db),))
        try:
            con.execute("BEGIN IMMEDIATE")

            source_columns = table_columns(con, "cratesio_crate", "src")
            name_position = source_columns.index("name")
            id_position = source_columns.index("id")
            insert_columns = [column for column in source_columns if column != "id"]
            insert_positions = [source_columns.index(column) for column in insert_columns]
            insert_sql = (
                f"INSERT INTO cratesio_crate ({', '.join(insert_columns)}) "
                f"VALUES ({', '.join('?' for _ in insert_columns)})"
            )

            parent_rows = con.execute(
                f"SELECT {', '.join(source_columns)} FROM src.cratesio_crate"
            ).fetchall()

            for parent in parent_rows:
                name = parent[name_position]
                source_id = parent[id_position]

                old = con.execute(
                    "SELECT id FROM cratesio_crate WHERE name=?", (name,)
                ).fetchone()
                if old:
                    old_id = old[0]
                    con.execute(
                        "DELETE FROM cratesio_index WHERE crates_io_fk=?", (old_id,)
                    )
                    con.execute(
                        "DELETE FROM cratesio_meta WHERE crates_io_fk=?", (old_id,)
                    )
                    con.execute("DELETE FROM cratesio_crate WHERE id=?", (old_id,))

                cursor = con.execute(
                    insert_sql, [parent[position] for position in insert_positions]
                )
                target_id = cursor.lastrowid

                for table in ("cratesio_index", "cratesio_meta"):
                    child_columns = table_columns(con, table, "src")
                    fk_column = "crates_io_fk"
                    value_columns = [
                        column
                        for column in child_columns
                        if column not in ("id", fk_column)
                    ]
                    children = con.execute(
                        f"SELECT {', '.join(value_columns)} FROM src.{table} "
                        f"WHERE {fk_column}=?",
                        (source_id,),
                    ).fetchall()
                    insert_child_columns = value_columns + [fk_column]
                    insert_child_sql = (
                        f"INSERT INTO {table} ({', '.join(insert_child_columns)}) "
                        f"VALUES ({', '.join('?' for _ in insert_child_columns)})"
                    )
                    for child in children:
                        con.execute(insert_child_sql, list(child) + [target_id])

            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise
        finally:
            con.execute("DETACH DATABASE src")

        con.execute("PRAGMA foreign_keys=ON")
        check_database(con)
        counts = {
            table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in CACHE_TABLES
        }
    finally:
        con.close()

    return counts


def check_database(con: sqlite3.Connection) -> None:
    for table in CACHE_TABLES:
        violations = con.execute(f"PRAGMA foreign_key_check({table})").fetchall()
        if violations:
            raise KellnrError(
                f"foreign key violations in {table}: {violations[:5]}"
            )

    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise KellnrError(f"integrity_check failed: {integrity}")


def import_archive(
    bundle_path: Path,
    data_dir: Path,
    compose_file: Path,
    service: str,
    env_file: Optional[Path],
    no_compose: bool,
) -> None:
    target_db = database(data_dir)
    if not target_db.is_file():
        raise KellnrError(f"target database not found: {target_db}")

    with open_bundle(bundle_path) as (bundle_dir, manifest):
        staging_db = database(bundle_dir)
        schema_version = check_schema(staging_db, target_db)
        info(f"schema OK: {schema_version}")

        mode = manifest.get("mode", "full")
        since = manifest.get("since")
        since_input = manifest.get("since_input")
        if since:
            if since_input and since_input != since:
                info(f"bundle mode={mode}, since={since_input} ({since} UTC)")
            else:
                info(f"bundle mode={mode}, since={since}")
        else:
            info(f"bundle mode={mode}")

        if no_compose:
            warn("--no-compose: make sure the target service is stopped")
        extra_env = {"DATA_DIR": str(data_dir)}

        with stopped_service(not no_compose, compose_file, service, env_file, extra_env):
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = target_db.with_name(f"{DB_FILE}.bak.{stamp}")
            backup_database(target_db, backup)
            info(f"backup: {backup}")

            copy_tree(bundle_dir / CACHE_DIR, data_dir / CACHE_DIR)
            if mode == "full":
                counts = replace_cache(staging_db, target_db)
            else:
                counts = merge_delta_cache(staging_db, target_db)

        for table, count in counts.items():
            info(f"{table}: {count} rows")
        print_stats("target", data_dir)
        info("import complete; private crates, users and tokens were not touched")


def check_archive(bundle_path: Path, data_dir: Path) -> None:
    target_db = database(data_dir)
    if not target_db.is_file():
        raise KellnrError(f"target database not found: {target_db}")

    with open_bundle(bundle_path) as (bundle_dir, manifest):
        version = check_schema(database(bundle_dir), target_db)
        counts = bundle_counts(bundle_dir)
        mode = manifest.get("mode", "full")
        since = manifest.get("since")
        since_input = manifest.get("since_input")
        if since and since_input and since_input != since:
            details = f"mode={mode}, since={since_input} ({since} UTC)"
        else:
            details = f"mode={mode}" + (f", since={since}" if since else "")
        info(
            f"schema OK: {version}; {details}; "
            f"crates={counts['cratesio_crate']}, "
            f"versions={counts['cratesio_index']}, files={counts['files']}"
        )


def check_staging(url: str) -> None:
    target = f"{url.rstrip('/')}/api/v1/cratesio/config.json"
    try:
        with urllib.request.urlopen(target, timeout=5) as response:
            if response.status != 200:
                raise KellnrError(f"unexpected HTTP {response.status}")
    except Exception as error:  # noqa: BLE001 - report any connection error
        raise KellnrError(
            f"staging Kellnr is not reachable at {url}: {error}"
        ) from error


def warn_git_dependencies(manifest: Path) -> None:
    lock = manifest.parent / "Cargo.lock"
    if not lock.is_file():
        return
    text = lock.read_text(encoding="utf-8", errors="replace")
    urls = sorted(set(re.findall(r'source = "git\+([^"#]+)', text)))
    for url in urls:
        warn(
            f"git dependency is not cached by Kellnr: {url} "
            "(see README section 5)"
        )


def seed(
    manifests: List[Path],
    staging_url: str,
    cargo_home: Path,
    targets: List[str],
) -> None:
    if shutil.which("cargo") is None:
        raise KellnrError("cargo was not found in PATH")
    for manifest in manifests:
        if not manifest.is_file():
            raise KellnrError(f"manifest not found: {manifest}")

    check_staging(staging_url)
    cargo_home.mkdir(parents=True, exist_ok=True)

    config = (
        "[source.crates-io]\n"
        'replace-with = "kellnr-cache"\n'
        "\n"
        "[source.kellnr-cache]\n"
        f'registry = "sparse+{staging_url.rstrip("/")}/api/v1/cratesio/"\n'
    )
    (cargo_home / "config.toml").write_text(config, encoding="utf-8")

    env = os.environ.copy()
    env["CARGO_HOME"] = str(cargo_home)

    with tempfile.TemporaryDirectory(prefix="kellnr-seed-") as work_dir:
        for manifest in manifests:
            commands = []
            if targets:
                for target in targets:
                    commands.append(
                        [
                            "cargo",
                            "fetch",
                            "--locked",
                            "--target",
                            target,
                            "--manifest-path",
                            str(manifest),
                        ]
                    )
            else:
                commands.append(
                    [
                        "cargo",
                        "fetch",
                        "--locked",
                        "--manifest-path",
                        str(manifest),
                    ]
                )

            for command in commands:
                info(f"fetching {manifest}")
                result = subprocess.run(
                    command,
                    cwd=work_dir,
                    env=env,
                    check=False,
                )
                if result.returncode != 0:
                    raise KellnrError(
                        f"cargo fetch failed with exit code {result.returncode}"
                    )

            warn_git_dependencies(manifest)

    info("seed complete; run 'kellnr.py export' next")


def status(
    env_file: Optional[Path],
    intranet_data: Path,
    staging_data: Path,
    no_compose: bool,
) -> None:
    entries = [
        (
            "intranet",
            SCRIPT_DIR / "docker-compose.yml",
            "kellnr",
            intranet_data,
            {"DATA_DIR": str(intranet_data)},
        ),
        (
            "staging",
            SCRIPT_DIR / "docker-compose.staging.yml",
            "kellnr-staging",
            staging_data,
            {"STAGING_DATA_DIR": str(staging_data)},
        ),
    ]

    for label, compose_file, service, data_dir, extra_env in entries:
        info(f"== {label} ==")
        if not no_compose:
            try:
                compose(
                    ["ps", service],
                    compose_file,
                    env_file,
                    extra_env,
                    check=False,
                )
            except KellnrError as error:
                warn(str(error))
        print_stats(label, data_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kellnr.py",
        description="Offline crates.io cache and private registry helper for Kellnr.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    common_env = argparse.ArgumentParser(add_help=False)
    common_env.add_argument("--env-file", type=Path, default=None, help="default: .env")

    common_data = argparse.ArgumentParser(add_help=False)
    common_data.add_argument("--data-dir", type=Path, default=None)

    common_compose = argparse.ArgumentParser(add_help=False)
    common_compose.add_argument("--compose-file", type=Path, default=None)
    common_compose.add_argument("--service", default=None)

    common_no_compose = argparse.ArgumentParser(add_help=False)
    common_no_compose.add_argument(
        "--no-compose",
        action="store_true",
        help="do not stop/start the service (for manual container management)",
    )

    seed_parser = subparsers.add_parser(
        "seed",
        parents=[common_env],
        help="warm the staging cache from Cargo.toml files",
    )
    seed_parser.add_argument("manifests", nargs="+", help="Cargo.toml paths")
    seed_parser.add_argument("--staging-url", default=None)
    seed_parser.add_argument(
        "--cargo-home",
        type=Path,
        default=None,
        help="persistent CARGO_HOME; default: ./.seed-cargo-home",
    )
    seed_parser.add_argument(
        "--target",
        action="append",
        default=[],
        help="target triple for cross-compilation; can be repeated",
    )

    export_parser = subparsers.add_parser(
        "export",
        parents=[common_env, common_data, common_compose, common_no_compose],
        help="export a .tar.gz cache bundle",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    export_parser.add_argument("dest", nargs="?", default=None)
    export_parser.add_argument(
        "--since",
        metavar="TIME",
        default=None,
        help=(
            "delta export: include crates whose .crate files were obtained at or after TIME.\n"
            "\n"
            "Accepted TIME formats:\n"
            "  YYYY-MM-DD\n"
            "  \"YYYY-MM-DD HH:MM:SS\"\n"
            "  YYYY-MM-DDTHH:MM:SS\n"
            "  YYYY-MM-DDTHH:MM:SSZ\n"
            "  YYYY-MM-DDTHH:MM:SS+HH:MM\n"
            "\n"
            "Examples:\n"
            "  2026-12-10\n"
            "  \"2026-12-10 17:30:35\"\n"
            "  2026-12-10T17:30:35+08:00\n"
            "\n"
            "Naive values use the local timezone."
        ),
    )
    export_parser.add_argument(
        "--full-crate-files",
        action="store_true",
        help="for delta export, include all cached files of selected crates",
    )
    export_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be exported without writing an archive",
    )

    import_parser = subparsers.add_parser(
        "import",
        parents=[common_env, common_data, common_compose, common_no_compose],
        help="merge a .tar.gz bundle into the intranet Kellnr",
    )
    import_parser.add_argument("bundle", nargs="?", type=Path, default=None)

    check_parser = subparsers.add_parser(
        "check",
        parents=[common_env, common_data],
        help="verify a bundle and target schema",
    )
    check_parser.add_argument("bundle", nargs="?", type=Path, default=None)

    subparsers.add_parser(
        "status",
        parents=[common_env, common_data, common_no_compose],
        help="show container status and cache statistics",
    )

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if sys.version_info < (3, 7):
            raise KellnrError("Python 3.7+ is required")

        if args.env_file is not None:
            env_file = resolve_path(args.env_file)
            if not env_file.is_file():
                raise KellnrError(f"env file not found: {env_file}")
        else:
            env_file = SCRIPT_DIR / ".env"

        env_values = parse_env_file(env_file)

        manifests = (
            [resolve_path(value, INVOCATION_CWD) for value in args.manifests]
            if args.command == "seed"
            else []
        )

        os.chdir(SCRIPT_DIR)

        if args.command == "seed":
            staging_url = args.staging_url or setting(
                None, "STAGING_URL", "", env_values
            )
            if not staging_url:
                host = setting(None, "STAGING_HOSTNAME", "127.0.0.1", env_values)
                port = setting(None, "STAGING_PORT", "18000", env_values)
                if host in ("0.0.0.0", "::"):
                    host = "127.0.0.1"
                staging_url = f"http://{host}:{port}"

            cargo_home = resolve_path(
                setting(
                    args.cargo_home,
                    "SEED_CARGO_HOME",
                    "./.seed-cargo-home",
                    env_values,
                )
            )
            seed(manifests, staging_url, cargo_home, args.target)
            return 0

        if args.command == "export":
            require_docker()
            data_dir = resolve_path(
                setting(
                    args.data_dir,
                    "STAGING_DATA_DIR",
                    "./staging-data",
                    env_values,
                )
            )
            destination = args.dest or setting(
                None,
                "EXPORT_DIR",
                "./transfer/kellnr-cache.tar.gz",
                env_values,
            )
            compose_file = resolve_path(
                args.compose_file or "docker-compose.staging.yml"
            )
            service = args.service or "kellnr-staging"
            export_archive(
                destination,
                data_dir,
                args.since,
                args.full_crate_files,
                args.dry_run,
                compose_file,
                service,
                env_file,
                args.no_compose,
            )
            return 0

        if args.command in ("import", "check"):
            data_dir = resolve_path(
                setting(args.data_dir, "DATA_DIR", "./data", env_values)
            )
            bundle = resolve_path(
                args.bundle
                or setting(
                    None,
                    "STAGING_DIR",
                    "./transfer/kellnr-cache.tar.gz",
                    env_values,
                )
            )

            if args.command == "check":
                check_archive(bundle, data_dir)
                return 0

            require_docker()
            compose_file = resolve_path(args.compose_file or "docker-compose.yml")
            service = args.service or "kellnr"
            import_archive(
                bundle,
                data_dir,
                compose_file,
                service,
                env_file,
                args.no_compose,
            )
            return 0

        if args.command == "status":
            intranet_data = resolve_path(
                setting(args.data_dir, "DATA_DIR", "./data", env_values)
            )
            staging_data = resolve_path(
                setting(None, "STAGING_DATA_DIR", "./staging-data", env_values)
            )
            status(env_file, intranet_data, staging_data, args.no_compose)
            return 0

        raise KellnrError(f"unknown command: {args.command}")

    except KellnrError as error:
        print(f"[kellnr] ERROR: {error}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        print("[kellnr] interrupted", file=sys.stderr, flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())
