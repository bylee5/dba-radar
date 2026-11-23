"""WSGI 진입점: waitress-serve --listen=0.0.0.0:8080 --call "wsgi:application" """
import os

from app import create_app


def application():
    return create_app(os.environ.get("DBARADAR_CONFIG"), demo=os.environ.get("DBARADAR_DEMO") == "1")
