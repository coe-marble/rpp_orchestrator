import logging
from typing import Any


__all__ = ["main"]


def main(*args: Any, **kwargs: Any) -> int:
    # Do not import the Qt application module when this package is inspected
    # by a non-GUI command.  Qt is required only when the GUI is launched.
    try:
        from .main import main as gui_main
    except ModuleNotFoundError as error:
        if not (error.name == "PyQt6" or (error.name or "").startswith("PyQt6.")):
            raise
        logging.getLogger(__name__).error(
            "The workspace GUI requires PyQt6. "
            "Install it with rpp_dev/setup.sh --install --with-pyqt6."
        )
        return 1

    return gui_main(*args, **kwargs)
