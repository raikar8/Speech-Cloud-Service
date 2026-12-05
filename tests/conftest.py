import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "clients"), os.path.join(ROOT, "loadtest")):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("MODELS_DIR", os.path.join(ROOT, "models"))
