"""Server-side environment loading and integration credential lookup."""

import os
from pathlib import Path

from dotenv import load_dotenv


def load_environment():
    """Load local settings without replacing values injected by the deployment."""
    env_file = os.getenv("VIRGO_ENV_FILE")
    path = Path(env_file).expanduser() if env_file else Path(__file__).with_name(".env")
    load_dotenv(path, override=False)


def llm_api_key():
    return os.getenv("LLM_API_KEY")


def embedding_api_key():
    return os.getenv("EMBEDDING_API_KEY") or llm_api_key()


def cloudbeds_credentials():
    return (
        os.getenv("CLOUDBEDS_API_TOKEN", "").strip(),
        os.getenv("CLOUDBEDS_PROPERTY_ID", "").strip(),
    )


def mews_client_token():
    return (os.getenv("MEWS_CLIENT_TOKEN") or os.getenv("Mews_ClientToken", "")).strip()


def mews_access_token():
    return (os.getenv("MEWS_ACCESS_TOKEN") or os.getenv("Mews_AccessToken", "")).strip()


def property_secret(variable):
    return os.getenv(variable, "").strip() if variable else ""
