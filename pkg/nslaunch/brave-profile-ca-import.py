#!/usr/bin/env python3
import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
from types import FrameType
from typing import NoReturn


DATABASE_VERSION = 1
OWNERSHIP_VERSION = 1
BROWSER_START_TIMEOUT = 20
BROWSER_POLL_INTERVAL = 0.05
BROWSER_STOP_TIMEOUT = 5
MAX_ARCHIVE_MEMBERS = 512
MAX_MEMBER_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
PEM_CERTIFICATE = re.compile(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)
# Chromium 156 CertificateMetadata.trust.trust_type, schema version 1:
# https://chromium.googlesource.com/chromium/src/+/refs/branch-heads/8078/components/server_certificate_database/server_certificate_database.proto
TRUSTED_ROOT_METADATA = bytes.fromhex("0a020803")
UNSPECIFIED_INTERMEDIATE_METADATA = bytes.fromhex("0a020801")


@dataclass(frozen=True)
class CertificateImport:
    sha256: str
    der: bytes
    trust_settings: bytes


@dataclass(frozen=True)
class CertificateAuthority:
    pem: bytes
    record: CertificateImport
    self_issued: bool


def certificate(pem: bytes) -> CertificateAuthority:
    if pem.count(b"-----BEGIN CERTIFICATE-----") != 1 or b"PRIVATE KEY" in pem:
        raise ValueError("Expected one public CA certificate")
    information = subprocess.check_output([
        "openssl", "x509", "-noout", "-subject", "-issuer", "-nameopt", "RFC2253",
    ], input=pem).decode()
    extensions = subprocess.check_output([
        "openssl", "x509", "-noout", "-ext", "basicConstraints,keyUsage",
    ], input=pem).decode()
    if "CA:TRUE" not in extensions or "Certificate Sign" not in extensions:
        raise ValueError("Input contains a certificate that is not a certificate-signing CA")
    subject = next(line.removeprefix("subject=") for line in information.splitlines() if line.startswith("subject="))
    issuer = next(line.removeprefix("issuer=") for line in information.splitlines() if line.startswith("issuer="))
    der = subprocess.check_output(["openssl", "x509", "-outform", "DER"], input=pem)
    self_issued = subject == issuer
    trust_settings = TRUSTED_ROOT_METADATA if self_issued else UNSPECIFIED_INTERMEDIATE_METADATA
    record = CertificateImport(hashlib.sha256(der).hexdigest(), der, trust_settings)
    return CertificateAuthority(ssl.DER_cert_to_PEM_cert(der).encode(), record, self_issued)


def validate_authorities(authorities: list[CertificateAuthority]) -> list[CertificateImport]:
    roots = [authority for authority in authorities if authority.self_issued]
    intermediates = [authority for authority in authorities if not authority.self_issued]
    if not roots:
        raise ValueError("No self-issued root CA certificates found")
    with tempfile.TemporaryDirectory(prefix="brave-profile-ca-verify-") as directory:
        temporary = Path(directory)
        roots_file = temporary / "roots.pem"
        roots_file.write_bytes(b"".join(authority.pem for authority in roots))
        command = ["openssl", "verify", "-check_ss_sig", "-CAfile", str(roots_file)]
        if intermediates:
            intermediate_file = temporary / "intermediates.pem"
            intermediate_file.write_bytes(b"".join(authority.pem for authority in intermediates))
            command.extend(["-untrusted", str(intermediate_file)])
        for authority in authorities:
            path = temporary / (authority.record.sha256 + ".pem")
            path.write_bytes(authority.pem)
            command.append(str(path))
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if result.returncode != 0:
            raise ValueError("CA signature/chain validation failed:\n" + result.stderr)
    return [authority.record for authority in authorities]


def archive_snapshot(path: Path) -> bytes:
    with path.open("rb") as source:
        contents = source.read(MAX_ARCHIVE_BYTES + 1)
    if len(contents) > MAX_ARCHIVE_BYTES:
        raise ValueError("Compressed certificate archive exceeds the size limit")
    return contents


def archive_certificates(path: Path) -> list[CertificateImport]:
    return archive_records(archive_snapshot(path))


