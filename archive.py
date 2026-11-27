"""Read local mail archives: mbox files and Maildir folders.

An mbox file holds many messages, each starting with a ``From `` separator line (Thunderbird's
folders, Google Takeout's export, mailing-list archives). A Maildir folder holds one file per
message under ``cur/`` and ``new/`` (mutt, NeoMutt, mbsync, OfflineIMAP, Dovecot). Everything here
reads files in place: nothing is written, renamed or locked, so reading a Maildir message does not
mark it as seen, and nothing goes over the network. Nothing is cached, so one profile's ``paths``
never serve another's.
"""
from __future__ import annotations

import email.policy
import hashlib
import heapq
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.header import Header, decode_header, make_header
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

DEFAULT_MAX_CHARS = 12_000
MAX_CHARS_LIMIT = 100_000
MAX_DEPTH = 8  # folder levels scanned below a configured folder
MAX_FOLDERS = 1_000
MAX_BODY_BYTES = 25 * 1024 * 1024  # messages larger than this are matched on their headers only
SNIPPET_CHARS = 240
SEARCH_SECONDS = 60.0  # a search stops here and reports how far it got

_FROM_LINE = re.compile(rb"^From \S+.*\d:\d\d.*\d{4}")  # "From sender Mon Jan  1 16:56:38 2024"
_ESCAPED_FROM = re.compile(rb"^>+From ")
_WORD = re.compile(r'"([^"]+)"|(\S+)')
_WS = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_DATE_ARG = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SKIP_SUFFIXES = {".msf", ".dat", ".json", ".sqlite", ".db", ".html", ".js", ".lock", ".tmp"}
_MAILDIR_FLAGS = {"D": "draft", "F": "flagged", "P": "passed", "R": "replied", "S": "seen", "T": "trashed"}

_POLICY = email.policy.default


class SettingsError(ValueError):
    """This plugin's settings cannot be used as written."""


class LookupFailed(ValueError):
    """A folder or message the model asked for does not exist or cannot be read."""


@dataclass(frozen=True)
class Folder:
    id: str
    path: Path
    kind: str  # "mbox" or "maildir"


def configured_paths(value: Any) -> list[Path]:
    """Validate ``settings.paths``: mbox files, Maildir folders, or folders holding them."""
    if value in (None, ""):
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        raise SettingsError("settings.paths must be a list of mbox files, Maildir folders or folders holding them")
    return [Path(p.strip()).expanduser() for p in value]


def max_chars(value: Any) -> int:
    if value in (None, ""):
        return DEFAULT_MAX_CHARS
    if not isinstance(value, int) or isinstance(value, bool) or not 1_000 <= value <= MAX_CHARS_LIMIT:
        raise SettingsError(f"settings.max_chars must be an integer from 1000 to {MAX_CHARS_LIMIT}")
    return value


# --- finding folders -------------------------------------------------------------------------


def _is_maildir(path: Path) -> bool:
    return (path / "cur").is_dir() and ((path / "new").is_dir() or (path / "tmp").is_dir())


def _is_mbox(path: Path) -> bool:
    if path.suffix.lower() in _SKIP_SUFFIXES or path.name.startswith("."):
        return False
    try:
        if not path.is_file():
            return False
        if path.stat().st_size == 0:
            # Thunderbird keeps an empty folder as an empty file next to its .msf summary.
            return path.with_name(path.name + ".msf").is_file()
        with path.open("rb") as handle:
            return bool(_FROM_LINE.match(handle.readline(4096)))
    except OSError:
        return False


def _display(parts: tuple[str, ...]) -> str:
    """Folder name as a mail client shows it: Thunderbird's ``Inbox.sbd/Lists`` is ``Inbox/Lists``."""
    return "/".join(part[:-4] if part.endswith(".sbd") else part for part in parts)


