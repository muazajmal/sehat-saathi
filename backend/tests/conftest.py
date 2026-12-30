"""Runs before any test module is imported, so app settings always see a fresh temporary database."""
import os
import tempfile

# TEST_DATABASE_URL: an empty throwaway Postgres database, to test on what production uses.
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["GEMINI_API_KEY"] = ""  # rules-only, no network in tests
os.environ["SEED_DEMO"] = "1"
os.environ["OPEN_DESK"] = "1"  # older tests use the desk without logging in; test_auth.py turns this off
# Never call a real webhook from tests.
os.environ["N8N_EMAIL_WEBHOOK"] = "off"
for _hook in ("N8N_ESCALATION_WEBHOOK", "N8N_DISPATCH_WEBHOOK", "N8N_NOTIFY_WEBHOOK", "N8N_SOS_WEBHOOK", "WHATSAPP_TOKEN"):
    os.environ[_hook] = ""
