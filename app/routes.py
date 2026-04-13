import json
import csv
from datetime import datetime
from io import StringIO
from pathlib import Path

from flask import Blueprint, Response, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for

from .models import DocumentRecord, LineItem, db
from .services.document_processor import DocumentProcessor
from .services.dropbox_client import DropboxClient, DropboxUploadError

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def queue():
    status_filter = request.args.get("status", "").strip()
    query = DocumentRecord.query.order_by(DocumentRecord.created_at.desc())
    if status_filter:
        query = query.filter_by(status=status_filter)

    records = query.all()
    statuses = [
        "pending_review",
        "ready_for_ezyvet_entry",
        "needs_manager_review",
        "incomplete",
        "error",
    ]
    folder_counts = get_folder_counts()
    error_records = (
        DocumentRecord.query.filter(DocumentRecord.extraction_error.isnot(None))
        .order_by(DocumentRecord.updated_at.desc())
        .limit(5)
        .all()
    )
    return render_template(
        "queue.html",
        records=records,
        statuses=statuses,
        status_filter=status_filter,
        folder_counts=folder_counts,
        error_records=error_records,
        display_date=display_date,
    )


@main_bp.route("/records/<int:record_id>/quick-edit", methods=["POST"])
def quick_edit_record(record_id: int):
    record = DocumentRecord.query.get_or_404(record_id)
    record.vendor_name = request.form.get("vendor_name", "").strip() or None
    record.document_type = request.form.get("document_type", "").strip() or None
    record.document_number = request.form.get("document_number", "").strip() or None
    record.document_date = normalize_date_input(request.form.get("document_date", ""))
    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify(
            {
                "ok": True,
                "record_id": record.id,
                "vendor_name": record.vendor_name or "",
                "document_number": record.document_number or "",
                "document_date": display_date(record.document_date),
                "document_type": record.document_type or "",
            }
        )
    flash(f"Updated record {record.id}.", "success")
    return redirect(url_for("main.queue"))


@main_bp.route("/actions/scan-incoming", methods=["POST"])
def scan_incoming():
    processor = DocumentProcessor()
    count = processor.process_incoming_folder()
    flash(f"Scanned Incoming folder. Processed {count} file(s).", "success")
    return redirect(url_for("main.queue"))


@main_bp.route("/actions/recover-processing", methods=["POST"])
def recover_processing():
    processor = DocumentProcessor()
    count = processor.recover_processing_folder()
    flash(f"Recovered {count} file(s) from Processing into the review queue.", "success")
    return redirect(url_for("main.queue"))


@main_bp.route("/actions/clear-queue", methods=["POST"])
def clear_queue():
    deleted_files = clear_workflow_pdfs()
    db.session.query(DocumentRecord).delete()
    db.session.commit()
    flash(f"Cleared queue and removed {deleted_files} workflow PDF(s).", "success")
    return redirect(url_for("main.queue"))


@main_bp.route("/records/<int:record_id>", methods=["GET", "POST"])
def review_record(record_id: int):
    record = DocumentRecord.query.get_or_404(record_id)
    extraction_payload = load_extraction_payload(record)

    if request.method == "POST":
        processor = DocumentProcessor()
        action = request.form.get("action", "save")
        apply_review_form(record, request.form, processor)

        if action == "add_line":
            db.session.add(
                LineItem(
                    document=record,
                    line_number=len(record.line_items) + 1,
                    description="",
                    confirmed_correct=False,
                    item_present=False,
                )
            )
            db.session.commit()
            flash("Added a blank line item.", "success")
            return redirect(url_for("main.review_record", record_id=record.id))

        if action.startswith("delete_line_"):
            line_id = parse_line_action_id(action, "delete_line_")
            line = next((item for item in record.line_items if item.id == line_id), None)
            if line_id is None or line is None:
                flash("That line item could not be found.", "error")
            else:
                remaining_lines = [item for item in record.line_items if item.id != line.id]
                db.session.delete(line)
                resequence_line_numbers(remaining_lines)
                db.session.commit()
                flash("Deleted line item.", "success")
            return redirect(url_for("main.review_record", record_id=record.id))

        record.reviewed_by = request.form.get("reviewed_by", "").strip() or current_app.config["REVIEWER_NAME_DEFAULT"]
        new_status = request.form.get("status", record.status)
        if action == "approve":
            new_status = "ready_for_ezyvet_entry"
        record.status = new_status
        record.review_summary = request.form.get("review_summary", "").strip() or None
        record.reviewed_at = datetime.utcnow()
        db.session.commit()

        if new_status in {"ready_for_ezyvet_entry", "needs_manager_review", "incomplete", "error"}:
            processor.move_record_file_for_status(record, new_status)
        if action == "approve":
            processor.apply_approval_rename(record)

        flash("Review saved.", "success")
        return redirect(url_for("main.review_record", record_id=record.id))

    return render_template("review.html", record=record, extraction_payload=extraction_payload, display_date=display_date)


