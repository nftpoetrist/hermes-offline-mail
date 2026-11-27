"""End-to-end tests against mail archives laid out the way mail programs write them.

The fixtures build a Thunderbird profile (extensionless mbox folders, ``.msf`` summaries, ``.sbd``
subfolders, an empty folder), a Google Takeout mbox with ``X-Gmail-Labels``, and Maildirs in both the
nested (mbsync, notmuch) and the Maildir++ (Dovecot) layout. The messages carry what real mail has:
quoted-printable and base64 bodies, RFC 2047 encoded headers, unlabelled 8-bit UTF-8 headers, an
HTML-only message with scripts, attachments, an unknown charset, a message without a Date, a body
line starting with "From" that was never quoted, and an mboxrd-quoted ">From" line. Set
``OFFLINE_MAIL_REAL`` to real archives (paths separated like PATH) to also run against real mail.
"""
import base64
import hashlib
import importlib
import json
import os
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PDF = b"%PDF-1.4\n" + bytes(range(256)) * 4


def _msg(*, sender, to, subject, date, body, message_id, extra=b"", cc=None, content=None):
    """One RFC 5322 message as bytes with LF line ends, the way mbox files store them."""
    lines = [
        b"From: " + sender,
        b"To: " + to,
    ]
    if cc:
        lines.append(b"Cc: " + cc)
    lines.append(b"Subject: " + subject)
    if date:
        lines.append(b"Date: " + date)
    lines.append(b"Message-ID: " + message_id)
    lines.append(b"MIME-Version: 1.0")
    if extra:
        lines.append(extra)
    lines.append(content or b'Content-Type: text/plain; charset="us-ascii"')
    return b"\n".join(lines) + b"\n\n" + body


PLAIN = _msg(
    sender=b"Ada Lovelace <ada@example.org>",
    to=b"Charles Babbage <charles@example.org>",
    cc=b'"Somerville, Mary" <mary@example.org>',
    subject=b"Notes on the Analytical Engine",
    date=b"Mon, 01 Jan 2024 09:30:00 +0000",
    message_id=b"<notes-1@example.org>",
    body=b"Dear Charles,\n\nThe engine might compose elaborate pieces of music.\n\n"
    b"From then on I will keep the notes in this folder.\n"
    b">From the earlier letter: the cards are ready.\n\nAda\n",
)

REPLY = _msg(
    sender=b"Charles Babbage <charles@example.org>",
    to=b"Ada Lovelace <ada@example.org>",
    subject=b"Re: Notes on the Analytical Engine",
    date=b"Tue, 02 Jan 2024 18:05:00 +0100",
    message_id=b"<notes-2@example.org>",
    extra=b"In-Reply-To: <notes-1@example.org>",
    body=b"Ada,\n\nMusic! Splendid. I enclose the drawings.\n\nCharles\n",
)

QP_UTF8 = _msg(
    sender=b"=?utf-8?q?Jo=C3=A3o_Gon=C3=A7alves?= <joao@example.pt>",
    to=b"ada@example.org",
    subject=b"=?utf-8?b?Q2Fmw6kgbm8gUG9ydG8=?=",  # "Café no Porto"
    date=b"Wed, 10 Jan 2024 12:00:00 +0000",
    message_id=b"<porto@example.pt>",
    extra=b"Content-Transfer-Encoding: quoted-printable",
    content=b'Content-Type: text/plain; charset="utf-8"',
    body=b"Ol=C3=A1 Ada,\n\nO caf=C3=A9 da esquina abre =C3=A0s oito. A reuni=C3=A3o =\n"
    b"fica para quinta-feira.\n",
)

RAW_8BIT = _msg(
    sender="Zoë Müller <zoe@example.de>".encode(),
    to=b"ada@example.org",
    subject="Grüße aus München".encode(),  # unlabelled UTF-8 bytes in a header
    date=b"Thu, 11 Jan 2024 07:15:00 +0100",
    message_id=b"<munich@example.de>",
    content=b'Content-Type: text/plain; charset="utf-8"\nContent-Transfer-Encoding: 8bit',
    body="Viele Grüße, und bis bald im Café.\n".encode(),
)