def archive_records(contents: bytes) -> list[CertificateImport]:
    authorities: dict[str, CertificateAuthority] = {}
    total_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(contents), mode="r:gz") as archive:
        for index, member in enumerate(archive, 1):
            name = PurePosixPath(member.name)
            if index > MAX_ARCHIVE_MEMBERS or name.is_absolute() or ".." in name.parts:
                raise ValueError("Unsafe or oversized certificate archive")
            if member.isdir():
                continue
            if not member.isfile() or member.size > MAX_MEMBER_BYTES:
                raise ValueError("Archive links, special files, and oversized members are not allowed")
            total_bytes += member.size
            if total_bytes > MAX_ARCHIVE_BYTES:
                raise ValueError("Certificate archive exceeds the uncompressed size limit")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("Unable to read archive member")
            contents = stream.read()
            if b"PRIVATE KEY" in contents:
                raise ValueError("Private-key material is not allowed in a CA archive")
            blocks = PEM_CERTIFICATE.findall(contents)
            if not blocks and name.name.lower() != "readme.txt":
                raise ValueError(f"Archive member has no PEM CA certificates: {name}")
            for block in blocks:
                authority = certificate(block)
                authorities[authority.record.sha256] = authority
    return validate_authorities(list(authorities.values()))


def install(user_data_dir: Path, records: list[CertificateImport], backup: Path) -> None:
    if os.path.lexists(user_data_dir / "SingletonLock"):
        raise ValueError("Browser profile is locked; close this isolated browser before importing")
    database = user_data_dir / "Default" / "ServerCertificate"
    with sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=2) as connection:
        validate_database(connection)
        for record in records:
            existing = connection.execute(
                "SELECT der_cert,trust_settings FROM certificates WHERE sha256hash_hex=?",
                (record.sha256,),
            ).fetchone()
            if existing is not None and existing != (record.der, record.trust_settings):
                raise ValueError("Existing certificate trust differs; refusing to overwrite it")
        descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        with sqlite3.connect(backup) as saved:
            connection.backup(saved)
        try:
            connection.execute("BEGIN EXCLUSIVE")
            for record in records:
                connection.execute(
                    "INSERT OR REPLACE INTO certificates(sha256hash_hex,der_cert,trust_settings) VALUES(?,?,?)",
                    (record.sha256, record.der, record.trust_settings),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError(f"Certificate-store integrity check failed; backup is {backup}")
        for record in records:
            installed = connection.execute(
                "SELECT der_cert,trust_settings FROM certificates WHERE sha256hash_hex=?",
                (record.sha256,),
            ).fetchone()
            if installed != (record.der, record.trust_settings):
                raise ValueError(f"Stored certificate does not match the requested trust; backup is {backup}")
    roots = sum(record.trust_settings == TRUSTED_ROOT_METADATA for record in records)
    print(f"Installed {roots} trusted roots and {len(records) - roots} chain-only intermediates in {database}")
    print(f"Backup: {backup}")
    for record in records:
        print(f"Certificate SHA-256: {record.sha256}")


def validate_database(connection: sqlite3.Connection) -> None:
    metadata = dict(connection.execute("SELECT key,value FROM meta"))
    if metadata.get("version") != str(DATABASE_VERSION) or metadata.get("last_compatible_version") != str(DATABASE_VERSION):
        raise ValueError("Unsupported Chromium certificate-store version; no changes made")
    columns = [row[1] for row in connection.execute("PRAGMA table_info(certificates)")]
    if columns != ["sha256hash_hex", "der_cert", "trust_settings"]:
        raise ValueError("Unexpected Chromium certificate-store schema; no changes made")


@contextmanager
def profile_mutex(profile: Path):
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(profile / ".netbird-profile.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def initialize_database(database: Path) -> None:
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".ServerCertificate-", dir=database.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        # Chromium branch-heads/8078 server_certificate_database.cc and sql/meta_table.cc.
        with closing(sqlite3.connect(temporary)) as connection:
            with connection:
                connection.execute("CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY,value LONGVARCHAR)")
                connection.executemany("INSERT INTO meta VALUES(?,?)", [
                    ("version", str(DATABASE_VERSION)), ("last_compatible_version", str(DATABASE_VERSION)),
                    ("mmap_status", "-1"),
                ])
                connection.execute("CREATE TABLE certificates(sha256hash_hex TEXT PRIMARY KEY,der_cert BLOB NOT NULL,trust_settings BLOB NOT NULL)")
        with temporary.open("rb") as source:
            os.fsync(source.fileno())
        os.link(temporary, database)
        sync_directory(database.parent)
    finally:
        temporary.unlink()


def ownership(path: Path) -> set[str]:
    if not os.path.lexists(path):
        return set()
    document = json.loads(path.read_text())
    if not isinstance(document, dict) or set(document) != {"version", "owned"}:
        raise ValueError("Invalid managed-certificate ownership record")
    if type(document["version"]) is not int or document["version"] != OWNERSHIP_VERSION:
        raise ValueError("Unsupported managed-certificate ownership version")
    hashes = document["owned"]
    if not isinstance(hashes, list) or any(not isinstance(value, str) or re.fullmatch("[0-9a-f]{64}", value) is None for value in hashes):
        raise ValueError("Invalid managed-certificate fingerprints")
    if len(hashes) != len(set(hashes)):
        raise ValueError("Duplicate managed-certificate fingerprints")
    return set(hashes)


def write_ownership(path: Path, hashes: set[str]) -> None:
    descriptor, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump({"version": OWNERSHIP_VERSION, "owned": sorted(hashes)}, output, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def database_records(connection: sqlite3.Connection) -> dict[str, CertificateImport]:
    records: dict[str, CertificateImport] = {}
    for sha256, der, trust in connection.execute("SELECT sha256hash_hex,der_cert,trust_settings FROM certificates"):
        if not isinstance(sha256, str) or not isinstance(der, bytes) or not isinstance(trust, bytes) or hashlib.sha256(der).hexdigest() != sha256:
            raise ValueError("Invalid certificate-store record")
        records[sha256] = CertificateImport(sha256, der, trust)
    return records


def managed_install(profile: Path, records: list[CertificateImport], backup: Path | None) -> None:
    database = profile / "Default/ServerCertificate"
    state = database.with_name(database.name + ".managed.json")
    pending = database.with_name(database.name + ".managed.pending.json")
    declared = {record.sha256: record for record in records}
    previous = ownership(state)
    owned = previous | ownership(pending)
    if os.path.lexists(profile / "SingletonLock"):
        if state.exists() and not pending.exists() and previous == declared.keys() and database.is_file():
            print("Profile is locked and the CA declaration is unchanged; database verification is deferred until it closes")
            return
        raise ValueError("Browser profile is locked; close the isolated browser before preparing certificates")
    created = not os.path.lexists(database)
    if created:
        initialize_database(database)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        validate_database(connection)
        actual = database_records(connection)
    updates = []
    for sha256, record in declared.items():
        existing = actual.get(sha256)
        if existing is not None and existing != record and sha256 not in owned:
            raise ValueError("Existing unmanaged certificate trust differs; refusing to overwrite it")
        if existing != record:
            updates.append(record)
    removals = (owned - declared.keys()) & actual.keys()
    metadata_changed = previous != declared.keys() or not state.exists() or pending.exists()
    if not updates and not removals and not metadata_changed:
        print("Profile certificates already match the declared archive; no changes made")
        return
    if os.path.lexists(profile / "SingletonLock"):
        raise ValueError("Browser profile is locked; close the isolated browser before changing certificates")
    if (updates or removals) and not created:
        if backup is None:
            descriptor, name = tempfile.mkstemp(prefix="ServerCertificate.before-managed-", suffix=".sqlite", dir=database.parent)
            os.close(descriptor)
            backup = Path(name)
        else:
            descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(backup)) as saved:
                source.backup(saved)
        print(f"Backup: {backup}")
    # Persist all possible ownership before changing SQLite, so interruption cannot orphan a root.
    write_ownership(pending, owned | declared.keys())
    if updates or removals:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=2)) as connection:
            try:
                connection.execute("BEGIN EXCLUSIVE")
                if os.path.lexists(profile / "SingletonLock") or database_records(connection) != actual:
                    raise ValueError("Browser profile changed during certificate preparation; close it and retry")
                connection.executemany("DELETE FROM certificates WHERE sha256hash_hex=?", [(sha256,) for sha256 in removals])
                connection.executemany("INSERT OR REPLACE INTO certificates VALUES(?,?,?)", [
                    (record.sha256, record.der, record.trust_settings) for record in updates
                ])
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("Certificate-store integrity check failed; managed recovery record retained")
            expected = {sha256: record for sha256, record in actual.items() if sha256 not in removals} | declared
            if database_records(connection) != expected:
                raise ValueError("Certificate-store verification failed; managed recovery record retained")
    write_ownership(state, set(declared))
    pending.unlink()
    sync_directory(database.parent)
    roots = sum(record.trust_settings == TRUSTED_ROOT_METADATA for record in records)
    print(f"Managed {roots} trusted roots and {len(records) - roots} chain-only intermediates in {database}; removed {len(removals)} obsolete managed certificates")