def discover(paths: list[Path]) -> tuple[dict[str, Folder], list[str]]:
    """Map folder id to folder, plus problems found.

    A configured mbox file or Maildir is one folder, named after its file or directory. A configured
    folder that is neither is scanned (up to MAX_DEPTH levels, symlinks not followed) for mbox files
    and Maildirs, which are named ``<configured folder>/<path inside it>``.
    """
    folders: dict[str, Folder] = {}
    problems: list[str] = []

    def add(folder_id: str, path: Path, kind: str) -> None:
        if len(folders) >= MAX_FOLDERS:
            return
        if folder_id in folders:
            n = 2
            while f"{folder_id} ({n})" in folders:
                n += 1
            folder_id = f"{folder_id} ({n})"
        folders[folder_id] = Folder(folder_id, path, kind)

    for root in paths:
        if _is_maildir(root):
            add(root.name or str(root), root, "maildir")
            continue
        if root.is_file():
            if _is_mbox(root):
                add(root.name, root, "mbox")
            else:
                problems.append(f"{root}: not an mbox file (it does not start with a 'From ' line)")
            continue
        if not root.is_dir():
            problems.append(f"{root}: no such file or folder")
            continue
        before = len(folders)
        label = root.name or str(root)
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            here = Path(current)
            rel = here.relative_to(root).parts
            if len(rel) >= MAX_DEPTH:
                dirnames[:] = []
            keep = []
            for name in sorted(dirnames):
                sub = here / name
                if sub.is_symlink():
                    continue
                if _is_maildir(sub):
                    add(_display((label, *rel, name)), sub, "maildir")
                if name not in ("cur", "new", "tmp"):
                    keep.append(name)
            dirnames[:] = keep
            for name in sorted(filenames):
                path = here / name
                if not path.is_symlink() and _is_mbox(path):
                    add(_display((label, *rel, name)), path, "mbox")
        if len(folders) == before:
            problems.append(f"{root}: no mbox files or Maildir folders in this folder")
    if len(folders) >= MAX_FOLDERS:
        problems.append(f"only the first {MAX_FOLDERS} folders are offered")
    return folders, problems


def _select(folders: dict[str, Folder], name: str | None) -> list[Folder]:
    """The folder with this id, or every folder below it (``Local Folders`` covers its subfolders)."""
    if name is None:
        return list(folders.values())
    if name in folders:
        return [folders[name]]
    prefix = name.rstrip("/") + "/"
    chosen = [f for fid, f in folders.items() if fid.startswith(prefix)]
    if not chosen:
        raise LookupFailed(f"no folder {name!r}; mail_folders lists the folder ids")
    return chosen


# --- reading messages ------------------------------------------------------------------------


def _unquote(line: bytes) -> bytes:
    """mboxrd quoting: a body line that started with "From " was stored with a ">" in front."""
    return line[1:] if _ESCAPED_FROM.match(line) else line


def _mbox_messages(path: Path) -> Iterator[tuple[int, bytes]]:
    """Yield ``(offset, raw message)`` for each message of an mbox file, separator line removed.

    A message starts at a ``From `` line that carries a time and a year, so a body line such as
    "From then on" is not taken for one. ``>From`` lines (mboxrd quoting) lose one ``>``.
    """
    with path.open("rb") as handle:
        offset, start, lines = 0, None, []
        for line in handle:
            if line.startswith(b"From ") and _FROM_LINE.match(line):
                if start is not None:
                    yield start, b"".join(lines)
                start, lines = offset, []
            elif start is not None:
                lines.append(_unquote(line))
            offset += len(line)
        if start is not None:
            yield start, b"".join(lines)


def _mbox_count(path: Path) -> int:
    count = 0
    with path.open("rb") as handle:
        for line in handle:
            if line.startswith(b"From ") and _FROM_LINE.match(line):
                count += 1
    return count


def _maildir_files(path: Path) -> Iterator[Path]:
    for sub in ("cur", "new"):
        folder = path / sub
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.startswith(".") and not entry.is_symlink() and entry.is_file():
                yield entry


def _maildir_key(file: Path) -> str:
    """A Maildir message's name without its ``:2,FLAGS`` info, which changes when it is read."""
    return file.name.split(":", 1)[0]


def _message_token(headers: bytes) -> str:
    return hashlib.sha256(headers).hexdigest()[:10]


def _split_headers(raw: bytes) -> bytes:
    for sep in (b"\r\n\r\n", b"\n\n"):
        cut = raw.find(sep)
        if cut != -1:
            return raw[:cut]
    return raw


def _messages(folder: Folder) -> Iterator[tuple[str, bytes, str | None]]:
    """Yield ``(message id, raw bytes, maildir flags or None)`` for every message in a folder."""
    if folder.kind == "mbox":
        for offset, raw in _mbox_messages(folder.path):
            yield f"{offset}-{_message_token(_split_headers(raw))}", raw, None
        return
    for file in _maildir_files(folder.path):
        try:
            raw = file.read_bytes()
        except OSError:
            continue
        flags = file.name.split(":2,", 1)[1] if ":2," in file.name else ""
        yield _maildir_key(file), raw, flags