HTML_ONLY = _msg(
    sender=b"Newsletter <news@example.com>",
    to=b"ada@example.org",
    subject=b"Weekly digest",
    date=b"Fri, 12 Jan 2024 06:00:00 +0000",
    message_id=b"<digest@example.com>",
    content=b'Content-Type: text/html; charset="utf-8"',
    body=b"<html><head><title>x</title><style>p{color:red}</style></head><body>"
    b"<h1>This week</h1><p>The <b>difference engine</b> exhibit opens.</p>"
    b"<script>steal()</script><ul><li>Lectures</li><li>Workshops</li></ul></body></html>\n",
)

ATTACHED = _msg(
    sender=b"Charles Babbage <charles@example.org>",
    to=b"Ada Lovelace <ada@example.org>",
    subject=b"Drawings",
    date=b"Sat, 13 Jan 2024 10:00:00 +0000",
    message_id=b"<drawings@example.org>",
    content=b'Content-Type: multipart/mixed; boundary="XYZ"',
    body=b"--XYZ\nContent-Type: multipart/alternative; boundary=\"ALT\"\n\n"
    b"--ALT\nContent-Type: text/plain; charset=us-ascii\n\nThe drawings of the mill are attached.\n"
    b"--ALT\nContent-Type: text/html; charset=us-ascii\n\n<p>The drawings of the <i>mill</i> are attached.</p>\n"
    b"--ALT--\n"
    b"--XYZ\nContent-Type: application/pdf; name=\"mill.pdf\"\nContent-Disposition: attachment; filename=\"mill.pdf\"\n"
    b"Content-Transfer-Encoding: base64\n\n" + base64.encodebytes(PDF) +
    b"--XYZ\nContent-Type: image/png\nContent-Transfer-Encoding: base64\n\n" + base64.encodebytes(b"\x89PNG" + b"0" * 60) +
    b"--XYZ--\n",
)

UNKNOWN_CHARSET = _msg(
    sender=b"Old System <old@example.net>",
    to=b"ada@example.org",
    subject=b"=?x-unknown?q?broken?= header",
    date=None,  # no Date header at all
    message_id=b"<old@example.net>",
    content=b'Content-Type: text/plain; charset="x-no-such-charset"',
    body=b"Legacy text about punched cards.\n",
)

TAKEOUT = _msg(
    sender=b"Mary Somerville <mary@example.org>",
    to=b"ada@example.org",
    subject=b"Lecture tickets",
    date=b"Mon, 15 Jan 2024 14:00:00 +0000",
    message_id=b"<tickets@example.org>",
    extra=b"X-GM-THRID: 1788000000000000001\nX-Gmail-Labels: Inbox,Important,Opened",
    body=b"Two tickets for the Royal Institution lecture.\n",
)


