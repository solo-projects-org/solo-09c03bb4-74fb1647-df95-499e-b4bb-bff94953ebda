"""报纸摘录隔离评测 Web 应用包。"""
import os

from . import db


def create_app(test_config=None):
    from flask import Flask

    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-secret-change-me"),
        DB_PATH=os.environ.get("NEWSPAPER_DB", "/data/app.db"),
        DOWNLOAD_SLEEP=float(os.environ.get("DOWNLOAD_SLEEP", "1.0")),
    )
    if test_config:
        app.config.update(test_config)

    os.makedirs(os.path.dirname(app.config["DB_PATH"]) or ".", exist_ok=True)

    # 建表（幂等），并在启动时确认 WAL 可用。
    conn = db.connect(app.config["DB_PATH"])
    try:
        db.init_db(conn)
    finally:
        conn.close()

    db.init_app(app)

    from .routes import bp

    app.register_blueprint(bp)
    return app
