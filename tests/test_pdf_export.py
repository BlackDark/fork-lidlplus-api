import json
import os
from unittest.mock import MagicMock, Mock

import pytest

from lidlplus_api import (
    LidlPlusApi,
    convert_receipts,
    download_receipts,
    export_pdfs,
)
from lidlplus_api.archive import receipt_destination, receipt_name
from lidlplus_api.cli import main, save_auth


def _fake_render(_context, detail, destination):
    documents = [detail] + (detail.get("returnedHtmlTickets") or [])
    for index, document in enumerate(documents):
        stem = (
            destination
            if index == 0
            else destination.with_name(f"{destination.name}-return-{index}")
        )
        stem.with_suffix(".html").write_text(
            document["htmlPrintedReceipt"], encoding="utf-8"
        )
        stem.with_suffix(".jpg").write_bytes(b"\xff\xd8\xff\xd9")
        stem.with_suffix(".pdf").write_bytes(f"%PDF-{stem.name}".encode("utf-8"))


def test_export_pdfs_copies_nested_flat_and_legacy_layouts(tmp_path):
    source = tmp_path / "receipts"
    dest = tmp_path / "pdfs"

    # Nested layout with main receipt and return
    nested_dir = source / "2026-11" / "2026-11-28"
    nested_dir.mkdir(parents=True)
    (nested_dir / "2026-11-28_abc.pdf").write_bytes(b"%PDF-nested-main")
    (nested_dir / "2026-11-28_abc-return-1.pdf").write_bytes(b"%PDF-nested-return")

    # Flat date layout
    flat_dir = source / "2026-10-15"
    flat_dir.mkdir(parents=True)
    (flat_dir / "2026-10-15_flat1.pdf").write_bytes(b"%PDF-flat")

    # Legacy hash layout (plus a duplicate of abc that nested layout must win over)
    legacy_new = source / receipt_name("legacy1")
    legacy_new.mkdir(parents=True)
    (legacy_new / "summary.json").write_text(
        json.dumps({"id": "legacy1", "date": "2025-12-31T20:00:00+01:00"}),
        encoding="utf-8",
    )
    (legacy_new / "receipt.pdf").write_bytes(b"%PDF-legacy-main")
    (legacy_new / "receipt-return-1.pdf").write_bytes(b"%PDF-legacy-return")

    legacy_dup = source / receipt_name("abc")
    legacy_dup.mkdir(parents=True)
    (legacy_dup / "summary.json").write_text(
        json.dumps({"id": "abc", "date": "2026-11-28"}), encoding="utf-8"
    )
    (legacy_dup / "receipt.pdf").write_bytes(b"%PDF-old-duplicate")

    assert export_pdfs(source, dest) == 5
    assert (dest / "2026" / "11" / "2026-11-28_abc.pdf").read_bytes() == (
        b"%PDF-nested-main"
    )
    assert (dest / "2026" / "11" / "2026-11-28_abc-return-1.pdf").read_bytes() == (
        b"%PDF-nested-return"
    )
    assert (dest / "2026" / "10" / "2026-10-15_flat1.pdf").read_bytes() == b"%PDF-flat"
    assert (dest / "2025" / "12" / "2025-12-31_legacy1.pdf").read_bytes() == (
        b"%PDF-legacy-main"
    )
    assert (dest / "2025" / "12" / "2025-12-31_legacy1-return-1.pdf").read_bytes() == (
        b"%PDF-legacy-return"
    )

    # Second run skips already up-to-date files
    assert export_pdfs(source, dest) == 0

    # Updating a source PDF (size or newer mtime) updates the exported copy
    updated = nested_dir / "2026-11-28_abc.pdf"
    updated.write_bytes(b"%PDF-nested-main-v2")
    newer = updated.stat().st_mtime + 10
    os.utime(updated, (newer, newer))
    assert export_pdfs(source, dest) == 1
    assert (dest / "2026" / "11" / "2026-11-28_abc.pdf").read_bytes() == (
        b"%PDF-nested-main-v2"
    )


def test_export_pdfs_filters_by_date_range(tmp_path):
    source = tmp_path / "receipts"
    dest = tmp_path / "pdfs"
    for day in ("2026-09-30", "2026-10-01", "2026-10-31", "2026-11-01"):
        folder = source / day[:7] / day
        folder.mkdir(parents=True)
        (folder / f"{day}_r1.pdf").write_bytes(b"%PDF-1.4")

    assert export_pdfs(source, dest, since="2026-10-01", until="2026-10-31") == 2
    exported = sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*.pdf"))
    assert exported == [
        "2026/10/2026-10-01_r1.pdf",
        "2026/10/2026-10-31_r1.pdf",
    ]