@main_bp.route("/records/<int:record_id>/reprocess", methods=["POST"])
def reprocess_record(record_id: int):
    record = DocumentRecord.query.get_or_404(record_id)
    processor = DocumentProcessor()
    processor.reprocess_record(record)
    flash("Extraction re-ran for this PDF.", "success")
    return redirect(url_for("main.review_record", record_id=record.id))


@main_bp.route("/records/<int:record_id>/upload-dropbox", methods=["POST"])
def upload_to_dropbox(record_id: int):
    record = DocumentRecord.query.get_or_404(record_id)
    processor = DocumentProcessor()
    if not record.rename_filename:
        processor.apply_approval_rename(record)

    client = DropboxClient(
        access_token=current_app.config["DROPBOX_ACCESS_TOKEN"],
        upload_folder=current_app.config["DROPBOX_UPLOAD_FOLDER"],
    )
    try:
        record.dropbox_status = "uploading"
        db.session.commit()
        uploaded_path = client.upload_file(record.current_file_path, record.rename_filename or record.stored_filename)
        record.dropbox_status = "uploaded"
        record.dropbox_path = uploaded_path
        record.dropbox_uploaded_at = datetime.utcnow()
        db.session.commit()
        flash("Uploaded to Dropbox.", "success")
    except DropboxUploadError as exc:
        record.dropbox_status = "failed"
        db.session.commit()
        flash(str(exc), "error")
    return redirect(url_for("main.review_record", record_id=record.id))


@main_bp.route("/exports/ezyvet.csv")
def export_ezyvet_csv():
    records = (
        DocumentRecord.query.filter_by(status="ready_for_ezyvet_entry")
        .order_by(DocumentRecord.created_at.desc())
        .all()
    )
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "record_id",
            "batch_number",
            "vendor_name",
            "document_number",
            "document_date",
            "line_number",
            "description",
            "quantity",
            "unit_price",
            "line_total",
        ]
    )
    for record in records:
        for line in record.line_items:
            writer.writerow(
                [
                    record.id,
                    record.batch_number or "",
                    record.vendor_name or "",
                    record.document_number or "",
                    record.document_date or "",
                    line.line_number,
                    line.description,
                    first_present_number(line.qty_received, line.actual_quantity_received),
                    first_present_number(line.package_price, line.extracted_unit_price),
                    first_present_number(line.extended_price, line.extracted_line_total),
                ]
            )
        record.exported_to_ezyvet_manual = True
    db.session.commit()

    payload = output.getvalue()
    return Response(
        payload,
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=ezyvet_inventory_export.csv"},
    )


@main_bp.route("/ezyvet-checklist")
def ezyvet_checklist():
    ready_count = DocumentRecord.query.filter_by(status="ready_for_ezyvet_entry").count()
    exported_count = DocumentRecord.query.filter_by(exported_to_ezyvet_manual=True).count()
    return render_template("ezyvet_checklist.html", ready_count=ready_count, exported_count=exported_count)


