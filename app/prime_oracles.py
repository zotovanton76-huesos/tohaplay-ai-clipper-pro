import re
from html import unescape
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


class _PageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.links = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag in ("script", "style", "noscript", "svg"):
            self.skip_depth += 1
        elif tag in ("br", "p", "div", "li", "h1", "h2", "h3", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self.skip_depth:
            self.skip_depth -= 1
        elif tag in ("p", "div", "li", "h1", "h2", "h3", "section"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            value = data.strip()
            if value:
                self.parts.append(value)


def is_prime_oracles_campaign_url(value: str) -> bool:
    try:
        parsed = urlparse(value.strip())
        return (
            parsed.scheme == "https"
            and (parsed.hostname or "").lower() in ("primeoracles.com", "www.primeoracles.com")
            and parsed.path.startswith("/rewards/")
        )
    except Exception:
        return False


def _youtube_links(values):
    found = []
    pattern = re.compile(
        r"https?://(?:(?:www|m)\\.)?(?:youtube\\.com/(?:watch\\?[^\\s\"'<>]*|shorts/[^\\s\"'<>/?]+|live/[^\\s\"'<>/?]+)|youtu\\.be/[^\\s\"'<>/?]+)",
        re.I,
    )
    for value in values:
        value = unescape(str(value)).replace("\\/", "/").replace("&amp;", "&")
        for match in pattern.findall(value):
            clean = match.rstrip(".,);]")
            if clean not in found:
                found.append(clean)
    return found


def fetch_campaign(url: str) -> dict:
    if not is_prime_oracles_campaign_url(url):
        raise ValueError("Нужна HTTPS-ссылка на карточку Prime Oracles /rewards/...")
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "ru,en;q=0.8",
        },
    )
    try:
        with urlopen(request, timeout=25) as response:
            raw = response.read(5 * 1024 * 1024)
            charset = response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        raise RuntimeError(f"Prime Oracles вернул HTTP {exc.code}. Возможно, карточка закрыта авторизацией.") from exc
    except (URLError, TimeoutError) as exc:
        raise RuntimeError("Не удалось подключиться к Prime Oracles. Попробуй позже.") from exc

    html = raw.decode(charset, errors="replace")
    parser = _PageText()
    parser.feed(html)
    text = re.sub(r"[ \t]+", " ", " ".join(parser.parts))
    text = re.sub(r"\n\s*\n+", "\n", text).strip()

    meta = re.findall(
        r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']+)["\']',
        html, flags=re.I,
    )
    if meta:
        text += "\n" + " ".join(meta)

    useful = len(text) >= 180 and any(
        marker in text.lower()
        for marker in ("campaign", "description", "requirements", "платформ", "аудитория", "тип")
    )
    if not useful:
        raise RuntimeError(
            "Сервер получил только оболочку страницы Prime Oracles, а не требования. "
            "Нельзя надёжно смонтировать ролик, пока карточка не отдаёт текст."
        )

    youtube_urls = _youtube_links([html, text, *parser.links])
    return {
        "url": url,
        "text": text[:30000],
        "title": text.splitlines()[0][:180] if text else "Кампания Prime Oracles",
        "youtube_urls": youtube_urls,
    }
