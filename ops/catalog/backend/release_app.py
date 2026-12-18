"""Retain all production routes; register only the new read contracts."""
from catalog_api import app, _d
from catalog_v2 import install
install(app, _d)
