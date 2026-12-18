"""Download original receipt data and render its printable HTML locally."""

import hashlib
import json
import re
import shutil
from pathlib import Path

from playwright.sync_api import sync_playwright

from .dates import parse_date, receipt_date, resolve_date_range


def receipt_name(ticket_id):
    # Legacy cache name, also used for identifiers unsafe in filenames.
    return hashlib.sha256(ticket_id.encode()).hexdigest()


def receipt_destination(output, summary):
    purchased = receipt_date(summary).isoformat()
    ticket_id = summary.get("id")
    if not isinstance(ticket_id, str) or not ticket_id:
        raise ValueError("Receipt has no valid id for its filename.")
    identifier = (
        ticket_id
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ticket_id)
        else receipt_name(ticket_id)
    )
    return Path(output) / purchased[:7] / purchased / f"{purchased}_{identifier}"


def summary_path(stem):
    return stem.with_name(f"{stem.name}_summary.json")


def receipt_document_stems(stem, detail):
    """Return output stems for the main receipt and any associated return tickets."""
    returns = detail.get("returnedHtmlTickets") or []
    return [
        stem if index == 0 else stem.with_name(f"{stem.name}-return-{index}")
        for index in range(1 + len(returns))
    ]


def is_receipt_complete(stem, detail):
    """Return True when JSON, summary, and all rendered files already exist on disk."""
    if not stem.with_suffix(".json").is_file() or not summary_path(stem).is_file():
        return False
    for doc_stem in receipt_document_stems(stem, detail):
        for suffix in (".html", ".jpg", ".pdf"):
            if not doc_stem.with_suffix(suffix).is_file():
                return False
    return True


def save_receipt(stem, detail, summary):
    write_json(stem.with_suffix(".json"), detail)
    write_json(summary_path(stem), summary)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(path)


def _sync_pdf(source, destination):
    """Copy a PDF atomically unless destination already exists and is up-to-date."""
    source = Path(source)
    destination = Path(destination)
    src_stat = source.stat()
    if destination.is_file():
        dst_stat = destination.stat()
        if (
            dst_stat.st_size == src_stat.st_size
            and dst_stat.st_mtime_ns >= src_stat.st_mtime_ns
        ):
            return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".pdf.tmp")
    try:
        shutil.copy2(source, temporary)
        temporary.replace(destination)
    finally:
        if temporary.exists():
            temporary.unlink()
    return True


def _sync_receipt_pdfs(stem, detail, pdf_output):
    """Copy a receipt's PDFs (and return PDFs) into <pdf_output>/YYYY/MM/."""
    if pdf_output is None:
        return 0
    purchased = stem.name[:10]
    target_dir = Path(pdf_output) / purchased[:4] / purchased[5:7]
    copied = 0
    for doc_stem in receipt_document_stems(stem, detail):
        source = doc_stem.with_suffix(".pdf")
        if source.is_file() and _sync_pdf(source, target_dir / source.name):
            copied += 1
    return copied


PDF_HEADING_SCRIPT = """({title}) => {
  const style = document.createElement("style");
  style.textContent = "html, body, pre { margin: 0 !important; padding: 0 !important; }";
  (document.head || document.documentElement).append(style);
  for (const pre of document.querySelectorAll("pre")) {
    const trimLeading = (node) => {
      while (node.firstChild) {
        const child = node.firstChild;
        if (child.nodeType === Node.TEXT_NODE) {
          child.textContent = child.textContent.replace(/^(?:[ \\t]*\\r?\\n)+/, "");
          if (child.textContent.length === 0) {
            child.remove();
            continue;
          }
          return true;
        }
        if (child.nodeType === Node.ELEMENT_NODE) {
          if (child.textContent.trim() === "" && child.querySelector("img, svg, canvas") === null) {
            child.remove();
            continue;
          }
          if (trimLeading(child)) return true;
        }
        return true;
      }
      return false;
    };
    const trimTrailing = (node) => {
      while (node.lastChild) {
        const child = node.lastChild;
        if (child.nodeType === Node.TEXT_NODE) {
          child.textContent = child.textContent.replace(/(?:\\r?\\n[ \\t]*)+$/, "");
          if (child.textContent.length === 0) {
            child.remove();
            continue;
          }
          return true;
        }
        if (child.nodeType === Node.ELEMENT_NODE) {
          if (child.textContent.trim() === "" && child.querySelector("img, svg, canvas") === null) {
            child.remove();
            continue;
          }
          if (trimTrailing(child)) return true;
        }
        return true;
      }
      return false;
    };
    trimLeading(pre);
    trimTrailing(pre);
  }
  const heading = document.createElement("h1");
  heading.textContent = title;
  heading.style.cssText = "font: bold 14px sans-serif; margin: 0 0 4px; color: #111;";
  document.body.prepend(heading);
}"""


