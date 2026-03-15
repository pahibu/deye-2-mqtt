# main placeholder

#!/usr/bin/env python3
"""deye2mqtt – Main entrypoint.

This module intentionally contains only startup/bootstrapping code:
- configure logging
- hand off execution to the runner

All business logic lives in `deye2mqtt.runner`.
"""

from __future__ import annotations

import logging
import sys

from deye2mqtt.runner import main as run


def setup_logging() -> None:
    """Configure default logging for CLI/systemd usage."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s | %(message)s",
    )


def main() -> None:
    setup_logging()

    try:
        run()
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Shutdown requested by user (Ctrl+C)")
    except Exception:
        logging.getLogger(__name__).exception("Fatal error")
        sys.exit(1)


if __name__ == "__main__":
    main()