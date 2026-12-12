"""Belege (OCR) HTML routes — extract only; never writes transactions."""

from __future__ import annotations

import mimetypes
from datetime import date
from pathlib import Path
from secrets import token_hex
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from receipt_extractor import (
    RECEIPT_SUFFIXES,
    ReceiptExtractError,
    extract_receipt,
    list_receipt_files,
    receipt_import_row,
)
from web import receipts_db
from web.deps import AuthDep, StoreDep
from web.manual_expenses import parse_amount_input
from web.receipts_state import (
    aggregate_receipt_items,
    delete_receipt_from_cache,
    effective_receipt_item_category,
    ensure_receipts_dirs,
    find_row_by_path,
    format_date_de,
    format_month_de,
    format_status_de,
    format_total_de,
    get_last_rows,
    load_receipt_item_categories,
    prune_missing_receipt_rows,
    receipt_name_taken,
    receipts_dir,
    receipts_uploads_dir,
    resolve_under_receipts,
    safe_upload_filename,
    set_receipt_item_category,
)


def _upsert_extracted(path: Path, categorizer=None) -> dict:
    """OCR one file and upsert into SQLite; return the import row dict used."""
    try:
        result = extract_receipt(path, categorizer=categorizer)
        row = receipt_import_row(path, result=result)
    except ReceiptExtractError as err:
        row = receipt_import_row(path, error=err)
    except Exception as err:
        row = receipt_import_row(
            path, error=f"Could not extract the receipt: {err}"
        )
    file_hash = receipts_db.hash_file(path)
    receipts_db.upsert_row_from_import_dict(
        row, file_hash=file_hash, preserve_date_override=True
    )
    return row


def _scan_receipts_folders(categorizer=None) -> tuple[list[dict], int, int]:
    """Scan receipts + uploads; hash-skip unchanged files; upsert new/changed.

    Returns (rows_for_this_scan, extracted_or_reused_ok, failed).
    Does not wipe DB rows for files not listed in this run.
    """
    ensure_receipts_dirs()
    rows: list[dict] = []
    seen: set[str] = set()
    ok = 0
    failed = 0
    for folder in (receipts_dir(), receipts_uploads_dir()):
        try:
            files = list_receipt_files(folder)
        except ReceiptExtractError:
            continue
        for path in files:
            key = str(path.resolve())
            if key in seen:
                continue
            seen.add(key)
            current_hash = receipts_db.hash_file(path)
            existing = receipts_db.get_row_by_path(path)
            if (
                existing is not None
                and existing.get("file_hash")
                and existing.get("file_hash") == current_hash
                and existing.get("status") == "Extracted"
            ):
                # Unchanged file — skip OCR, keep persisted row.
                rows.append(existing)
                ok += 1
                continue
            row = _upsert_extracted(path, categorizer=categorizer)
            # Re-read so effective date / override are present.
            stored = receipts_db.get_row_by_path(path) or row
            rows.append(stored)
            if stored.get("status") == "Extracted":
                ok += 1
            else:
                failed += 1
    # Drop DB entries whose files vanished from disk.
    prune_missing_receipt_rows()
    return rows, ok, failed



def _parse_line_amount(raw: str) -> float | None:
    """Parse a Beleg line price, keeping a leading minus (discounts)."""
    text = (raw or "").strip()
    if not text:
        return None
    negative = text.startswith("-")
    value = parse_amount_input(text)
    if value is None:
        return None
    return -value if negative else value


def _detail_items_with_mapping(raw_items: list | None) -> list[dict]:
    """Copy line items with effective category for the detail form.

    Same resolution as aggregation / Belegzeilen list: mapping → stored
    ``item.category`` → ``Sonstiges``. Mapping wins so saves/clears show
    after redirect.
    """
    mapping = load_receipt_item_categories()
    out: list[dict] = []
    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        desc = (copy.get("description") or "").strip()
        copy["category"] = effective_receipt_item_category(
            desc,
            mapping=mapping,
            item_category=copy.get("category"),
        )
        out.append(copy)
    return out