def _pdf_heading(*, is_return=False):
    title = (
        "Supermarkt Lidl – Retoure (Return)"
        if is_return
        else "Supermarkt Lidl – Kassenbon (Receipt)"
    )
    return {"title": title}


def render_receipt(context, detail, destination):
    """Keep original HTML and render the purchase and any returned receipts."""
    documents = [detail] + (detail.get("returnedHtmlTickets") or [])
    for index, document in enumerate(documents):
        source = document.get("htmlPrintedReceipt")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("Receipt has no printable HTML; original JSON was saved.")
        stem = (
            destination
            if index == 0
            else destination.with_name(f"{destination.name}-return-{index}")
        )
        stem.with_suffix(".html").write_text(source, encoding="utf-8")
        page = context.new_page()
        try:
            page.set_content(source, wait_until="networkidle", timeout=30000)
            page.emulate_media(media="print")
            page.screenshot(
                path=str(stem.with_suffix(".jpg")),
                type="jpeg",
                quality=95,
                full_page=True,
            )
            page.evaluate(
                PDF_HEADING_SCRIPT,
                _pdf_heading(is_return=index > 0),
            )
            # Print the original HTML, keeping text selectable and paginating long receipts.
            temporary = stem.with_suffix(".pdf.tmp")
            try:
                page.pdf(
                    path=str(temporary),
                    format="A4",
                    print_background=True,
                    margin={
                        "top": "6mm",
                        "bottom": "6mm",
                        "left": "10mm",
                        "right": "10mm",
                    },
                )
                temporary.replace(stem.with_suffix(".pdf"))
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
        finally:
            page.close()


def renderer():
    """Browser owner used by download and offline conversion."""
    return sync_playwright()


def create_context(browser):
    context = browser.new_context(
        viewport={"width": 480, "height": 800},
        device_scale_factor=2,
        java_script_enabled=False,
        service_workers="block",
    )

    def filter_request(route):
        # Allow receipt assets without sending Lidl API credentials to asset servers.
        if route.request.resource_type in {
            "image",
            "stylesheet",
            "font",
        } and route.request.url.startswith("https://"):
            route.continue_()
        else:
            route.abort()

    context.route("**/*", filter_request)
    return context


class _LazyRenderer:
    """Launch Chromium only if at least one receipt actually requires rendering."""

    def __init__(self):
        self._manager = None
        self._browser = None
        self._context = None

    def __enter__(self):
        return self

    def context(self):
        if self._context is None:
            self._manager = renderer()
            playwright = self._manager.__enter__()
            try:
                self._browser = playwright.chromium.launch()
                self._context = create_context(self._browser)
            except BaseException:
                self.close()
                raise
        return self._context

    def close(self):
        browser = self._browser
        manager = self._manager
        self._context = None
        self._browser = None
        self._manager = None
        try:
            if browser is not None:
                browser.close()
        finally:
            if manager is not None:
                manager.__exit__(None, None, None)

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


def download_receipts(
    api,
    output,
    *,
    overwrite=False,
    progress=print,
    period=None,
    since=None,
    until=None,
    pdf_output=None,
):
    """Download and export receipts, optionally selected by inclusive purchase dates."""
    dates = resolve_date_range(period=period, since=since, until=until)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    failures = []
    count = 0
    with _LazyRenderer() as lazy:
        try:
            for summary in api.iter_receipts(since=dates.since, until=dates.until):
                ticket_id = summary["id"]
                try:
                    stem = receipt_destination(output, summary)
                    raw = stem.with_suffix(".json")
                    legacy = output / receipt_name(ticket_id) / "receipt.json"
                    previous_dated = output / stem.parent.name / raw.name
                    cached = next(
                        (
                            path
                            for path in (raw, previous_dated, legacy)
                            if path.exists()
                        ),
                        raw,
                    )
                    if cached.exists() and not overwrite:
                        detail = json.loads(cached.read_text(encoding="utf-8"))
                        if not isinstance(detail, dict):
                            raise ValueError("Unexpected cached receipt detail.")
                        if is_receipt_complete(stem, detail):
                            _sync_receipt_pdfs(stem, detail, pdf_output)
                            progress(f"Skipped receipt (already exported): {ticket_id}")
                            continue
                    else:
                        detail = api.receipt(ticket_id)
                        if not isinstance(detail, dict):
                            raise ValueError("Unexpected receipt detail response.")
                    save_receipt(stem, detail, summary)
                    render_receipt(lazy.context(), detail, stem)
                    _sync_receipt_pdfs(stem, detail, pdf_output)
                    count += 1
                    progress(f"Exported receipt {count}: {ticket_id}")
                except Exception as exc:
                    failures.append({"id": ticket_id, "error": str(exc)})
                    progress(f"Failed receipt {ticket_id}: {exc}")
        finally:
            write_json(output / "failures.json", failures)
    return count, failures


