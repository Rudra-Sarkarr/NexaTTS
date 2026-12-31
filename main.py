"""Entrypoint shim for hosting panels that launch main.py by default."""

from bot import main

if __name__ == "__main__":
    raise SystemExit(main())
