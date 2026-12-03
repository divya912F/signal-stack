"""Signal Stack — company intelligence & executive briefing engine."""
from __future__ import annotations

import logging
import os

from flask import Flask

from .config import settings

__version__ = "1.3.0"


def create_app(start_scheduler: bool | None = None) -> Flask:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from . import db, scheduler, web

    settings.ensure_dirs()
    db.init_db()
    app = Flask(__name__)
    app.secret_key = settings.secret_key
    app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024
    app.register_blueprint(web.bp)
    web.init_auth(app)
    web.init_csrf(app)
    run_sched = settings.scheduler_enabled if start_scheduler is None else start_scheduler
    recovered = db.recover_interrupted_runs()
    if recovered:
        logging.getLogger(__name__).warning("marked %d interrupted run(s) as failed", recovered)
    # with the Flask reloader, only start in the serving child process
    if run_sched and (os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not app.debug):
        scheduler.start_background()
    return app
