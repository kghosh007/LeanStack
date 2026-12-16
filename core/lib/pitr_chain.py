"""Check committed MariaDB 10.11 row events without interpreting tenant SQL."""
from collections.abc import Iterator
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import struct
from typing import BinaryIO
import zlib


class ChainError(ValueError):
    """Only fixed operator diagnostics, never SQL or event payloads."""


@dataclass(frozen=True)
class Position:
    """A source filename, end offset, single writer and domain-zero GTID sequence."""
    name: str
    offset: int
    server: int
    sequence: int

    def __post_init__(self) -> None:
        """Validate a saved or observed coordinate.
        Why: Only a simple local filename and an exact native position may select bytes.
        Args: None.
        How: Check scalar types, MariaDB limits and the fixed-width rotation suffix.
        Returns: None or a refusal before accessing a segment.
        """
        if (not isinstance(self.name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\.[0-9]{6}', self.name)
                or type(self.offset) is not int or not 4 < self.offset < 2**32
                or type(self.server) is not int or not 0 < self.server < 2**32
                or type(self.sequence) is not int or not 0 <= self.sequence < 2**64):
            raise ChainError("Invalid binary log coordinate")

    @property
    def gtid(self) -> str:
        """Format the inclusive transaction identifier.
        Why: Wall-clock seconds do not distinguish adjacent commits.
        Args: None.
        How: Join domain zero, writer and sequence in native MariaDB order.
        Returns: A canonical GTID string.
        """
        return f"0-{self.server}-{self.sequence}"


def names(start: Position, end: Position) -> list[str]:
    """Enumerate every required segment, including both endpoints.
    Why: A provider or local listing could silently omit a rotation.
    Args: start is the base position and end is the observed high-water mark.
    How: Require one writer, one basename and an ordered interval of at most 1024 files.
    Returns: Consecutive filenames or a refusal for conflicting coordinates.
    """
    first, last = int(start.name[-6:]), int(end.name[-6:])
    if (start.name[:-6] != end.name[:-6] or start.server != end.server or start.sequence >= end.sequence
            or not 0 <= last - first < 1024 or (first == last and start.offset >= end.offset)):
        raise ChainError("Need a newer continuous log range from the same writer")
    return [f"{start.name[:-6]}{n:06d}" for n in range(first, last + 1)]


def fingerprint(stream: BinaryIO, size: int) -> str:
    """Identify the entire log prefix covered by the dump.
    Why: After rotation MariaDB clears the format event's in-use bit in place.
    Args: stream starts at byte zero and size is the dump offset in bytes.
    How: Hash exactly the requested prefix with only the mutable flag normalized.
    Returns: A hex SHA-256 or a refusal if the source was truncated.
    """
    header = stream.read(23)
    if len(header) != 23 or header[:4] != b'\xfebin' or header[8] != 15 or size < 23:
        raise ChainError("Missing MariaDB format header")
    digest = hashlib.sha256(header[:21] + bytes([header[21] & ~1]) + header[22:])
    remaining = size - 23
    while remaining:
        chunk = stream.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ChainError("Truncated log prefix")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def events(path: Path, server: int) -> Iterator[tuple[int, int, int, bytes]]:
    """Validate binary event framing and CRC32 for a sealed log.
    Why: Text comments from a binlog decoder are not trustworthy transaction delimiters.
    Args: path is one immutable segment and server is the required writer ID.
    How: Walk native 19-byte headers, hashing payloads in chunks and retaining only 512 leading bytes.
    Returns: Event type, start and end byte positions and a bounded body prefix. Invalid input raises ChainError.
    """
    with path.open("rb") as stream:
        if stream.read(4) != b'\xfebin':
            raise ChainError("Invalid binary log signature")
        while header := stream.read(19):
            if len(header) != 19:
                raise ChainError("Truncated event header")
            _, kind, writer, size, end, flags = struct.unpack("<IBIIIH", header)
            begin = stream.tell() - 19
            if writer != server or size < 23 or end != begin + size or (begin == 4) != (kind == 15):
                raise ChainError("Log writer or event position changed")
            if kind == 15:
                header = header[:17] + struct.pack("<H", flags & ~1)
            crc = zlib.crc32(header)
            body = b""
            remaining = size - 23
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise ChainError("Truncated event")
                crc = zlib.crc32(chunk, crc)
                body += chunk[:512 - len(body)]
                remaining -= len(chunk)
            if stream.read(4) != struct.pack("<I", crc):
                raise ChainError("Log checksum mismatch")
            if kind == 15 and (not body.startswith(b'\x04\x0010.11.') or body[-1:] != b'\x01'):
                raise ChainError("Need MariaDB 10.11 with CRC32")
            yield kind, begin, end, body


def commits(folder: Path, start: Position, end: Position, prefix: str, database: str) -> Iterator[Position]:
    """Locate complete row transactions for one schema in a continuous chain.
    Why: A cutoff must include the whole selected commit and exclude the next transaction.
    Args: folder contains sealed logs, start and end bind the range, prefix identifies the base and database selects the tenant.
    How: Check rotation links, GTID lists, consecutive transactional GTIDs, table maps, row events and XID boundaries.
    Returns: Matching commit positions. Consume to exhaustion to validate the tail, including other tenants.
    """
    segments = names(start, end)
    with (folder / start.name).open("rb") as source:
        if fingerprint(source, start.offset) != prefix:
            raise ChainError("Base does not match log history")
    sequence = start.sequence
    for index, name in enumerate(segments):
        path = folder / name
        last = index == len(segments) - 1
        if last and path.stat().st_size != end.offset:
            raise ChainError("Log endpoint missing or changed")
        active = rows = rotated = listed = False
        owner = b""
        for kind, begin, stop, body in events(path, start.server):
            if not index and begin < start.offset:
                if stop > start.offset:
                    raise ChainError("Dump position is inside an event")
                continue
            if rotated:
                raise ChainError("Events after rotation")
            if kind == 15:
                continue
            if index and not listed:
                expected = struct.pack("<IIIQ", 1, 0, start.server, sequence)
                if kind != 163 or body != expected:
                    raise ChainError("GTID history changed at rotation")
                listed = True
            elif kind == 161 and not active:  # MariaDB binlog checkpoint
                continue
            elif kind == 4 and not active and not last:
                if body != struct.pack("<Q", 4) + segments[index + 1].encode():
                    raise ChainError("Broken rotation link")
                rotated = True
            elif kind == 162 and not active:
                if (len(body) < 13 or struct.unpack_from("<QI", body) != (sequence + 1, 0)
                        or not body[12] & 4 or body[12] & (1 | 32 | 64 | 128)):
                    raise ChainError("GTID gap or unsupported transaction")
                active, rows, owner = True, False, b""
            elif kind == 160 and active:  # ROW annotation, never interpreted as SQL
                continue
            elif kind == 19 and active:
                if len(body) < 10 or not body[8] or len(body) < 10 + body[8] or body[9 + body[8]]:
                    raise ChainError("Invalid table map")
                schema = body[9:9 + body[8]]
                if owner and owner != schema:
                    raise ChainError("Cross-schema transaction")
                owner = schema
            elif kind in (23, 24, 25, 30, 31, 32) and active and owner:
                rows = True
            elif kind == 16 and active and rows and len(body) == 8:
                active = False
                sequence += 1
                if owner == database.encode():
                    yield Position(name, stop, start.server, sequence)
            else:
                raise ChainError("Unsupported event or incomplete transaction")
        if active or rotated == last or (index and not listed):
            raise ChainError("Unfinished transaction or rotation")
    if sequence != end.sequence:
        raise ChainError("Log endpoint GTID mismatch")
