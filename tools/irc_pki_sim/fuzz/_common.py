"""Shared setup for the atheris harnesses."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PACKAGE = os.path.dirname(HERE)


def setup_environment() -> None:
    """The simulator's modules import each other by bare name (`import
    grammar as g`), so its directory has to be on the path."""
    if PACKAGE not in sys.path:
        sys.path.insert(0, PACKAGE)
