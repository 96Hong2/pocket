// 29CM 상품 페이지 안에서 돌며 「공유」 버튼을 눌러 큐레이터 제휴 링크를 받는다.
// chrome.py 가 페이지를 연 뒤 이 식을 실행하고, 끝난 값을 worker.py 가 결과로 쓴다.
//
// 발급된 링크는 열지 않는다. 큐레이터 운영정책이 자동 접속으로 생긴 클릭을 무효 클릭으로 본다.
(async () => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const says = (text) => document.body?.innerText.includes(text);
  const share = () => document.querySelector('button[data-stn-id*="_share_"]');
  const loggedIn = () =>
    [...document.querySelectorAll('button, a')].some((b) => b.innerText?.trim() === '로그아웃');
  const missing = () => says('방문하시려는 주소의 페이지가 삭제되었거나');
  const discontinued = () => location.pathname === '/product-discontinued';
  const blocked = () => says('you have been blocked');

  const settled = () => discontinued() || missing() || blocked() || (share() && loggedIn());
  for (let i = 0; i < 60 && !settled(); i++) await sleep(250);
  if (blocked()) return { error: 'blocked' };
  if (discontinued()) return { error: 'product_discontinued' };
  if (missing()) return { error: 'product_not_found' };
  // 버튼도 없으면 로그인이 풀린 것이 아니라 화면이 덜 그려졌거나 바뀐 것이다. 이쪽은 다시 시도한다.
  if (!share()) return { error: 'share_button_missing' };
  if (!loggedIn()) return { error: 'login_required' };

  // 화면의 「클립보드에 복사」 는 막고, 링크는 29CM 의 응답에서 바로 읽는다.
  let issued = null;
  const nativeFetch = window.fetch;
  window.fetch = async (...args) => {
    const response = await nativeFetch(...args);
    const url = args[0]?.url ?? String(args[0]);
    const method = args[1]?.method ?? args[0]?.method;
    if (method === 'POST' && url.includes('/affiliate/v2/link/product/')) {
      const body = await response.clone().json().catch(() => null);
      issued = { status: response.status, ...(body?.data ?? {}) };
    }
    return response;
  };
  const nativeExec = document.execCommand.bind(document);
  document.execCommand = (command, ...rest) =>
    String(command).toLowerCase() === 'copy' ? true : nativeExec(command, ...rest);
  navigator.clipboard.writeText = async () => {};

  share().click();
  // 로그인 정보가 만료됐으면 401 이 먼저 온다. 페이지가 새것을 받아 다시 요청하는 동안 기다린다.
  for (let i = 0; i < 40 && issued?.status !== 200; i++) await sleep(250);

  if (!issued) return { error: 'no_response' };
  if (issued.status !== 200) return { error: `http_${issued.status}` };
  // 큐레이터가 아니면 29CM 이 수수료가 안 붙는 일반 공유 주소를 준다. 그 주소를 성공으로 돌려주지 않는다.
  if (!issued.isCurator || !issued.link) return { error: 'not_curator' };
  const name = document.querySelector('#pdp_product_name')?.innerText?.trim() ?? null;
  return { link: issued.link, name };
})()