def register_receipts_routes(app: FastAPI, templates: Jinja2Templates) -> None:
    """Attach Belege routes and Jinja filters to the FastAPI app."""
    templates.env.filters["status_de"] = format_status_de
    templates.env.filters["total_de"] = format_total_de
    templates.env.filters["date_de"] = format_date_de
    templates.env.filters["month_de"] = format_month_de

    @app.get("/receipts", response_class=HTMLResponse)
    async def receipts_page(
        request: Request,
        _: AuthDep,
        message: str = "",
        error: str = "",
    ):
        ensure_receipts_dirs()
        # Drop cache entries for files already gone (keeps Positionen summiert honest).
        prune_missing_receipt_rows()
        rows = get_last_rows()
        item_totals = aggregate_receipt_items(rows)
        return templates.TemplateResponse(
            request,
            "receipts.html",
            {
                "title": "Belege",
                "nav": "receipts",
                "message": message,
                "error": error,
                "receipts_path": str(receipts_dir()),
                "rows": rows,
                "item_totals": item_totals,
            },
        )

    @app.post("/receipts/upload")
    async def receipts_upload(
        _: AuthDep,
        store: StoreDep,
        files: list[UploadFile] = File(...),
    ):
        ensure_receipts_dirs()
        upload_root = receipts_uploads_dir()
        rows = []
        saved = 0
        skipped = 0
        duplicates: list[str] = []
        claimed_names: set[str] = set()
        for upload in files or []:
            if not upload.filename:
                skipped += 1
                continue
            suffix = Path(upload.filename).suffix.lower()
            if suffix not in RECEIPT_SUFFIXES:
                skipped += 1
                continue
            base = safe_upload_filename(upload.filename)
            if base in claimed_names or receipt_name_taken(base):
                if base not in duplicates:
                    duplicates.append(base)
                continue
            target = upload_root / base
            content = await upload.read()
            target.write_bytes(content)
            claimed_names.add(base)
            saved += 1
            row = _upsert_extracted(target, categorizer=store.categorizer)
            rows.append(row)

        dup_msg = ""
        if duplicates:
            listed = ", ".join(duplicates)
            if len(duplicates) == 1:
                dup_msg = f"{listed} ist bereits vorhanden."
            else:
                dup_msg = f"Bereits vorhanden: {listed}."

        if saved == 0 and not duplicates:
            return RedirectResponse(
                f"/receipts?error={quote('Keine gültigen Bild-/PDF-/CSV-Dateien hochgeladen.')}",
                status_code=303,
            )
        if saved == 0 and duplicates:
            return RedirectResponse(
                f"/receipts?error={quote(dup_msg)}",
                status_code=303,
            )

        msg = f"{saved} Datei(en) hochgeladen und extrahiert."
        if skipped:
            msg += f" {skipped} übersprungen."
        if dup_msg:
            msg += f" {dup_msg}"
        return RedirectResponse(f"/receipts?message={quote(msg)}", status_code=303)

    @app.post("/receipts/delete")
    async def receipts_delete(_: AuthDep, path: str = Form("")):
        """Delete a receipt file and cascade-remove its cached Positionen."""
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        existing = find_row_by_path(resolved)
        if existing and existing.get("status") == "Manual":
            if not delete_receipt_from_cache(resolved):
                return RedirectResponse(
                    f"/receipts?error={quote('Manueller Beleg nicht gefunden.')}",
                    status_code=303,
                )
            return RedirectResponse(
                f"/receipts?message={quote('Manueller Beleg gelöscht.')}",
                status_code=303,
            )
        if not resolved.is_file():
            # File already gone — still purge cache so Positionen don't linger.
            delete_receipt_from_cache(resolved)
            return RedirectResponse(
                f"/receipts?error={quote('Beleg-Datei nicht gefunden.')}",
                status_code=303,
            )
        name = resolved.name
        try:
            resolved.unlink()
        except OSError as err:
            return RedirectResponse(
                f"/receipts?error={quote(f'Datei konnte nicht gelöscht werden: {err}')}",
                status_code=303,
            )
        # Cascades: drops extraction row + nested line items; prunes orphans.
        delete_receipt_from_cache(resolved)
        return RedirectResponse(
            f"/receipts?message={quote(f'{name} gelöscht.')}",
            status_code=303,
        )

    @app.get("/receipts/manual/new", response_class=HTMLResponse)
    async def manual_receipt_new(
        request: Request, _: AuthDep, error: str = ""
    ):
        return templates.TemplateResponse(
            request,
            "receipt_manual.html",
            {
                "title": "Manuellen Beleg erfassen",
                "nav": "receipts",
                "today": date.today().isoformat(),
                "error": error,
            },
        )

    @app.post("/receipts/manual/new")
    async def manual_receipt_create(
        _: AuthDep,
        merchant: str = Form(""),
        receipt_date: str = Form(""),
        descriptions: list[str] = Form(default=[], alias="description"),
        amounts: list[str] = Form(default=[], alias="amount"),
        categories: list[str] = Form(default=[], alias="category"),
    ):
        merchant = merchant.strip()
        try:
            parsed_date = date.fromisoformat(receipt_date.strip())
        except ValueError:
            return RedirectResponse(
                f"/receipts/manual/new?error={quote('Bitte ein gültiges Datum angeben.')}",
                status_code=303,
            )

        count = max(len(descriptions), len(amounts), len(categories))
        items: list[tuple[str, float, str]] = []
        for index in range(count):
            description = descriptions[index].strip() if index < len(descriptions) else ""
            raw_amount = amounts[index].strip() if index < len(amounts) else ""
            category = categories[index].strip() if index < len(categories) else ""
            if not description and not raw_amount:
                continue
            line = index + 1
            if not description:
                error = f"Zeile {line}: Beschreibung fehlt."
            elif not raw_amount:
                error = f"Zeile {line}: Betrag fehlt."
            else:
                parsed_amount = _parse_line_amount(raw_amount)
                if parsed_amount is None:
                    error = (
                        f"Zeile {line}: Betrag „{raw_amount}“ konnte nicht gelesen "
                        "werden. Bitte z. B. 7,92 eingeben."
                    )
                else:
                    items.append((description, parsed_amount, category))
                    continue
            return RedirectResponse(
                f"/receipts/manual/new?error={quote(error)}",
                status_code=303,
            )

        if not merchant:
            error = "Händler ist erforderlich."
        elif not items:
            error = "Keine Positionen eingegeben."
        else:
            error = ""
        if error:
            return RedirectResponse(
                f"/receipts/manual/new?error={quote(error)}",
                status_code=303,
            )
        resolved = (receipts_dir() / "manual" / f"{token_hex(16)}.manual").resolve()
        receipts_db.create_manual_receipt(
            resolved,
            merchant=merchant,
            date=parsed_date.isoformat(),
            items=items,
        )
        for description, _, category in items:
            if category:
                set_receipt_item_category(description, category)
        return RedirectResponse(
            f"/receipts/detail?path={quote(str(resolved))}&message={quote('Manueller Beleg angelegt.')}",
            status_code=303,
        )

    @app.post("/receipts/scan")
    async def receipts_scan(_: AuthDep, store: StoreDep):
        rows, ok, failed = _scan_receipts_folders(categorizer=store.categorizer)
        if not rows:
            return RedirectResponse(
                f"/receipts?message={quote('Ordner gescannt. Keine Belege gefunden.')}",
                status_code=303,
            )
        msg = f"Ordner gescannt. {ok} extrahiert"
        if failed:
            msg += f", {failed} mit Fehler"
        msg += "."
        return RedirectResponse(f"/receipts?message={quote(msg)}", status_code=303)

    @app.get("/receipts/file")
    async def receipts_file(_: AuthDep, path: str = ""):
        """Serve the original Beleg file if it stays under the receipts root."""
        resolved = resolve_under_receipts(path)
        if resolved is None or not resolved.is_file():
            return RedirectResponse(
                f"/receipts?error={quote('Originaldatei nicht gefunden.')}",
                status_code=303,
            )
        media_type, _ = mimetypes.guess_type(str(resolved))
        if not media_type:
            media_type = {
                ".pdf": "application/pdf",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".bmp": "image/bmp",
                ".gif": "image/gif",
            }.get(resolved.suffix.lower(), "application/octet-stream")
        # No filename= so browsers get no attachment disposition and can
        # render PDF/images in the tab opened by target="_blank".
        return FileResponse(
            path=resolved,
            media_type=media_type,
        )

    @app.get("/receipts/detail", response_class=HTMLResponse)
    async def receipts_detail(
        request: Request,
        _: AuthDep,
        store: StoreDep,
        path: str = "",
        message: str = "",
        error: str = "",
    ):
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        row = find_row_by_path(resolved)
        if row is None and resolved.is_file():
            row = _upsert_extracted(resolved, categorizer=store.categorizer)
            row = find_row_by_path(resolved) or row
        if row is None:
            return RedirectResponse(
                f"/receipts?error={quote('Beleg nicht gefunden. Bitte zuerst scannen oder hochladen.')}",
                status_code=303,
            )
        result = row.get("result") or {}
        items = _detail_items_with_mapping(result.get("items") or [])
        mapping = load_receipt_item_categories()
        suggestions = sorted(
            set(store.categorizer.get_all_categories())
            | {c for c in mapping.values() if c}
            | {i.get("category") for i in items if i.get("category")},
            key=str.casefold,
        )
        return templates.TemplateResponse(
            request,
            "receipts_detail.html",
            {
                "title": "Beleg-Details",
                "nav": "receipts",
                "row": row,
                "result": result,
                "items": items,
                "category_suggestions": suggestions,
                "file_name": row.get("file") or resolved.name,
                "path": str(resolved),
                "is_manual": row.get("status") == "Manual",
                "date_extracted": row.get("date_extracted")
                or result.get("date_extracted")
                or "",
                "date_override": row.get("date_override")
                or result.get("date_override")
                or "",
                "effective_date": row.get("date") or result.get("date") or "",
                "message": message,
                "error": error,
            },
        )

    @app.post("/receipts/detail/manual")
    async def receipts_detail_manual_update(
        _: AuthDep,
        path: str = Form(""),
        merchant: str = Form(""),
        receipt_date: str = Form(""),
    ):
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        detail_url = f"/receipts/detail?path={quote(str(resolved))}"
        merchant = merchant.strip()
        try:
            parsed_date = date.fromisoformat(receipt_date.strip())
        except ValueError:
            return RedirectResponse(
                f"{detail_url}&error={quote('Bitte ein gültiges Datum angeben.')}",
                status_code=303,
            )
        if not merchant:
            return RedirectResponse(
                f"{detail_url}&error={quote('Händler darf nicht leer sein.')}",
                status_code=303,
            )
        if not receipts_db.update_manual_receipt(
            resolved, merchant=merchant, date=parsed_date.isoformat()
        ):
            return RedirectResponse(
                f"{detail_url}&error={quote('Manueller Beleg nicht gefunden.')}",
                status_code=303,
            )
        return RedirectResponse(
            f"{detail_url}&message={quote('Belegdetails gespeichert.')}",
            status_code=303,
        )

    @app.post("/receipts/detail/manual/items/update")
    async def receipts_detail_manual_item_update(
        _: AuthDep,
        path: str = Form(""),
        item_id: str = Form(""),
        description: str = Form(""),
        amount: str = Form(""),
        category: str = Form(""),
    ):
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        detail_url = f"/receipts/detail?path={quote(str(resolved))}"
        try:
            parsed_id = int(item_id)
        except ValueError:
            return RedirectResponse(
                f"{detail_url}&error={quote('Ungültige Position.')}",
                status_code=303,
            )
        parsed_description = description.strip()
        parsed_amount = _parse_line_amount(amount)
        if not parsed_description:
            error = "Beschreibung darf nicht leer sein."
        elif parsed_amount is None:
            error = "Betrag konnte nicht gelesen werden. Bitte z. B. 7,92 eingeben."
        else:
            error = ""
        if error:
            return RedirectResponse(
                f"{detail_url}&error={quote(error)}",
                status_code=303,
            )
        parsed_category = category.strip()
        if not receipts_db.update_manual_receipt_item(
            resolved,
            item_id=parsed_id,
            description=parsed_description,
            amount=parsed_amount,
            category=parsed_category,
        ):
            return RedirectResponse(
                f"{detail_url}&error={quote('Position nicht gefunden.')}",
                status_code=303,
            )
        set_receipt_item_category(parsed_description, parsed_category)
        return RedirectResponse(
            f"{detail_url}&message={quote('Position gespeichert.')}",
            status_code=303,
        )

    @app.post("/receipts/detail/date")
    async def receipts_detail_date(
        _: AuthDep,
        path: str = Form(""),
        date_override: str = Form(""),
        clear: str = Form(""),
    ):
        """Set or clear a permanent date_override (OCR date_extracted kept)."""
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        if clear:
            ok = receipts_db.set_date_override(resolved, None)
            msg = "Datumskorrektur entfernt."
        else:
            value = (date_override or "").strip()
            if value and not (
                len(value) == 10 and value[4] == "-" and value[7] == "-"
            ):
                return RedirectResponse(
                    f"/receipts/detail?path={quote(str(resolved))}"
                    f"&error={quote('Datum bitte als JJJJ-MM-TT eingeben.')}",
                    status_code=303,
                )
            ok = receipts_db.set_date_override(resolved, value or None)
            msg = "Datumskorrektur gespeichert." if value else "Datumskorrektur entfernt."
        if not ok:
            return RedirectResponse(
                f"/receipts?error={quote('Beleg nicht in der Datenbank gefunden.')}",
                status_code=303,
            )
        return RedirectResponse(
            f"/receipts/detail?path={quote(str(resolved))}&message={quote(msg)}",
            status_code=303,
        )


    @app.post("/receipts/detail/categories")
    async def receipts_detail_categories(request: Request, _: AuthDep):
        """Save Belegzeilen category mappings from the receipt detail form."""
        form = await request.form(max_fields=50_000)
        path = (form.get("path") or "").strip()
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        detail_url = f"/receipts/detail?path={quote(str(resolved))}"
        description = form.getlist("description")
        category = form.getlist("category")
        if len(category) < len(description):
            category = list(category) + [""] * (len(description) - len(category))
        amount_updates: list[tuple[int, float]] = []
        for raw_id, raw_amount in zip(form.getlist("item_id"), form.getlist("amount")):
            raw_id = (raw_id or "").strip()
            if not raw_id:
                continue
            try:
                item_id = int(raw_id)
            except ValueError:
                return RedirectResponse(
                    f"{detail_url}&error={quote('Ungültige Position.')}",
                    status_code=303,
                )
            amount = _parse_line_amount(raw_amount or "")
            if amount is None:
                return RedirectResponse(
                    f"{detail_url}&error={quote('Betrag konnte nicht gelesen werden. Bitte z. B. 7,92 eingeben.')}",
                    status_code=303,
                )
            amount_updates.append((item_id, amount))
        updated = 0
        for desc, cat in zip(description, category):
            desc = (desc or "").strip()
            if not desc:
                continue
            set_receipt_item_category(desc, (cat or "").strip())
            updated += 1
        amounts_changed = receipts_db.update_item_amounts(resolved, amount_updates)
        if updated == 0 and amounts_changed == 0:
            return RedirectResponse(
                f"{detail_url}&error={quote('Keine Änderungen zum Speichern.')}",
                status_code=303,
            )
        parts: list[str] = []
        if updated:
            parts.append(f"{updated} Zuordnung(en)")
        if amounts_changed:
            parts.append(
                f"{amounts_changed} Betrag" if amounts_changed == 1 else f"{amounts_changed} Beträge"
            )
        msg = quote(f"{' und '.join(parts)} gespeichert.")
        return RedirectResponse(f"{detail_url}&message={msg}", status_code=303)

    @app.post("/receipts/detail/items/add")
    async def receipts_detail_item_add(
        _: AuthDep,
        path: str = Form(""),
        descriptions: list[str] = Form(default=[], alias="description"),
        amounts: list[str] = Form(default=[], alias="amount"),
        categories: list[str] = Form(default=[], alias="category"),
    ):
        """Append one or more line items to this receipt."""
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        detail_url = f"/receipts/detail?path={quote(str(resolved))}"
        count = max(len(descriptions), len(amounts), len(categories))
        items: list[tuple[str, float, str]] = []
        for index in range(count):
            desc = descriptions[index].strip() if index < len(descriptions) else ""
            raw_amount = amounts[index].strip() if index < len(amounts) else ""
            cat = categories[index].strip() if index < len(categories) else ""
            if not desc and not raw_amount and not cat:
                continue
            line = index + 1
            if not desc:
                error = f"Zeile {line}: Beschreibung fehlt."
            elif not raw_amount:
                error = f"Zeile {line}: Betrag fehlt."
            else:
                parsed_amount = _parse_line_amount(raw_amount)
                if parsed_amount is None:
                    error = (
                        f"Zeile {line}: Betrag „{raw_amount}“ konnte nicht gelesen "
                        "werden. Bitte z. B. 7,92 eingeben."
                    )
                else:
                    items.append((desc, parsed_amount, cat))
                    continue
            return RedirectResponse(
                f"{detail_url}&error={quote(error)}",
                status_code=303,
            )
        if not items:
            return RedirectResponse(
                f"{detail_url}&error={quote('Keine Positionen eingegeben.')}",
                status_code=303,
            )

        for desc, parsed_amount, cat in items:
            new_id = receipts_db.add_receipt_item(
                resolved,
                description=desc,
                amount=parsed_amount,
                category=cat,
            )
            if new_id is None:
                return RedirectResponse(
                    f"/receipts?error={quote('Beleg nicht in der Datenbank gefunden.')}",
                    status_code=303,
                )
            if cat:
                set_receipt_item_category(desc, cat)
        return RedirectResponse(
            f"{detail_url}&message={quote(f'{len(items)} Position(en) hinzugefügt.')}",
            status_code=303,
        )

    @app.post("/receipts/detail/items/delete")
    async def receipts_detail_item_delete(request: Request, _: AuthDep):
        """Remove one line item from this receipt."""
        form = await request.form(max_fields=50_000)
        path = (form.get("path") or "").strip()
        resolved = resolve_under_receipts(path)
        if resolved is None:
            return RedirectResponse(
                f"/receipts?error={quote('Ungültiger Dateipfad.')}",
                status_code=303,
            )
        detail_url = f"/receipts/detail?path={quote(str(resolved))}"
        raw_id = (form.get("delete_id") or "").strip()
        try:
            item_id = int(raw_id)
        except ValueError:
            return RedirectResponse(
                f"{detail_url}&error={quote('Ungültige Position.')}",
                status_code=303,
            )
        if not receipts_db.delete_receipt_item(resolved, item_id):
            return RedirectResponse(
                f"{detail_url}&error={quote('Position nicht gefunden.')}",
                status_code=303,
            )
        return RedirectResponse(
            f"{detail_url}&message={quote('Position gelöscht.')}",
            status_code=303,
        )
