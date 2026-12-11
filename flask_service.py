import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, request
from werkzeug.serving import make_server


def create_app(log_path):
    app = Flask(__name__)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.touch()

    @app.get("/status")
    def status():
        return jsonify(service="lab", state="ready")

    @app.after_request
    def record_request(response):
        response.headers["X-Lab-Backend"] = "Flask"
        row = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "step": request.headers.get("X-Lab-Step", ""),
            "uri": request.path,
            "http": response.status_code,
        }
        with log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
        return response

    return app


def status_server(log_path):
    return make_server("127.0.0.1", 18081, create_app(log_path))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, default=Path("logs/origin.jsonl"))
    args = parser.parse_args()
    with status_server(args.log) as server:
        server.serve_forever()
