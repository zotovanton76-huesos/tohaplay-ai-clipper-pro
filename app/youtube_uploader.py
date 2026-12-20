import logging
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from .config import settings

logger = logging.getLogger(__name__)

YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
SCOPES = [YOUTUBE_UPLOAD_SCOPE]
_PENDING_AUTH = {}  # state -> PKCE code_verifier; kept only until callback
_PENDING_LOCK = threading.Lock()
_HTTP_SERVER = None


def _oauth_is_configured():
    return bool(
        settings.youtube_client_id
        and settings.youtube_client_secret
        and settings.youtube_redirect_uri
    )


def _client_config():
    if not _oauth_is_configured():
        raise RuntimeError(
            "YouTube OAuth ещё не настроен. В Railway добавь "
            "YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET и YOUTUBE_REDIRECT_URI."
        )
    return {
        "web": {
            "client_id": settings.youtube_client_id,
            "client_secret": settings.youtube_client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [settings.youtube_redirect_uri],
        }
    }


def create_authorization_url():
    state = secrets.token_urlsafe(32)
    flow = Flow.from_client_config(
        _client_config(),
        scopes=SCOPES,
        state=state,
        autogenerate_code_verifier=True,
    )
    flow.redirect_uri = settings.youtube_redirect_uri
    url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )

    # Google requires the original PKCE verifier when the authorization code
    # is exchanged. Keep it server-side, keyed by the CSRF state, never in URLs.
    code_verifier = flow.code_verifier
    if not code_verifier:
        raise RuntimeError("Google OAuth did not generate a PKCE code verifier.")

    with _PENDING_LOCK:
        _PENDING_AUTH[state] = code_verifier
    return url


def _save_credentials(credentials):
    token_path = Path(settings.youtube_token_path)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = token_path.with_suffix(token_path.suffix + ".tmp")
    temporary_path.write_text(credentials.to_json(), encoding="utf-8")
    temporary_path.replace(token_path)
    try:
        token_path.chmod(0o600)
    except OSError:
        logger.warning("Could not restrict YouTube token file permissions.")


def complete_authorization(code, state):
    with _PENDING_LOCK:
        code_verifier = _PENDING_AUTH.pop(state, None) if state else None

    if not code_verifier:
        raise RuntimeError(
            "Не найден PKCE verifier для этой OAuth-сессии. "
            "Запусти /youtube_connect заново и заверши авторизацию в том же процессе."
        )

    flow = Flow.from_client_config(
        _client_config(),
        scopes=SCOPES,
        state=state,
        code_verifier=code_verifier,
        autogenerate_code_verifier=False,
    )
    flow.redirect_uri = settings.youtube_redirect_uri
    flow.fetch_token(code=code)
    _save_credentials(flow.credentials)


def _get_credentials():
    token_path = Path(settings.youtube_token_path)
    if not token_path.exists():
        raise RuntimeError(
            "YouTube-канал ещё не подключён. В Telegram выполни /youtube_connect."
        )

    credentials = Credentials.from_authorized_user_file(
        str(token_path),
        scopes=SCOPES,
    )
    if credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
        _save_credentials(credentials)

    if not credentials.valid:
        raise RuntimeError(
            "Авторизация YouTube недействительна. Повтори подключение командой /youtube_connect."
        )
    return credentials


def is_youtube_connected():
    try:
        _get_credentials()
        return True
    except Exception:
        return False


def upload_youtube_short(video_path, title, description=None):
    credentials = _get_credentials()
    youtube = build(
        "youtube",
        "v3",
        credentials=credentials,
        cache_discovery=False,
    )

    clean_title = (str(title or "Новый YouTube Short").strip() or "Новый YouTube Short")[:100]
    clean_description = (
        description
        or f"{clean_title}\n\n#Shorts #игрушки"
    )[:5000]

    body = {
        "snippet": {
            "title": clean_title,
            "description": clean_description,
            "tags": ["Shorts", "игрушки", "детские видео"],
            "categoryId": "24",
        },
        "status": {
            "privacyStatus": "public",
            "selfDeclaredMadeForKids": settings.youtube_made_for_kids,
        },
    }

    media = MediaFileUpload(
        str(video_path),
        mimetype="video/mp4",
        resumable=True,
        chunksize=8 * 1024 * 1024,
    )
    request = youtube.videos().insert(
        part="snippet,status",
        body=body,
        media_body=media,
    )

    response = None
    while response is None:
        _, response = request.next_chunk()

    video_id = response.get("id")
    if not video_id:
        raise RuntimeError("YouTube не вернул ID загруженного видео.")

    return f"https://www.youtube.com/shorts/{video_id}"


def start_oauth_callback_server():
    global _HTTP_SERVER

    if not _oauth_is_configured():
        logger.info(
            "YouTube OAuth callback server is not started: OAuth variables are not configured yet."
        )
        return

    if _HTTP_SERVER is not None:
        return

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)

            if parsed.path == "/":
                self._respond(
                    200,
                    "TohaPlay YouTube connection service is running. "
                    "Return to Telegram to connect your channel.",
                )
                return

            if parsed.path != "/oauth2callback":
                self._respond(404, "Not found.")
                return

            query = parse_qs(parsed.query)
            error = query.get("error", [None])[0]
            if error:
                self._respond(
                    400,
                    "Google authorization was not completed. "
                    "Return to Telegram and try /youtube_connect again.",
                )
                return

            code = query.get("code", [None])[0]
            state = query.get("state", [None])[0]
            if not code or not state:
                self._respond(400, "Missing authorization code or state.")
                return

            try:
                complete_authorization(code, state)
            except Exception:
                logger.exception("YouTube OAuth callback failed.")
                self._respond(
                    400,
                    "Could not connect the YouTube channel. "
                    "Return to Telegram and check the bot logs.",
                )
                return

            self._respond(
                200,
                "YouTube channel connected successfully. "
                "Return to Telegram and choose worker number 3.",
            )

        def _respond(self, status, message):
            body = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<title>TohaPlay</title></head><body>"
                "<h2>TohaPlay AI Clipper PRO</h2><p>"
                + message
                + "</p></body></html>"
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            # Do not log callback query strings: they can contain auth codes.
            logger.info("YouTube OAuth callback request: %s", self.path.split("?")[0])

    try:
        _HTTP_SERVER = ThreadingHTTPServer(
            ("0.0.0.0", settings.youtube_http_port),
            CallbackHandler,
        )
        _HTTP_SERVER.daemon_threads = True
        thread = threading.Thread(
            target=_HTTP_SERVER.serve_forever,
            name="youtube-oauth-callback",
            daemon=True,
        )
        thread.start()
        logger.info(
            "YouTube OAuth callback server listening on port %d.",
            settings.youtube_http_port,
        )
    except OSError:
        logger.exception("Could not start the YouTube OAuth callback server.")
        raise