def _find(folder: Folder, message_id: str) -> tuple[bytes, str | None]:
    if folder.kind == "mbox":
        match = re.fullmatch(r"(\d+)-([0-9a-f]{10})", message_id)
        if not match:
            raise LookupFailed(f"{message_id!r} is not a message id from mail_search")
        offset, token = int(match.group(1)), match.group(2)
        with folder.path.open("rb") as handle:
            handle.seek(offset)
            first = handle.readline()
            if not _FROM_LINE.match(first):
                raise LookupFailed("this mbox file changed since the search (no message starts there); search again")
            lines = []
            for line in handle:
                if line.startswith(b"From ") and _FROM_LINE.match(line):
                    break
                lines.append(_unquote(line))
        raw = b"".join(lines)
        if _message_token(_split_headers(raw)) != token:
            raise LookupFailed("this mbox file changed since the search (another message is there now); search again")
        return raw, None
    if not message_id or "/" in message_id or message_id in (".", ".."):
        raise LookupFailed(f"{message_id!r} is not a message id from mail_search")
    for file in _maildir_files(folder.path):
        if _maildir_key(file) == message_id:
            flags = file.name.split(":2,", 1)[1] if ":2," in file.name else ""
            return file.read_bytes(), flags
    raise LookupFailed(f"no message {message_id!r} in folder {folder.id!r} (it may have been moved or deleted)")


def _flat(value: str) -> str:
    return _WS.sub(" ", value.replace("\r", " ").replace("\n", " ")).strip()


def _chunks(pairs) -> str:
    """Join ``decode_header`` pieces, decoding bytes by their charset, else as UTF-8, else cp1252."""
    parts = []
    for chunk, charset in pairs:
        if isinstance(chunk, str):
            parts.append(chunk)
            continue
        label = str(charset) if charset else ""
        for codec in ([label] if label and label != "unknown-8bit" else []) + ["utf-8", "cp1252"]:
            try:
                parts.append(chunk.decode(codec))
                break
            except (LookupError, UnicodeDecodeError):
                continue
        else:
            parts.append(chunk.decode("latin-1"))
    return "".join(parts)


def _decode(value: str) -> str:
    """Decode RFC 2047 encoded words (``=?utf-8?q?...?=``); text that cannot be decoded stays as it is."""
    if "=?" not in value:
        return value
    try:
        return str(make_header(decode_header(value)))
    except LookupError:  # an encoded word with a charset Python does not know
        try:
            return _chunks(decode_header(value))
        except Exception:
            return value
    except Exception:
        return value


def _header(msg, name: str) -> str:
    """A header as text. ``msg`` is parsed with the compat32 policy (raw values) or the default one."""
    try:
        value = msg.get(name)
    except Exception:  # a header the parser cannot decode at all
        value = None
    if value is None:
        return ""
    return _flat(_text(value))


def _text(value) -> str:
    if type(value) is str:  # compat32: the raw value, maybe with encoded words
        return _decode(value)
    if isinstance(value, Header):  # compat32: a header with raw 8-bit bytes (often unlabelled UTF-8)
        try:
            return _chunks(decode_header(value))
        except Exception:
            return str(value)
    return str(value)  # a default-policy header object is already decoded


def _date(msg) -> datetime | None:
    raw = _header(msg, "Date")
    if not raw:
        return None
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when