def convert_receipts(output, *, period=None, since=None, until=None, pdf_output=None):
    """Rebuild JPGs and PDFs from downloaded JSON without authentication."""
    dates = resolve_date_range(period=period, since=since, until=until)
    output = Path(output)
    paths = sorted(
        path
        for path in [*output.glob("*/*.json"), *output.glob("*/*/*.json")]
        if path.name != "summary.json" and not path.name.endswith("_summary.json")
    )
    if not paths:
        raise ValueError("No downloaded receipt JSON files found.")
    count = 0
    seen = set()
    with _LazyRenderer() as lazy:
        for path in paths:
            detail = json.loads(path.read_text(encoding="utf-8"))
            metadata = (
                path.with_name("summary.json")
                if path.name == "receipt.json"
                else summary_path(path.with_suffix(""))
            )
            summary = (
                json.loads(metadata.read_text(encoding="utf-8"))
                if metadata.exists()
                else detail
            )
            if not dates.matches(summary):
                continue
            stem = receipt_destination(output, summary)
            if summary["id"] in seen:
                continue
            seen.add(summary["id"])
            save_receipt(stem, detail, summary)
            render_receipt(
                lazy.context(),
                detail,
                stem,
            )
            _sync_receipt_pdfs(stem, detail, pdf_output)
            count += 1
    return count


def _pdf_export_target(source, pdf_path, destination):
    """Determine (purchase_date, target_path) for a receipt PDF across archive layouts."""
    name = pdf_path.name
    if len(name) > 11 and name[10] == "_":
        try:
            purchased = parse_date(name[:10])
        except ValueError:
            purchased = None
        if purchased is not None:
            return (
                purchased,
                destination / f"{purchased.year:04d}" / f"{purchased.month:02d}" / name,
            )

    # Legacy hash layout: <hash>/receipt.pdf or <hash>/receipt-return-N.pdf
    folder = pdf_path.parent
    metadata_path = (
        folder / "summary.json"
        if (folder / "summary.json").is_file()
        else folder / "receipt.json"
    )
    if not metadata_path.is_file():
        return None
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    purchased = receipt_date(metadata)
    if metadata.get("id"):
        stem_name = receipt_destination(source, metadata).name
        if pdf_path.stem == "receipt":
            filename = f"{stem_name}.pdf"
        elif pdf_path.stem.startswith("receipt-"):
            filename = f"{stem_name}{pdf_path.stem.removeprefix('receipt')}.pdf"
        else:
            filename = f"{stem_name}_{name}"
    else:
        filename = f"{purchased.isoformat()}_{folder.name}_{name}"
    return (
        purchased,
        destination / f"{purchased.year:04d}" / f"{purchased.month:02d}" / filename,
    )


def export_pdfs(source, destination, *, period=None, since=None, until=None):
    """Copy receipt PDFs into a YYYY/MM/ folder structure without login or Chromium."""
    dates = resolve_date_range(period=period, since=since, until=until)
    source = Path(source)
    destination = Path(destination)
    if not source.is_dir():
        raise ValueError(f"Receipt archive directory does not exist: {source}")

    # Scan nested YYYY-MM/YYYY-MM-DD/ before flat/legacy layouts so newer exports win.
    candidates = [
        *sorted(source.glob("*/*/*.pdf")),
        *sorted(source.glob("*/*.pdf")),
    ]
    copied = 0
    seen_targets = set()
    for pdf_path in candidates:
        resolved = _pdf_export_target(source, pdf_path, destination)
        if resolved is None:
            continue
        purchased, target = resolved
        if not dates.matches({"date": purchased.isoformat()}):
            continue
        if target in seen_targets:
            continue
        seen_targets.add(target)
        if _sync_pdf(pdf_path, target):
            copied += 1
    return copied
