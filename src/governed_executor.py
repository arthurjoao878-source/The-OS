"""Entrypoint that Phoenix starts to open one approved program. A person never runs it.

Only the package beside this file may be used. An editable installation would otherwise lead to
another copy of The Hands, whose files are not the ones that the operator pinned in Phoenix.
"""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

    from theos.governed.executor import main

    raise SystemExit(main())
