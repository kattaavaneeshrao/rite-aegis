"""Process entry point: `uvicorn sdlc_public_api.main:app`. Settings come from the environment.

`create_app` loads the signing key from `signing_key_file` when no signer is passed, so the process
refuses to start if the key is missing. Logs are JSON lines on stderr (`PUBLIC_API_LOG_FORMAT=text` for a terminal).
"""

from sdlc_public_api.app import create_app
from sdlc_public_api.logs import configure_logging
from sdlc_public_api.settings import get_settings

settings = get_settings()
configure_logging(settings.log_level, settings.log_format)
app = create_app(settings)
