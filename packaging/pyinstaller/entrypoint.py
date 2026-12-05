from __future__ import annotations

import multiprocessing

from otomekairo.run import main


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
