"""Allow ``python3 -m pibridge`` execution."""

from .cli import main


if __name__ == "__main__":
    raise SystemExit(main())
