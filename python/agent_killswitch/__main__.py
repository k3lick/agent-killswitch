"""python -m agent_killswitch — run the kill switch daemon."""

from .daemon import main

if __name__ == "__main__":
    raise SystemExit(main())
