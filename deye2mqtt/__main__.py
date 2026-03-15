"""Package entrypoint.

Allows running the project via:

    python -m deye2mqtt

"""

from .runner import main


if __name__ == "__main__":
    main()