def _mbox(path: Path, messages, from_lines=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    out = []
    for i, raw in enumerate(messages):
        sep = (from_lines or [])[i] if from_lines else f"From sender{i}@example.org Mon Jan  1 00:00:0{i % 10} 2024".encode()
        out.append(sep + b"\n" + raw + (b"" if raw.endswith(b"\n") else b"\n") + b"\n")
    path.write_bytes(b"".join(out))
    return path


def _maildir(path: Path, files):
    for sub in ("cur", "new", "tmp"):
        (path / sub).mkdir(parents=True, exist_ok=True)
    for (sub, name), raw in files.items():
        (path / sub / name).write_bytes(raw.replace(b"\n", b"\r\n"))  # Maildir files often use CRLF
    return path


@pytest.fixture(scope="module")
def mail_dir(tmp_path_factory):
    root = tmp_path_factory.mktemp("archives")
    tb = root / "Mail"
    _mbox(tb / "Local Folders" / "Inbox", [PLAIN, QP_UTF8, HTML_ONLY], from_lines=[
        b"From - Mon Jan 01 09:30:00 2024", b"From - Wed Jan 10 12:00:00 2024", b"From - Fri Jan 12 06:00:00 2024"])
    (tb / "Local Folders" / "Inbox.msf").write_text("// summary file, not mail\n")
    _mbox(tb / "Local Folders" / "Inbox.sbd" / "Lists", [RAW_8BIT, UNKNOWN_CHARSET])
    (tb / "Local Folders" / "Inbox.sbd" / "Lists.msf").write_text("// summary\n")
    (tb / "Local Folders" / "Trash").write_bytes(b"")
    (tb / "Local Folders" / "Trash.msf").write_text("// summary\n")
    (tb / "Local Folders" / "Unrelated").write_bytes(b"")  # empty file without a summary: not a folder
    (tb / "Local Folders" / "notes.txt").write_text("From my desk: not a mailbox\n")
    (tb / "Local Folders" / "panacea.dat").write_text("From x Mon Jan  1 00:00:00 2024\n")
    _mbox(root / "Takeout" / "Mail" / "All mail Including Spam and Trash.mbox", [TAKEOUT, ATTACHED], from_lines=[
        b"From 1788000000000000001@xxx Mon Jan 15 14:00:00 +0000 2024",
        b"From 1788000000000000002@xxx Sat Jan 13 10:00:00 +0000 2024"])
    maildir = root / "Maildir"
    _maildir(maildir / "INBOX", {("cur", "1704099000.M1P1.host:2,RS"): REPLY,
                                 ("new", "1705100000.M2P2.host"): ATTACHED})
    _maildir(maildir / ".Sent", {("cur", "1704200000.M3P3.host:2,S"): PLAIN})
    (maildir / "INBOX" / "tmp" / "1705100001.M9P9.host").write_bytes(b"partial delivery")
    (maildir / "INBOX" / "cur" / ".hidden").write_bytes(b"not mail")
    elsewhere = root / "elsewhere"
    _mbox(elsewhere / "secret", [TAKEOUT])
    _maildir(elsewhere / "Private", {("cur", "1704300000.M4P4.host:2,S"): TAKEOUT})
    (maildir / "linked").symlink_to(elsewhere, target_is_directory=True)
    (maildir / "linked-maildir").symlink_to(elsewhere / "Private", target_is_directory=True)
    return root


@pytest.fixture(scope="module")
def plugin():
    sys.path.insert(0, str(ROOT.parent))
    try:
        return importlib.import_module(ROOT.name)
    finally:
        sys.path.remove(str(ROOT.parent))


@pytest.fixture(scope="module")
def archive(plugin):
    return importlib.import_module(f"{ROOT.name}.archive")


class _Ctx:
    """The slice of Hermes's PluginContext this plugin uses."""

    def __init__(self, settings):
        self.settings, self.tools = settings, {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_tool(self, **kw):
        self.tools[kw["name"]] = kw


def _tools(plugin, settings):
    ctx = _Ctx(settings)
    plugin.register(ctx)
    return ctx.tools


def _run(tool, args):
    return json.loads(tool["handler"](args))


@pytest.fixture
def tools(plugin, mail_dir):
    return _tools(plugin, {"paths": [str(mail_dir / "Mail"), str(mail_dir / "Takeout" / "Mail"), str(mail_dir / "Maildir")]})


def _ids(result):
    return [(r["folder"], r["subject"]) for r in result["results"]]


def test_registers_exactly_the_declared_tools(plugin):
    manifest = (ROOT / "plugin.yaml").read_text()
    registered = _tools(plugin, {})
    assert sorted(registered) == ["mail_folders", "mail_read", "mail_search"]
    for name in registered:
        assert f"  - {name}" in manifest
        assert registered[name]["toolset"] == "offline_mail"


def test_tools_are_offered_only_while_paths_are_configured(plugin, mail_dir):
    assert not _tools(plugin, {})["mail_search"]["check_fn"]()
    assert _tools(plugin, {"paths": [str(mail_dir / "Maildir")]})["mail_search"]["check_fn"]()
    assert "no mail archive paths" in _run(_tools(plugin, {})["mail_folders"], {})["error"]


def test_folders_are_found_and_named_as_mail_programs_show_them(tools):
    listed = _run(tools["mail_folders"], {})
    assert "problems" not in listed
    rows = {f["id"]: f for f in listed["folders"]}
    assert sorted(rows) == [
        "Mail/All mail Including Spam and Trash.mbox",
        "Mail/Local Folders/Inbox",
        "Mail/Local Folders/Inbox/Lists",
        "Mail/Local Folders/Trash",
        "Maildir/.Sent",
        "Maildir/INBOX",
    ]
    assert rows["Mail/Local Folders/Inbox"] == {"id": "Mail/Local Folders/Inbox", "format": "mbox", "messages": 3,
                                                 "bytes": rows["Mail/Local Folders/Inbox"]["bytes"]}
    assert rows["Mail/Local Folders/Trash"]["messages"] == 0
    assert rows["Maildir/INBOX"] == {"id": "Maildir/INBOX", "format": "maildir", "messages": 2}
    assert rows["Mail/All mail Including Spam and Trash.mbox"]["messages"] == 2


def test_symlinks_are_not_followed_out_of_a_configured_folder(tools):
    listed = _run(tools["mail_folders"], {})
    assert not any("linked" in f["id"] or "secret" in f["id"] or "Private" in f["id"] for f in listed["folders"])


def test_a_configured_mbox_file_or_maildir_is_one_folder(plugin, mail_dir):
    tools = _tools(plugin, {"paths": [str(mail_dir / "Maildir" / "INBOX"),
                                      str(mail_dir / "Mail" / "Local Folders" / "Inbox")]})
    assert [f["id"] for f in _run(tools["mail_folders"], {})["folders"]] == ["INBOX", "Inbox"]


def test_thunderbirds_maildir_store_without_new_is_a_maildir(plugin, tmp_path):
    folder = tmp_path / "Mail" / "Local Folders" / "Inbox"
    (folder / "cur").mkdir(parents=True)
    (folder / "tmp").mkdir()
    (folder / "cur" / "1704099000.eml").write_bytes(REPLY)
    tools = _tools(plugin, {"paths": [str(tmp_path / "Mail")]})
    assert _run(tools["mail_folders"], {})["folders"] == [
        {"id": "Mail/Local Folders/Inbox", "format": "maildir", "messages": 1}]


def test_folders_are_scanned_only_down_to_the_depth_limit(plugin, archive, tmp_path, monkeypatch):
    _mbox(tmp_path / "Mail" / "a" / "b" / "c" / "deep", [PLAIN])
    _mbox(tmp_path / "Mail" / "a" / "shallow", [REPLY])
    tools = _tools(plugin, {"paths": [str(tmp_path / "Mail")]})
    assert [f["id"] for f in _run(tools["mail_folders"], {})["folders"]] == ["Mail/a/shallow", "Mail/a/b/c/deep"]
    monkeypatch.setattr(archive, "MAX_DEPTH", 2)
    assert [f["id"] for f in _run(tools["mail_folders"], {})["folders"]] == ["Mail/a/shallow"]


def test_missing_and_unusable_paths_are_reported(plugin, mail_dir, tmp_path):
    (tmp_path / "empty").mkdir()
    tools = _tools(plugin, {"paths": [str(tmp_path / "nope"), str(mail_dir / "Mail" / "Local Folders" / "notes.txt"),
                                      str(tmp_path / "empty"), str(mail_dir / "Maildir" / "INBOX")]})
    listed = _run(tools["mail_folders"], {})
    assert [f["id"] for f in listed["folders"]] == ["INBOX"]
    problems = " | ".join(listed["problems"])
    assert "nope: no such file or folder" in problems
    assert "notes.txt: not an mbox file" in problems
    assert "empty: no mbox files or Maildir folders" in problems


def test_search_matches_headers_and_decoded_body_text(tools):
    by_subject = _ids(_run(tools["mail_search"], {"query": "analytical engine"}))
    assert by_subject[0] == ("Maildir/INBOX", "Re: Notes on the Analytical Engine")  # newest first
    # Two copies with the same date (sent copy and inbox copy) follow in the order of settings.paths.
    assert by_subject[1:] == [("Mail/Local Folders/Inbox", "Notes on the Analytical Engine"),
                              ("Maildir/.Sent", "Notes on the Analytical Engine")]
    in_body = _run(tools["mail_search"], {"query": "elaborate music"})
    assert {r["folder"] for r in in_body["results"]} == {"Maildir/.Sent", "Mail/Local Folders/Inbox"}
    assert "elaborate pieces of music" in in_body["results"][0]["snippet"]
    quoted_printable = _run(tools["mail_search"], {"query": "quinta-feira"})
    assert _ids(quoted_printable) == [("Mail/Local Folders/Inbox", "Café no Porto")]
    assert quoted_printable["results"][0]["from"] == "João Gonçalves <joao@example.pt>"


def test_search_ignores_case_and_accents_and_reads_8bit_headers(tools):
    assert _ids(_run(tools["mail_search"], {"query": "CAFE NO PORTO"})) == [("Mail/Local Folders/Inbox", "Café no Porto")]
    assert _ids(_run(tools["mail_search"], {"query": "goncalves"})) == [("Mail/Local Folders/Inbox", "Café no Porto")]
    munich = _run(tools["mail_search"], {"query": "grusse munchen"})
    assert _ids(munich) == [("Mail/Local Folders/Inbox/Lists", "Grüße aus München")]
    assert munich["results"][0]["from"] == "Zoë Müller <zoe@example.de>"


def test_every_word_must_match_and_quoted_phrases_stay_together(tools):
    assert _run(tools["mail_search"], {"query": "engine nonexistentword"})["results"] == []
    assert _ids(_run(tools["mail_search"], {"query": '"difference engine"'})) == [
        ("Mail/Local Folders/Inbox", "Weekly digest")]
    assert _run(tools["mail_search"], {"query": '"engine difference"'})["results"] == []


def test_html_only_mail_is_searched_as_text_without_scripts(tools):
    assert _ids(_run(tools["mail_search"], {"query": "workshops"})) == [("Mail/Local Folders/Inbox", "Weekly digest")]
    assert _run(tools["mail_search"], {"query": "steal"})["results"] == []


def test_filters_narrow_by_sender_recipient_dates_and_message_id(tools):
    from_charles = _run(tools["mail_search"], {"sender": "babbage"})
    assert {r["subject"] for r in from_charles["results"]} == {"Re: Notes on the Analytical Engine", "Drawings"}
    assert from_charles["matches"] == 3  # Drawings is in the Takeout mbox and in the Maildir
    to_mary = _run(tools["mail_search"], {"recipient": "somerville"})
    assert {r["subject"] for r in to_mary["results"]} == {"Notes on the Analytical Engine"}
    dated = _run(tools["mail_search"], {"since": "2024-01-11", "until": "2024-01-12"})
    assert [r["subject"] for r in dated["results"]] == ["Weekly digest", "Grüße aus München"]
    reply_parent = _run(tools["mail_search"], {"message_id": "<notes-1@example.org>"})
    assert {r["folder"] for r in reply_parent["results"]} == {"Maildir/.Sent", "Mail/Local Folders/Inbox"}


def test_folder_filter_takes_an_id_or_a_parent(tools):
    only_lists = _run(tools["mail_search"], {"folder": "Mail/Local Folders/Inbox/Lists"})
    assert {r["subject"] for r in only_lists["results"]} == {"Grüße aus München", "broken header"}
    under_local = _run(tools["mail_search"], {"folder": "Mail/Local Folders"})
    assert {r["folder"] for r in under_local["results"]} == {"Mail/Local Folders/Inbox", "Mail/Local Folders/Inbox/Lists"}
    assert _run(tools["mail_search"], {"folder": "Mail/Local"})["error"].startswith("no folder 'Mail/Local'")


def test_newest_first_with_limit_and_a_count_of_the_rest(tools):
    result = _run(tools["mail_search"], {"query": "ada", "limit": 2})
    assert [r["date"][:10] for r in result["results"]] == ["2024-01-15", "2024-01-13"]
    assert result["matches"] > 2 and "showing the newest 2" in result["note"]
    undated = _run(tools["mail_search"], {"query": "punched cards"})
    assert undated["results"][0]["date"] is None


def test_a_from_line_in_a_body_does_not_split_the_message(tools, mail_dir):
    listed = {f["id"]: f["messages"] for f in _run(tools["mail_folders"], {})["folders"]}
    assert listed["Mail/Local Folders/Inbox"] == 3
    hit = _run(tools["mail_search"], {"query": "keep the notes", "folder": "Mail/Local Folders/Inbox"})["results"][0]
    text = _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"]})["text"]
    assert "From then on I will keep the notes" in text
    assert "\nFrom the earlier letter" in text  # mboxrd quoting removed
    assert text.rstrip().endswith("Ada")


def test_read_returns_headers_text_and_attachment_list(tools):
    takeout = "Mail/All mail Including Spam and Trash.mbox"
    hit = _run(tools["mail_search"], {"query": "drawings mill", "folder": takeout})["results"][0]
    msg = _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"]})
    assert msg["subject"] == "Drawings"
    assert msg["from"] == "Charles Babbage <charles@example.org>"
    assert msg["message_id"] == "<drawings@example.org>"
    assert msg["text"] == "The drawings of the mill are attached."
    assert msg["attachments"] == [{"filename": "mill.pdf", "type": "application/pdf", "bytes": len(PDF)},
                                  {"filename": "", "type": "image/png", "bytes": 64}]  # an unnamed inline image too
    assert "PDF" not in msg["text"]


def test_read_shows_gmail_labels_reply_headers_and_maildir_flags(tools):
    takeout = _run(tools["mail_search"], {"query": "tickets"})["results"][0]
    assert takeout["labels"] == ["Inbox", "Important", "Opened"]
    reply = _run(tools["mail_search"], {"query": "splendid"})["results"][0]
    msg = _run(tools["mail_read"], {"folder": reply["folder"], "id": reply["id"]})
    assert msg["in_reply_to"] == "<notes-1@example.org>"
    assert msg["flags"] == ["replied", "seen"]
    assert msg["date"] == "2024-01-02T18:05:00+01:00"
    unseen = _run(tools["mail_search"], {"folder": "Maildir/INBOX", "query": "drawings"})["results"][0]
    assert _run(tools["mail_read"], {"folder": unseen["folder"], "id": unseen["id"]})["flags"] == []


def test_html_is_read_as_text(tools):
    hit = _run(tools["mail_search"], {"query": "digest"})["results"][0]
    text = _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"]})["text"]
    assert text == "This week\n\nThe difference engine exhibit opens.\n\n- Lectures\n\n- Workshops"


def test_an_unknown_charset_still_reads(tools):
    hit = _run(tools["mail_search"], {"query": "punched"})["results"][0]
    msg = _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"]})
    assert msg["text"] == "Legacy text about punched cards."
    assert msg["date"] is None
    assert msg["subject"] == "broken header"


def test_long_messages_are_read_in_parts_that_join_up(plugin, tmp_path):
    body = "".join(f"Line {i}: " + "word " * 30 + "\n" for i in range(300)).encode()
    long_msg = _msg(sender=b"a@example.org", to=b"b@example.org", subject=b"Long", date=b"Mon, 01 Jan 2024 00:00:00 +0000",
                    message_id=b"<long@example.org>", body=body)
    _mbox(tmp_path / "long", [long_msg])
    tools = _tools(plugin, {"paths": [str(tmp_path / "long")], "max_chars": 5000})
    hit = _run(tools["mail_search"], {"query": "long"})["results"][0]
    parts, offset = [], 0
    while offset is not None:
        part = _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"], "offset": offset})
        assert len(part["text"]) <= 5000
        assert ("attachments" in part) is False
        parts.append(part["text"])
        offset = part.get("next_offset")
    expected = "\n".join(line.rstrip() for line in body.decode().strip().split("\n"))  # trailing spaces dropped
    assert "".join(parts) == expected
    assert len(parts) == -(-len(expected) // 5000)


def test_a_stale_mbox_id_is_refused_after_the_file_changes(plugin, tmp_path):
    path = _mbox(tmp_path / "box", [PLAIN, REPLY])
    tools = _tools(plugin, {"paths": [str(path)]})
    hit = _run(tools["mail_search"], {"query": "splendid"})["results"][0]
    assert _run(tools["mail_read"], {"folder": "box", "id": hit["id"]})["subject"].startswith("Re:")
    _mbox(path, [PLAIN, TAKEOUT])  # the reply was deleted; another message now starts at its offset
    error = _run(tools["mail_read"], {"folder": "box", "id": hit["id"]})["error"]
    assert "another message is there now" in error
    _mbox(path, [REPLY, PLAIN])  # a mail program compacted or rewrote the folder
    assert "changed since the search" in _run(tools["mail_read"], {"folder": "box", "id": hit["id"]})["error"]
    _mbox(path, [PLAIN])  # the message was deleted and the folder compacted: nothing starts at that offset
    assert "no message starts there" in _run(tools["mail_read"], {"folder": "box", "id": hit["id"]})["error"]


def test_a_maildir_id_survives_a_mail_program_changing_the_flags(plugin, tmp_path):
    box = _maildir(tmp_path / "INBOX", {("new", "1705100000.M2P2.host"): REPLY})
    tools = _tools(plugin, {"paths": [str(box)]})
    hit = _run(tools["mail_search"], {"query": "splendid"})["results"][0]
    assert hit["id"] == "1705100000.M2P2.host"
    (box / "new" / hit["id"]).rename(box / "cur" / f"{hit['id']}:2,S")  # the user read it in mutt
    msg = _run(tools["mail_read"], {"folder": "INBOX", "id": hit["id"]})
    assert msg["subject"].startswith("Re:") and msg["flags"] == ["seen"]


@pytest.mark.parametrize("args, message", [
    ({"folder": "Maildir/INBOX"}, "id is required"),
    ({"id": "x"}, "folder is required"),
    ({"folder": "nope", "id": "x"}, "no folder 'nope'"),
    ({"folder": "Maildir/INBOX", "id": "../../etc/passwd"}, "not a message id"),
    ({"folder": "Maildir/INBOX", "id": "1700000000.missing"}, "no message"),
    ({"folder": "Mail/Local Folders/Inbox", "id": "12"}, "not a message id"),
    ({"folder": "Mail/Local Folders/Inbox", "id": "5-0123456789"}, "changed since the search"),
    ({"folder": "Maildir/INBOX", "id": "x", "offset": -1}, "offset must be"),
])
def test_read_errors_are_reported_not_raised(tools, args, message):
    assert message in _run(tools["mail_read"], args)["error"]


@pytest.mark.parametrize("args, message", [
    ({}, "give query or at least one filter"),
    ({"query": "  "}, "query must be"),
    ({"query": "x", "limit": 0}, "limit must be"),
    ({"query": "x", "limit": True}, "limit must be"),
    ({"query": "x", "since": "2024-1-1"}, "YYYY-MM-DD"),
    ({"query": "x", "until": "2024-02-30"}, "real date"),
    ({"query": "x", "since": "2024-02-01", "until": "2024-01-01"}, "since is after until"),
])
def test_search_errors_are_reported_not_raised(tools, args, message):
    assert message in _run(tools["mail_search"], args)["error"]


@pytest.mark.parametrize("settings, message", [
    ({"paths": "  "}, "settings.paths must be"),
    ({"paths": [3]}, "settings.paths must be"),
    ({"paths": ["/x"], "max_chars": 10}, "settings.max_chars must be"),
])
def test_invalid_settings_are_reported(plugin, settings, message):
    assert message in _run(_tools(plugin, settings)["mail_folders"], {})["error"]


def test_a_search_stops_at_its_time_budget_and_says_so(tools, archive, monkeypatch):
    monkeypatch.setattr(archive, "SEARCH_SECONDS", -1.0)
    result = _run(tools["mail_search"], {"query": "engine"})
    assert result["results"] == [] and result["messages_scanned"] == 0
    assert "stopped after" in result["stopped_early"]


def test_very_large_messages_are_matched_on_headers_only(tools, archive, monkeypatch):
    monkeypatch.setattr(archive, "MAX_BODY_BYTES", 600)
    big = _run(tools["mail_search"], {"query": "drawings", "folder": "Maildir/INBOX"})
    # The large message still matches on its subject; the small reply matches in its body.
    assert [r["subject"] for r in big["results"]] == ["Drawings", "Re: Notes on the Analytical Engine"]
    assert _run(tools["mail_search"], {"query": "mill", "folder": "Maildir/INBOX"})["results"] == []
    assert "matched on their headers only" in _run(tools["mail_search"], {"query": "mill"})["skipped_bodies"]
    msg = _run(tools["mail_read"], {"folder": "Maildir/INBOX", "id": big["results"][0]["id"]})
    assert msg["subject"] == "Drawings" and "attachments" not in msg
    assert msg["text"] == "" and "only its headers are read" in msg["note"]


def _snapshot(folder):
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(Path(folder).rglob("*")) if p.is_file() and not p.is_symlink()}


def test_nothing_is_written_renamed_or_marked_as_read(tools, mail_dir):
    before = _snapshot(mail_dir)
    names_before = sorted(str(p) for p in mail_dir.rglob("*"))
    _run(tools["mail_folders"], {})
    for hit in _run(tools["mail_search"], {"query": "a", "limit": 50})["results"] + \
            _run(tools["mail_search"], {"since": "2000-01-01", "limit": 50})["results"]:
        assert "error" not in _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"]})
    assert sorted(str(p) for p in mail_dir.rglob("*")) == names_before  # new/ mail stays in new/, no :2,S added
    assert _snapshot(mail_dir) == before


def test_each_profile_sees_only_its_own_paths(plugin, mail_dir):
    first = _tools(plugin, {"paths": [str(mail_dir / "Maildir")]})
    second = _tools(plugin, {"paths": [str(mail_dir / "Takeout" / "Mail")]})
    assert {r["folder"] for r in _run(first["mail_search"], {"query": "drawings"})["results"]} == {"Maildir/INBOX"}
    assert {r["folder"] for r in _run(second["mail_search"], {"query": "drawings"})["results"]} == \
        {"Mail/All mail Including Spam and Trash.mbox"}
    assert {r["folder"] for r in _run(first["mail_search"], {"query": "drawings"})["results"]} == {"Maildir/INBOX"}


def test_nothing_goes_over_the_network(tools, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the plugin opened a network socket")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    assert _run(tools["mail_folders"], {})["folders"]
    hit = _run(tools["mail_search"], {"query": "engine"})["results"][0]
    assert _run(tools["mail_read"], {"folder": hit["folder"], "id": hit["id"]})["text"]


@pytest.mark.skipif(not os.environ.get("OFFLINE_MAIL_REAL"), reason="set OFFLINE_MAIL_REAL to real mail archives")
def test_real_world_archives(plugin, archive):
    """Every message of every real folder reads, and searching for its own subject finds it.

    ``OFFLINE_MAIL_REAL`` holds one or more paths (separated like PATH) to mbox files, Maildirs or
    folders of them. The files must be unchanged afterwards.
    """
    paths = [p for p in os.environ["OFFLINE_MAIL_REAL"].split(os.pathsep) if p]
    tools = _tools(plugin, {"paths": paths})
    listed = _run(tools["mail_folders"], {})
    assert listed["folders"], listed
    before = {p: _snapshot(p) if Path(p).is_dir() else _snapshot(Path(p).parent) for p in paths}
    report = []
    folders, _ = archive.discover([Path(p) for p in paths])
    for row in listed["folders"]:
        stats = {"folder": row["id"], "messages": row["messages"], "read": 0, "with_text": 0,
                 "found_by_subject": 0, "with_subject": 0}
        hits = _run(tools["mail_search"], {"folder": row["id"], "since": "1970-01-01", "limit": 50})
        undated = row["messages"] - hits["matches"]
        for mid, _raw, _flags in archive._messages(folders[row["id"]]):
            msg = _run(tools["mail_read"], {"folder": row["id"], "id": mid})
            assert "error" not in msg, (row["id"], mid, msg)
            stats["read"] += 1
            stats["with_text"] += bool(msg["text"])
            words = [w for w in msg["subject"].replace('"', " ").split() if len(w) > 3][:4]
            if words and stats["with_subject"] < 25:
                stats["with_subject"] += 1
                found = _run(tools["mail_search"], {"folder": row["id"], "query": " ".join(words), "limit": 50})
                stats["found_by_subject"] += any(r["id"] == mid for r in found["results"]) or found["matches"] > 50
        stats["undated"] = undated
        report.append(stats)
    print(json.dumps(report, indent=1))
    for stats in report:
        assert stats["read"] == stats["messages"], stats
        assert stats["found_by_subject"] == stats["with_subject"], stats
    assert {p: _snapshot(p) if Path(p).is_dir() else _snapshot(Path(p).parent) for p in paths} == before
