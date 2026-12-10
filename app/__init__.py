"""Night Watch. Loads a local .env (if present) before any module reads its settings.

Variables already set in the environment (e.g. on the host) always win.
"""
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:  # python-dotenv ships with uvicorn[standard]; without it, use real env vars
    pass
