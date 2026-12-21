import re
from urllib.parse import urlsplit

_HOSTS = {"29cm.co.kr", "www.29cm.co.kr", "product.29cm.co.kr"}
_PATH = re.compile(r"^/(?:products|catalog)/(\d{1,12})/?$")


def parse_product_id(url: str) -> int | None:
    """29CM 상품 페이지 주소에서 상품번호를 꺼낸다. 상품 페이지가 아니면 None."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or host not in _HOSTS:
        return None
    match = _PATH.match(parts.path)
    return int(match.group(1)) if match else None