@dataclass(frozen=True)
class ProfileLockIdentity:
    device: int
    inode: int
    changed_ns: int


def profile_lock_identity(profile: Path) -> ProfileLockIdentity | None:
    try:
        state = (profile / "SingletonLock").lstat()
    except FileNotFoundError:
        return None
    return ProfileLockIdentity(state.st_dev, state.st_ino, state.st_ctime_ns)


def managed_launch(profile: Path, records: list[CertificateImport], backup: Path | None, command: list[str]) -> int:
    child = None
    try:
        with profile_mutex(profile):
            managed_install(profile, records, backup)
            if not command:
                return 0
            initial_lock = profile_lock_identity(profile)
            child = subprocess.Popen(command, start_new_session=True)
            deadline = time.monotonic() + BROWSER_START_TIMEOUT
            while True:
                status = child.poll()
                if status is not None:
                    return status
                current_lock = profile_lock_identity(profile)
                if current_lock is not None and current_lock != initial_lock:
                    break
                if time.monotonic() >= deadline:
                    raise ValueError("Browser did not create its profile lock or finish forwarding within the startup deadline")
                time.sleep(BROWSER_POLL_INTERVAL)
        return child.wait()
    finally:
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=BROWSER_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                print("Browser shutdown timed out; terminating the owned process group", flush=True)
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()


