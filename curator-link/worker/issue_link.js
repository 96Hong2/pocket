// 29CM 상품 페이지의 「공유」 버튼을 눌러 큐레이터 제휴 링크를 받는다. Aside(로그인된 브라우저)에서 돈다.
// worker.py 가 __PRODUCT_ID__ 를 숫자로 바꿔 넣고, RESULT 로 시작하는 줄 하나를 읽어 간다.
//
// 발급된 링크는 열지 않는다. 큐레이터 운영정책이 자동 접속으로 생긴 클릭을 무효 클릭으로 본다.
const productId = __PRODUCT_ID__;
const SHARE = 'button[data-stn-id*="_share_"]';
const finish = (result) => console.log('RESULT ' + JSON.stringify(result));

const tab = await openTab(`https://www.29cm.co.kr/products/${productId}`, { waitUntil: 'domcontentloaded' });
try {
  const readPage = () => tab.evaluate((share) => ({
    hasShare: !!document.querySelector(share),
    loggedIn: [...document.querySelectorAll('button, a')].some((b) => b.innerText?.trim() === '로그아웃'),
    missing: document.body.innerText.includes('방문하시려는 주소의 페이지가 삭제되었거나'),
    name: document.querySelector('#pdp_product_name')?.innerText?.trim() ?? null,
  }), SHARE);

  let state = await readPage();
  for (let i = 0; i < 60 && !state.missing && !(state.hasShare && state.loggedIn); i++) {
    await sleep(250);
    state = await readPage();
  }

  if (state.missing) finish({ error: 'product_not_found' });
  else if (!state.loggedIn) finish({ error: 'login_required' });
  else if (!state.hasShare) finish({ error: 'share_button_missing' });
  else {
    // 응답에서 링크를 바로 읽고, 화면의 「클립보드에 복사」 는 막아 사용자의 클립보드를 지킨다.
    await tab.evaluate(() => {
      window.__issued = null;
      const nativeFetch = window.fetch;
      window.fetch = async (...args) => {
        const response = await nativeFetch(...args);
        const url = args[0]?.url ?? String(args[0]);
        const method = args[1]?.method ?? args[0]?.method;
        if (method === 'POST' && url.includes('/affiliate/v2/link/product/')) {
          const body = await response.clone().json().catch(() => null);
          window.__issued = { status: response.status, ...(body?.data ?? {}) };
        }
        return response;
      };
      const nativeExec = document.execCommand.bind(document);
      document.execCommand = (command, ...rest) =>
        String(command).toLowerCase() === 'copy' ? true : nativeExec(command, ...rest);
      navigator.clipboard.writeText = async () => {};
    });

    await tab.locator(SHARE).first().click();
    let issued = null;
    for (let i = 0; i < 40 && !issued; i++) {
      await sleep(250);
      issued = await tab.evaluate(() => window.__issued);
    }

    if (!issued) finish({ error: 'no_response' });
    else if (issued.status !== 200) finish({ error: `http_${issued.status}` });
    // 큐레이터가 아니면 29CM 이 수수료가 안 붙는 일반 공유 주소를 준다. 그 주소를 성공으로 돌려주지 않는다.
    else if (!issued.isCurator || !issued.link) finish({ error: 'not_curator' });
    else finish({ link: issued.link, name: state.name });
  }
} finally {
  await closeTab(tab);
}
