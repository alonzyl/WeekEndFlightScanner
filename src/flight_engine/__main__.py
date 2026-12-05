"""Allow `python -m flight_engine` invocation."""

from flight_engine.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
