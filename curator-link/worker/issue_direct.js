// 29CM 페이지 안에서 돌며, 「공유」 버튼이 부르는 API 를 바로 불러 큐레이터 제휴 링크를 받는다.
// 상품 화면을 띄우지 않아 issue_link.js 보다 빠르다. worker.py 가 상품번호를 넣어 실행한다.
//
// 뜻이 분명한 답만 결과로 돌려준다. 로그인 만료처럼 애매하면 fallback 을 주고,
// worker.py 가 상품 화면에서 버튼을 누르는 방법으로 다시 한다. 로그인 정보도 그 화면이 새것으로 바꾼다.
async (productId) => {
  const token = document.cookie
    .split('; ')
    .find((cookie) => cookie.startsWith('access_token='))
    ?.slice('access_token='.length);
  if (!token) return { fallback: 'no_token' };

  const options = { credentials: 'include', signal: AbortSignal.timeout(10000) };
  try {
    const [page, issued] = await Promise.all([
      fetch(`https://www.29cm.co.kr/products/${productId}`, options),
      fetch(`https://curator-api.29cm.co.kr/api2/affiliate/v2/link/product/${productId}`, {
        ...options,
        method: 'POST',
        headers: { authorization: `Bearer ${decodeURIComponent(token)}`, 'x-platform': '29CM' },
      }),
    ]);
    if (page.status === 404) return { error: 'product_not_found' };
    if (new URL(page.url).pathname === '/product-discontinued') return { error: 'product_discontinued' };
    if (issued.status !== 200) return { fallback: `http_${issued.status}` };

    const { data } = await issued.json();
    if (!data?.isCurator || !data.link) return { fallback: 'no_link' };
    const html = new DOMParser().parseFromString(await page.text(), 'text/html');
    return { link: data.link, name: html.querySelector('#pdp_product_name')?.textContent.trim() || null };
  } catch (error) {
    return { fallback: error.name };
  }
}
