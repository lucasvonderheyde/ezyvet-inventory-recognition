import logging
from pathlib import Path

from flask import Flask
from sqlalchemy import text

from .config import Config
from .models import db
from .routes import main_bp
from .services.watcher import FileWatcherService

watcher_service = FileWatcherService()


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)

    configure_logging(app)
    ensure_storage_dirs(app)

    db.init_app(app)

    with app.app_context():
        db.create_all()
        ensure_line_item_columns()

    app.register_blueprint(main_bp)

    if app.config["WATCHER_ENABLED"]:
        watcher_service.start(app)
        app.logger.info("Folder watcher enabled for %s", app.config["WATCH_FOLDER"])
    else:
        app.logger.info("Folder watcher disabled by configuration")

    return app


def configure_logging(app: Flask) -> None:
    level_name = app.config.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    app.logger.setLevel(level)


def ensure_storage_dirs(app: Flask) -> None:
    folder_keys = [
        "WATCH_FOLDER",
        "PROCESSING_FOLDER",
        "REVIEWED_FOLDER",
        "ERROR_FOLDER",
    ]
    for key in folder_keys:
        Path(app.config[key]).mkdir(parents=True, exist_ok=True)


def ensure_line_item_columns() -> None:
    required_columns = {
        "qty_shipped": "ALTER TABLE line_items ADD COLUMN qty_shipped FLOAT",
        "qty_received": "ALTER TABLE line_items ADD COLUMN qty_received FLOAT",
        "units_per_package": "ALTER TABLE line_items ADD COLUMN units_per_package FLOAT",
        "pack_type": "ALTER TABLE line_items ADD COLUMN pack_type VARCHAR(50)",
        "total_units_received": "ALTER TABLE line_items ADD COLUMN total_units_received FLOAT",
        "package_price": "ALTER TABLE line_items ADD COLUMN package_price FLOAT",
        "extended_price": "ALTER TABLE line_items ADD COLUMN extended_price FLOAT",
    }
    existing_columns = {
        row[1]
        for row in db.session.execute(text("PRAGMA table_info(line_items)")).fetchall()
    }
    for column_name, alter_sql in required_columns.items():
        if column_name not in existing_columns:
            db.session.execute(text(alter_sql))
    db.session.commit()
