"""Project-root conftest: make the ``bot`` package importable for tests."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