def test_export_pdfs_missing_source_raises(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        export_pdfs(tmp_path / "missing", tmp_path / "pdfs")


def test_export_pdfs_empty_source_returns_zero(tmp_path):
    source = tmp_path / "empty"
    source.mkdir()
    assert export_pdfs(source, tmp_path / "pdfs") == 0


def test_download_syncs_pdfs_for_new_and_skipped_receipts(tmp_path, monkeypatch):
    archive = tmp_path / "receipts"
    pdfs = tmp_path / "pdfs"
    summary = {"id": "sync-1", "date": "2026-11-28"}
    detail = {
        "htmlPrintedReceipt": "<p>Main</p>",
        "returnedHtmlTickets": [{"htmlPrintedReceipt": "<p>Return</p>"}],
    }
    api = Mock()
    api.iter_receipts.return_value = [summary]
    api.receipt.return_value = detail
    playwright = MagicMock()
    monkeypatch.setattr("lidlplus_api.archive.renderer", lambda: playwright)
    monkeypatch.setattr("lidlplus_api.archive.render_receipt", _fake_render)

    assert download_receipts(
        api, archive, pdf_output=pdfs, progress=lambda _: None
    ) == (1, [])
    main_pdf = pdfs / "2026" / "11" / "2026-11-28_sync-1.pdf"
    ret_pdf = pdfs / "2026" / "11" / "2026-11-28_sync-1-return-1.pdf"
    assert main_pdf.is_file()
    assert ret_pdf.is_file()

    # Delete exported PDFs and re-run: receipt is skipped (no Chromium), yet PDFs are restored!
    main_pdf.unlink()
    ret_pdf.unlink()
    api.receipt.reset_mock()
    launch_renderer = Mock(side_effect=AssertionError("Chromium must not launch"))
    monkeypatch.setattr("lidlplus_api.archive.renderer", launch_renderer)

    assert download_receipts(
        api, archive, pdf_output=pdfs, progress=lambda _: None
    ) == (0, [])
    api.receipt.assert_not_called()
    launch_renderer.assert_not_called()
    assert main_pdf.is_file()
    assert ret_pdf.is_file()


def test_convert_syncs_pdfs_and_lazy_skips_chromium_when_no_match(
    tmp_path, monkeypatch
):
    archive = tmp_path / "receipts"
    pdfs = tmp_path / "pdfs"
    summary = {"id": "conv-1", "date": "2026-11-28"}
    stem = receipt_destination(archive, summary)
    stem.parent.mkdir(parents=True)
    stem.with_suffix(".json").write_text(
        json.dumps(
            {"id": "conv-1", "date": "2026-11-28", "htmlPrintedReceipt": "<p>X</p>"}
        ),
        encoding="utf-8",
    )
    stem.with_name(f"{stem.name}_summary.json").write_text(
        json.dumps(summary), encoding="utf-8"
    )

    # No matching receipts -> Chromium not launched
    launch_renderer = Mock(side_effect=AssertionError("Chromium must not launch"))
    monkeypatch.setattr("lidlplus_api.archive.renderer", launch_renderer)
    assert convert_receipts(archive, since="2028-01-01", pdf_output=pdfs) == 0
    launch_renderer.assert_not_called()

    # Matching receipt -> rendered and synced to pdfs/YYYY/MM/
    monkeypatch.setattr("lidlplus_api.archive.renderer", MagicMock())
    monkeypatch.setattr("lidlplus_api.archive.render_receipt", _fake_render)
    assert convert_receipts(archive, pdf_output=pdfs) == 1
    assert (pdfs / "2026" / "11" / "2026-11-28_conv-1.pdf").is_file()


def test_cli_export_pdfs_command(tmp_path, monkeypatch, capsys):
    source = tmp_path / "receipts"
    dest = tmp_path / "pdfs"
    folder = source / "2026-11" / "2026-11-28"
    folder.mkdir(parents=True)
    (folder / "2026-11-28_cli1.pdf").write_bytes(b"%PDF-1.4")

    monkeypatch.setattr(
        "sys.argv",
        [
            "lidlplus",
            "export-pdfs",
            "--input",
            str(source),
            "--output",
            str(dest),
            "--since",
            "2026-11-01",
            "--until",
            "2026-11-30",
        ],
    )
    assert main() == 0
    assert "Exported 1 PDFs" in capsys.readouterr().out
    assert (dest / "2026" / "11" / "2026-11-28_cli1.pdf").is_file()


def test_cli_download_and_convert_pdf_output_flags(tmp_path, monkeypatch):
    from lidlplus_api import cli

    auth_file = tmp_path / "auth.json"
    save_auth(auth_file, LidlPlusApi("de", "DE", "token"))

    recorded = {}

    def fake_download(api, output, **kwargs):
        recorded["download"] = (output, kwargs)
        return (0, [])

    def fake_convert(output, **kwargs):
        recorded["convert"] = (output, kwargs)
        return 0

    monkeypatch.setattr(cli, "download_receipts", fake_download)
    monkeypatch.setattr(cli, "convert_receipts", fake_convert)

    custom_pdfs = tmp_path / "my-pdfs"
    monkeypatch.setattr(
        "sys.argv",
        [
            "lidlplus",
            "--auth-file",
            str(auth_file),
            "download",
            "--output",
            str(tmp_path / "r"),
            "--pdf-output",
            str(custom_pdfs),
        ],
    )
    assert main() == 0
    assert recorded["download"][1]["pdf_output"] == custom_pdfs

    monkeypatch.setattr(
        "sys.argv",
        [
            "lidlplus",
            "--auth-file",
            str(auth_file),
            "download",
            "--no-pdf-export",
        ],
    )
    assert main() == 0
    assert recorded["download"][1]["pdf_output"] is None

    monkeypatch.setattr(
        "sys.argv",
        [
            "lidlplus",
            "convert",
            "--output",
            str(tmp_path / "r"),
            "--pdf-output",
            str(custom_pdfs),
        ],
    )
    assert main() == 0
    assert recorded["convert"][1]["pdf_output"] == custom_pdfs

    monkeypatch.setattr(
        "sys.argv",
        ["lidlplus", "convert", "--no-pdf-export"],
    )
    assert main() == 0
    assert recorded["convert"][1]["pdf_output"] is None


def test_pdf_heading_formats_title_and_store_location():
    from lidlplus_api.archive import _pdf_heading

    detail = {
        "store": {
            "name": "Lidl Filiale",
            "address": "Musterstr. 12",
            "postalCode": "12345",
            "locality": "Berlin",
        }
    }
    assert _pdf_heading(detail) == {
        "title": "Supermarkt Lidl – Kassenbon (Receipt)",
        "location": "Lidl Filiale, Musterstr. 12, 12345 Berlin",
    }
    assert _pdf_heading(detail, is_return=True) == {
        "title": "Supermarkt Lidl – Retoure (Return)",
        "location": "Lidl Filiale, Musterstr. 12, 12345 Berlin",
    }
    assert _pdf_heading({}) == {
        "title": "Supermarkt Lidl – Kassenbon (Receipt)",
        "location": "",
    }


def test_render_receipt_injects_pdf_heading_after_screenshot(tmp_path):
    from lidlplus_api.archive import PDF_HEADING_SCRIPT, render_receipt

    events = []
    page = MagicMock()
    page.screenshot.side_effect = lambda **kw: (
        events.append("screenshot"),
        tmp_path.joinpath("receipt.jpg").write_bytes(b"jpg"),
    )
    page.evaluate.side_effect = lambda script, arg: events.append(
        ("evaluate", script, arg)
    )
    page.pdf.side_effect = lambda **kw: (
        events.append("pdf"),
        tmp_path.joinpath("receipt.pdf.tmp").write_bytes(b"%PDF-1.4"),
    )
    context = MagicMock()
    context.new_page.return_value = page

    detail = {
        "htmlPrintedReceipt": "<p>Original</p>",
        "store": {
            "address": "Hauptstr. 1",
            "postalCode": "80331",
            "locality": "München",
        },
    }
    render_receipt(context, detail, tmp_path / "receipt")

    assert events[0] == "screenshot"
    assert events[1] == (
        "evaluate",
        PDF_HEADING_SCRIPT,
        {
            "title": "Supermarkt Lidl – Kassenbon (Receipt)",
            "location": "Hauptstr. 1, 80331 München",
        },
    )
    assert events[2] == "pdf"
    assert (tmp_path / "receipt.html").read_text(encoding="utf-8") == "<p>Original</p>"
    assert (tmp_path / "receipt.pdf").read_bytes() == b"%PDF-1.4"
