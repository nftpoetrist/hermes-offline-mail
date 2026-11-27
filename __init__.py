"""Offline mail for Hermes: list, search and read local mail archives (mbox files and Maildir folders).

Configure ``plugins.entries.offline-mail.settings.paths`` with mbox files, Maildir folders or folders
holding them (see README.md). The plugin registers three fixed tools, ``mail_folders``,
``mail_search`` and ``mail_read``. They are offered to the model only while at least one path is
configured. Everything is read in place with the standard library; nothing is written and nothing
goes over the network.
"""
from __future__ import annotations

import json
import logging

from . import archive, schemas

logger = logging.getLogger(__name__)

TOOLSET = "offline_mail"


def _json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error(message: str) -> str:
    return _json({"error": message})


def _optional_text(args: dict, key: str, hint: str):
    value = args.get(key)
    if value is None:
        return None, None
    if not isinstance(value, str) or not value.strip():
        return None, _error(f"{key} must be {hint}")
    return value.strip(), None


def register(ctx):
    def settings():
        paths = archive.configured_paths(ctx.get_config("paths", default=[]))
        if not paths:
            raise archive.SettingsError(
                "no mail archive paths are configured (plugins.entries.offline-mail.settings.paths)")
        return paths, archive.max_chars(ctx.get_config("max_chars", default=None))

    def folders():
        paths, limit_chars = settings()
        found, problems = archive.discover(paths)
        return found, problems, limit_chars

    def run(name, work):
        try:
            return _json(work())
        except (archive.SettingsError, archive.LookupFailed) as exc:
            return _error(str(exc))
        except Exception as exc:
            logger.warning("%s failed: %s", name, exc)
            return _error(f"{name} failed: {exc}")

    def list_folders(args: dict, **kwargs) -> str:
        def work():
            found, problems, _ = folders()
            return archive.list_folders(found, problems)
        return run("mail_folders", work)

    def search(args: dict, **kwargs) -> str:
        values = {}
        for key, hint in (
            ("query", "words to look for"),
            ("folder", "a folder id from mail_folders"),
            ("sender", "text of a sender's name or address"),
            ("recipient", "text of a recipient's name or address"),
            ("since", "a date written YYYY-MM-DD"),
            ("until", "a date written YYYY-MM-DD"),
            ("message_id", "a Message-ID"),
        ):
            values[key], problem = _optional_text(args, key, hint)
            if problem:
                return problem
        if not any(values.values()):
            return _error("give query or at least one filter (folder, sender, recipient, since, until, message_id)")
        limit = args.get("limit", 10)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            return _error("limit must be an integer from 1 to 50")

        def work():
            found, problems, _ = folders()
            return archive.search(found, problems, limit=limit, **values)
        return run("mail_search", work)

    def read(args: dict, **kwargs) -> str:
        folder, message_id = args.get("folder"), args.get("id")
        if not isinstance(folder, str) or not folder.strip():
            return _error("folder is required (a folder id from mail_folders or mail_search)")
        if not isinstance(message_id, str) or not message_id.strip():
            return _error("id is required (a message id from mail_search)")
        offset = args.get("offset")
        if offset is not None and (not isinstance(offset, int) or isinstance(offset, bool) or offset < 0):
            return _error("offset must be a non-negative integer")

        def work():
            found, _problems, limit_chars = folders()
            return archive.read(found, folder.strip(), message_id.strip(), offset, limit_chars)
        return run("mail_read", work)

    def available() -> bool:
        try:
            return bool(settings()[0])
        except archive.SettingsError:
            return False

    for name, schema, handler, description in (
        ("mail_folders", schemas.MAIL_FOLDERS, list_folders, "List local mail archive folders"),
        ("mail_search", schemas.MAIL_SEARCH, search, "Search local mail archives"),
        ("mail_read", schemas.MAIL_READ, read, "Read a message from a local mail archive"),
    ):
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=handler,
                          check_fn=available, description=description)
