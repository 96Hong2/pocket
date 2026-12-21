import pytest

from app.product_url import parse_product_id


@pytest.mark.parametrize(
    "url",
    [
        "https://www.29cm.co.kr/products/4245729",
        "https://29cm.co.kr/products/4245729/",
        "https://product.29cm.co.kr/catalog/4245729?utm_source=x",
        "  https://www.29cm.co.kr/products/4245729#review ",
    ],
)
def test_상품_페이지_주소에서_상품번호를_꺼낸다(url: str) -> None:
    assert parse_product_id(url) == 4245729


@pytest.mark.parametrize(
    "url",
    [
        "",
        "4245729",
        "https://www.29cm.co.kr/store/brand/13364",
        "https://www.29cm.co.kr/products/abc",
        "https://www.29cm.co.kr.evil.com/products/4245729",
        "https://evil.com/https://www.29cm.co.kr/products/4245729",
        "https://curator.29cm.co.kr/short-link/goods/abcd1234",
        "javascript:alert(1)//www.29cm.co.kr/products/1",
        "https://[www.29cm.co.kr/products/1",
    ],
)
def test_상품_페이지가_아니면_받지_않는다(url: str) -> None:
    assert parse_product_id(url) is None