def stop_launcher(signum: int, _frame: FrameType | None) -> NoReturn:
    raise SystemExit(128 + signum)


def main(argv: list[str]) -> int:
    signal.signal(signal.SIGTERM, stop_launcher)
    signal.signal(signal.SIGHUP, stop_launcher)
    parser = argparse.ArgumentParser(description="Profile-only Chromium schema-v1 CA import and managed preparation")
    parser.add_argument("--user-data-dir", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--root", type=Path)
    source.add_argument("--archive", type=Path)
    parser.add_argument("--intermediate", type=Path)
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--managed", action="store_true")
    parser.add_argument("--archive-sha256")
    parser.add_argument("--launch", nargs=argparse.REMAINDER)
    # argparse consumes a child's "--" even with REMAINDER; parse only importer options.
    launch = None
    importer_argv = argv
    for index, argument in enumerate(argv):
        option, separator, value = argument.partition("=")
        if option == "--launch":
            launch = ([value] if separator else []) + argv[index + 1:]
            importer_argv = argv[:index]
            break
    arguments = parser.parse_args(importer_argv)
    arguments.launch = launch
    if arguments.managed:
        if arguments.archive is None or arguments.intermediate is not None:
            parser.error("--managed requires --archive and cannot use --intermediate")
        if arguments.archive_sha256 is None or re.fullmatch("[0-9a-f]{64}", arguments.archive_sha256) is None:
            parser.error("--managed requires a lowercase --archive-sha256")
        if arguments.launch is not None and (not arguments.launch or not arguments.launch[0]):
            parser.error("--launch requires a browser command")
        contents = archive_snapshot(arguments.archive.resolve())
        if hashlib.sha256(contents).hexdigest() != arguments.archive_sha256:
            raise ValueError("CA archive SHA-256 does not match the declared value")
        records = archive_records(contents)
        backup = None if arguments.backup is None else arguments.backup.resolve()
        return managed_launch(arguments.user_data_dir.resolve(), records, backup, [] if arguments.launch is None else arguments.launch)
    if arguments.backup is None:
        parser.error("--backup is required for a manual import")
    if arguments.archive_sha256 is not None or arguments.launch is not None:
        parser.error("--archive-sha256 and --launch require --managed")
    if arguments.archive is not None:
        if arguments.intermediate is not None:
            parser.error("--intermediate cannot be combined with --archive")
        records = archive_certificates(arguments.archive.resolve())
    else:
        if arguments.intermediate is None:
            parser.error("--intermediate is required with --root")
        root = certificate(arguments.root.resolve().read_bytes())
        intermediate = certificate(arguments.intermediate.resolve().read_bytes())
        if not root.self_issued or intermediate.self_issued or root.record.sha256 == intermediate.record.sha256:
            raise ValueError("Expected a distinct self-issued root and a non-self-issued intermediate")
        records = validate_authorities([root, intermediate])
    profile = arguments.user_data_dir.resolve()
    with profile_mutex(profile):
        install(profile, records, arguments.backup.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
