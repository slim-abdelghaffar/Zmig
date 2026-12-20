import os
import sys
import tempfile

_home = tempfile.mkdtemp(prefix="zmig-test-")
os.environ["ZMIG_HOME"] = _home
os.environ["ZMIG_UI_PASSWORD"] = "test-pw"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.db import init_db  # noqa: E402

init_db()

from app import settings  # noqa: E402

settings.save({"tuning": {"paused": True}})  # aucun job réel exécuté pendant les tests
