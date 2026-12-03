"""CLI entrypoint so `python -m validator --run-folder ...` works directly."""

from validator.evaluate import main

if __name__ == "__main__":
    raise SystemExit(main())