def _addresses(msg, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:
        value = None
    if value is None:
        return ""
    if type(value) is str:
        raw = _flat(value)
    else:
        raw = _flat(_text(value))  # already decoded (default policy, or raw 8-bit bytes)
    if not raw:
        return ""
    try:
        pairs = getaddresses([raw])  # split before decoding: a decoded name may hold a comma
    except Exception:
        return _decode(raw)
    shown = []
    for name_part, addr in pairs:
        name_part = _decode(name_part)
        if name_part or addr:
            shown.append(f"{name_part} <{addr}>" if name_part and addr else (addr or name_part))
    return ", ".join(shown) or _decode(raw)


class _HTMLText(HTMLParser):
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "table", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "title"):
            self._skip += 1
        elif tag in self._BLOCK:
            self.out.append("\n")
        if tag == "li":
            self.out.append("- ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "title"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLText()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass
    return _tidy("".join(parser.out))


def _tidy(text: str) -> str:
    lines = [_WS.sub(" ", line).strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()


def _part_text(part) -> str:
    try:
        content = part.get_content()
        if isinstance(content, str):
            return content
    except Exception:  # unknown charset, broken encoding, ...
        pass
    payload = part.get_payload(decode=True) or b""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _body(msg: EmailMessage) -> tuple[str, Any]:
    """The message's readable text (plain text preferred, else HTML as text) and the part it came from."""
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
    except Exception:
        part = None
    if part is None:
        if msg.is_multipart() or msg.get_content_maintype() != "text":
            return "", None
        part = msg
    text = _part_text(part)
    if part.get_content_subtype() == "html":
        return html_to_text(text), part
    return _tidy(text), part


def _attachments(msg: EmailMessage, body_part) -> list[dict]:
    found = []
    for part in msg.walk():
        if part is body_part or part.is_multipart():
            continue
        try:
            filename = part.get_filename()
            disposition = part.get_content_disposition()
        except Exception:
            filename, disposition = None, None
        if not filename and disposition != "attachment" and part.get_content_maintype() == "text":
            continue  # another rendering of the text (the HTML of a plain-text body), not a file
        try:
            size = len(part.get_payload(decode=True) or b"")
        except Exception:
            size = None
        found.append({"filename": filename or "", "type": part.get_content_type(), "bytes": size})
    return found


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _terms(query: str) -> list[str]:
    return [_fold(a or b) for a, b in _WORD.findall(query) if (a or b).strip()]


def _day(value: str | None, name: str) -> date | None:
    if value is None:
        return None
    if not _DATE_ARG.match(value):
        raise LookupFailed(f"{name} must be a date written YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise LookupFailed(f"{name} must be a real date written YYYY-MM-DD") from None


def _snippet(text: str, terms: list[str]) -> str:
    flat = _WS.sub(" ", text.replace("\n", " ")).strip()
    if not flat:
        return ""
    folded = _fold(flat)
    at = min((i for i in (folded.find(t) for t in terms) if i != -1), default=-1)
    # NFKD folding can change lengths; fall back to the start when the position does not line up.
    if at == -1 or len(folded) != len(flat):
        at = 0
    start = max(0, at - SNIPPET_CHARS // 3)
    piece = flat[start:start + SNIPPET_CHARS]
    return ("…" if start else "") + piece + ("…" if start + SNIPPET_CHARS < len(flat) else "")


def _labels(msg) -> list[str]:
    raw = _header(msg, "X-Gmail-Labels")  # Google Takeout's mbox export
    return [label.strip() for label in raw.split(",") if label.strip()] if raw else []


def _flag_names(flags: str | None) -> list[str] | None:
    if flags is None:
        return None
    return [_MAILDIR_FLAGS[c] for c in flags if c in _MAILDIR_FLAGS]


# --- tools -----------------------------------------------------------------------------------


def list_folders(folders: dict[str, Folder], problems: list[str]) -> dict:
    rows = []
    for folder in folders.values():
        row: dict[str, Any] = {"id": folder.id, "format": folder.kind}
        try:
            if folder.kind == "mbox":
                row["messages"] = _mbox_count(folder.path)
                row["bytes"] = folder.path.stat().st_size
            else:
                row["messages"] = sum(1 for _ in _maildir_files(folder.path))
        except OSError as exc:
            row["error"] = f"cannot be read: {exc.strerror or exc}"
        rows.append(row)
    result: dict[str, Any] = {"folders": rows}
    if problems:
        result["problems"] = problems
    if not rows:
        result["hint"] = "configure plugins.entries.offline-mail.settings.paths with mbox files or Maildir folders"
    return result


def search(
    folders: dict[str, Folder],
    problems: list[str],
    *,
    query: str | None,
    folder: str | None,
    sender: str | None,
    recipient: str | None,
    message_id: str | None,
    since: str | None,
    until: str | None,
    limit: int,
) -> dict:
    chosen = _select(folders, folder)
    terms = _terms(query) if query else []
    sender_f = _fold(sender) if sender else None
    recipient_f = _fold(recipient) if recipient else None
    wanted_id = message_id.strip().strip("<>").casefold() if message_id else None
    since_d, until_d = _day(since, "since"), _day(until, "until")
    if since_d and until_d and since_d > until_d:
        raise LookupFailed("since is after until")

    header_parser = BytesHeaderParser(policy=email.policy.compat32)  # raw values: much faster
    body_parser = BytesParser(policy=_POLICY)
    best: list[tuple[float, int, dict]] = []  # min-heap of the newest `limit` matches
    scanned = matched = skipped_bodies = 0
    unreadable: list[str] = []
    order = 0
    deadline = time.monotonic() + SEARCH_SECONDS
    stopped: str | None = None
    for current in chosen:
        if stopped:
            break
        try:
            for mid, raw, _flags in _messages(current):
                if time.monotonic() > deadline:
                    stopped = current.id
                    break
                scanned += 1
                head = header_parser.parsebytes(_split_headers(raw) + b"\n\n")
                when = _date(head)
                if since_d and (when is None or when.date() < since_d):
                    continue
                if until_d and (when is None or when.date() > until_d):
                    continue
                if wanted_id is not None and _header(head, "Message-ID").strip("<>").casefold() != wanted_id:
                    continue
                from_text = _addresses(head, "From")
                if sender_f and sender_f not in _fold(from_text):
                    continue
                to_text = _addresses(head, "To")
                cc_text = _addresses(head, "Cc")
                if recipient_f and recipient_f not in _fold(f"{to_text} {cc_text}"):
                    continue
                subject = _header(head, "Subject")
                body = ""
                if terms:
                    header_text = _fold(f"{subject} {from_text} {to_text} {cc_text}")
                    missing = [t for t in terms if t not in header_text]
                    if missing:
                        if len(raw) > MAX_BODY_BYTES:
                            skipped_bodies += 1
                            continue
                        body = _body(body_parser.parsebytes(raw))[0]
                        folded_body = _fold(body)
                        if any(t not in folded_body for t in missing):
                            continue
                matched += 1
                row = {
                    "folder": current.id,
                    "id": mid,
                    "date": when.isoformat() if when else None,
                    "from": from_text,
                    "to": to_text,
                    "subject": subject,
                }
                labels = _labels(head)
                if labels:
                    row["labels"] = labels
                if terms and body:
                    row["snippet"] = _snippet(body, terms)
                order += 1
                key = (when.timestamp() if when else float("-inf"), -order, row)
                if len(best) < limit:
                    heapq.heappush(best, key)
                elif key[:2] > best[0][:2]:
                    heapq.heapreplace(best, key)
        except OSError as exc:
            unreadable.append(f"{current.id}: cannot be read: {exc.strerror or exc}")
    results = [row for _, _, row in sorted(best, key=lambda k: k[:2], reverse=True)]
    out: dict[str, Any] = {"results": results, "matches": matched, "messages_scanned": scanned}
    if stopped:
        out["stopped_early"] = (
            f"stopped after {int(SEARCH_SECONDS)} seconds in folder {stopped!r}; these are the matches in the "
            "messages read so far. Narrow the search with folder, since/until or sender to cover the rest"
        )
    if matched > len(results):
        out["note"] = f"showing the newest {len(results)} of {matched} matches; narrow the search or raise limit"
    if skipped_bodies:
        out["skipped_bodies"] = (
            f"{skipped_bodies} messages over {MAX_BODY_BYTES // (1024 * 1024)} MB were matched on their headers only")
    if unreadable or problems:
        out["problems"] = problems + unreadable
    return out


def read(folders: dict[str, Folder], folder_id: str, message_id: str, offset: int | None, limit_chars: int) -> dict:
    if folder_id not in folders:
        raise LookupFailed(f"no folder {folder_id!r}; mail_folders lists the folder ids")
    folder = folders[folder_id]
    try:
        raw, flags = _find(folder, message_id)
    except OSError as exc:
        raise LookupFailed(f"{folder_id}: cannot be read: {exc.strerror or exc}") from None
    head = BytesHeaderParser(policy=email.policy.compat32).parsebytes(_split_headers(raw) + b"\n\n")
    msg = BytesParser(policy=_POLICY).parsebytes(raw)
    text, body_part = _body(msg) if len(raw) <= MAX_BODY_BYTES else ("", None)
    start = offset or 0
    if start > len(text):
        raise LookupFailed(f"offset {start} is past the end of the text ({len(text)} characters)")
    piece = text[start:start + limit_chars]
    when = _date(head)
    result: dict[str, Any] = {
        "folder": folder.id,
        "id": message_id,
        "date": when.isoformat() if when else None,
        "from": _addresses(head, "From"),
        "to": _addresses(head, "To"),
        "cc": _addresses(head, "Cc"),
        "subject": _header(head, "Subject"),
        "message_id": _header(head, "Message-ID"),
        "in_reply_to": _header(head, "In-Reply-To"),
        "text": piece,
        "chars": len(text),
        "offset": start,
    }
    if not result["cc"]:
        del result["cc"]
    if not result["in_reply_to"]:
        del result["in_reply_to"]
    labels = _labels(head)
    if labels:
        result["labels"] = labels
    flag_names = _flag_names(flags)
    if flag_names is not None:
        result["flags"] = flag_names
    if start + limit_chars < len(text):
        result["next_offset"] = start + limit_chars
    if len(raw) > MAX_BODY_BYTES:
        result["note"] = f"message is over {MAX_BODY_BYTES // (1024 * 1024)} MB; only its headers are read"
    elif not text and body_part is None:
        result["note"] = "this message has no plain-text or HTML part"
    if start == 0:
        attachments = _attachments(msg, body_part) if len(raw) <= MAX_BODY_BYTES else []
        if attachments:
            result["attachments"] = attachments
    return result
