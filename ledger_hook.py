"""Fast launcher for the Claude Code hook.

Registered as `<venv python> -S <this file>`. `-S` skips site-packages
processing (the editable-install finder alone costs ~40 ms at every start);
the ledger is stdlib-only, so it only needs this folder on sys.path.
Equivalent to `python -m agent_ledger.hooks`, just quicker to start.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from agent_ledger.hooks import main
    main()
finally:
    os._exit(0)