@main_bp.route("/records/<int:record_id>/pdf")
def view_pdf(record_id: int):
    record = DocumentRecord.query.get_or_404(record_id)
    return send_file(record.current_file_path, mimetype="application/pdf")


def load_extraction_payload(record: DocumentRecord) -> dict:
    if not record.raw_extraction_json:
        return {}

    try:
        return json.loads(record.raw_extraction_json)
    except json.JSONDecodeError:
        return {}


def get_folder_counts() -> dict:
    def count_pdfs(path_value: str) -> int:
        return len(list(Path(path_value).glob("*.pdf")))

    return {
        "incoming": count_pdfs(current_app.config["WATCH_FOLDER"]),
        "processing": count_pdfs(current_app.config["PROCESSING_FOLDER"]),
        "reviewed": count_pdfs(current_app.config["REVIEWED_FOLDER"]),
        "error": count_pdfs(current_app.config["ERROR_FOLDER"]),
    }


def clear_workflow_pdfs() -> int:
    folder_keys = ["WATCH_FOLDER", "PROCESSING_FOLDER", "REVIEWED_FOLDER", "ERROR_FOLDER"]
    deleted_count = 0
    for key in folder_keys:
        folder = Path(current_app.config[key])
        for pdf_path in folder.glob("*.pdf"):
            pdf_path.unlink(missing_ok=True)
            deleted_count += 1
    return deleted_count


def normalize_date_input(value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return None

    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(cleaned, fmt)
            return parsed.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return cleaned


def display_date(value: str | None) -> str:
    if not value:
        return ""

    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed.strftime("%m/%d/%Y")
        except ValueError:
            continue
    return value


def apply_review_form(record: DocumentRecord, form_data, processor: DocumentProcessor) -> None:
    record.vendor_name = form_data.get("vendor_name", "").strip() or None
    record.document_type = form_data.get("document_type", "").strip() or None
    record.document_number = form_data.get("document_number", "").strip() or None
    record.document_date = normalize_date_input(form_data.get("document_date", ""))

    for line in record.line_items:
        line.confirmed_correct = form_data.get(f"confirmed_correct_{line.id}") == "on"
        line.item_present = form_data.get(f"item_present_{line.id}") == "on"
        line.description = form_data.get(f"description_{line.id}", "").strip()
        line.qty_shipped = processor.parse_optional_float(form_data.get(f"qty_shipped_{line.id}"))
        line.qty_received = processor.parse_optional_float(form_data.get(f"qty_received_{line.id}"))
        line.units_per_package = processor.parse_optional_float(form_data.get(f"units_per_package_{line.id}"))
        line.pack_type = form_data.get(f"pack_type_{line.id}", "").strip() or None
        line.total_units_received = processor.parse_optional_float(form_data.get(f"total_units_received_{line.id}"))
        line.package_price = processor.parse_optional_float(form_data.get(f"package_price_{line.id}"))
        line.extended_price = processor.parse_optional_float(form_data.get(f"extended_price_{line.id}"))
        line.extracted_quantity = line.qty_shipped
        line.extracted_unit_price = line.package_price
        line.extracted_line_total = line.extended_price
        line.actual_quantity_received = line.qty_received
        line.lot_number = form_data.get(f"lot_number_{line.id}", "").strip() or None
        line.expiration_date = normalize_date_input(form_data.get(f"expiration_date_{line.id}", ""))
        line.discrepancy_notes = form_data.get(f"discrepancy_notes_{line.id}", "").strip() or None


def parse_line_action_id(action: str, prefix: str) -> int | None:
    try:
        return int(action.removeprefix(prefix))
    except ValueError:
        return None


def resequence_line_numbers(lines: list[LineItem]) -> None:
    for index, line in enumerate(lines, start=1):
        line.line_number = index


def first_present_number(*values):
    for value in values:
        if value is not None:
            return value
    return ""
