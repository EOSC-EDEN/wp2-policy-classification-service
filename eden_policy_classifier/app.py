import os
import connexion
from eden_policy_classifier.classes.detector import PolicyDetector
from flask import current_app
import argparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
yamlfile = os.path.join(BASE_DIR, "yaml", "swagger.yaml")


def create_app():
    app = connexion.App(__name__, specification_dir=BASE_DIR)
    app.add_api(
        yamlfile,
        arguments={'title': 'Policy Classifier'},
        pythonic_params=True
    )
    app.app.json.sort_keys = False

    with app.app.app_context():
        current_app.detector = PolicyDetector()

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Policy Classification REST Server"
    )

    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="IP address to bind to (default: 0.0.0.0)"
    )

    parser.add_argument(
        "--port",
        type=int,
        default=1072,
        help="Port to listen on (default: 1072)"
    )

    args = parser.parse_args()

    app = create_app()
    app.run(host=args.host, port=args.port)
