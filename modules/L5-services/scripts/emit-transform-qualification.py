#!/usr/bin/env python3
"""Re-read Product and executor observations before emitting qualification."""

from l5_services.adapters.transform.qualification_release import main


if __name__ == "__main__":
    main(emitter=True)
