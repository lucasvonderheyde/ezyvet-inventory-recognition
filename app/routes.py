import json
import csv
from datetime import datetime
from io import StringIO
from pathlib import Path

from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, send_file, url_for

from .models import DocumentRecord, db
from .services.document_processor import DocumentProcessor
from .services.dropbox_client import DropboxClient, DropboxUploadError

main_bp = Blueprint("main", __name__)


@main_bp.route("/")
def queue():
    status_filter = request.args.get("status", "").strip()
    batch_filter = request.args.get("batch", "").strip()
    query = DocumentRecord.query.order_by(DocumentRecord.created_at.desc())
    if status_filter:
        query = query.filter_by(status=status_filter)
    if batch_filter:
        query = query.filter(DocumentRecord.batch_number == batch_filter)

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
        batch_filter=batch_filter,
        folder_counts=folder_counts,
        error_records=error_records,
    )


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


@main_bp.route("/records/<int:record_id>", methods=["GET", "POST"])
def review_record(record_id: int):
    record = DocumentRecord.query.get_or_404(record_id)
    extraction_payload = load_extraction_payload(record)

    if request.method == "POST":
        processor = DocumentProcessor()
        action = request.form.get("action", "save")
        for line in record.line_items:
            line.confirmed_correct = request.form.get(f"confirmed_correct_{line.id}") == "on"
            line.item_present = request.form.get(f"item_present_{line.id}") == "on"
            line.actual_quantity_received = processor.parse_optional_float(
                request.form.get(f"actual_quantity_received_{line.id}")
            )
            line.lot_number = request.form.get(f"lot_number_{line.id}", "").strip() or None
            line.expiration_date = request.form.get(f"expiration_date_{line.id}", "").strip() or None
            line.discrepancy_notes = request.form.get(f"discrepancy_notes_{line.id}", "").strip() or None

        record.batch_number = request.form.get("batch_number", "").strip() or None
        if record.batch_number:
            record.batch_source = "manual"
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

    return render_template("review.html", record=record, extraction_payload=extraction_payload)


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
                    line.actual_quantity_received if line.actual_quantity_received is not None else "",
                    line.extracted_unit_price if line.extracted_unit_price is not None else "",
                    line.extracted_line_total if line.extracted_line_total is not None else "",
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
