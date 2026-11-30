"""uvicorn factory: builds the app from the config file named by $EC_CTRLPLANE_CONFIG."""

from __future__ import annotations

from fastapi import FastAPI

from ec_ctrlplane.app import create_app
from ec_ctrlplane.config import load_settings


def create() -> FastAPI:
    return create_app(load_settings())
