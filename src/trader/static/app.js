'use strict';

const $ = (id) => document.getElementById(id);
const nf = new Intl.NumberFormat('ko-KR', { maximumFractionDigits: 0 });
const decimal = new Intl.NumberFormat('ko-KR', { maximumFractionDigits: 6 });
const equityTime = new Intl.DateTimeFormat('ko-KR', {
  timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
});
// The server keeps the first and last marks within five-minute buckets.
const equityGapMs = 10 * 60 * 1000;
const marketNames = { CRYPTO: '크립토', KR: '한국', US: '미국' };
const titles = {
  home: '홈',
  live: '실거래',
  overview: '모의투자',
  markets: '마켓 워치',
  decisions: '뉴스',
  strategy: '전략',
  settings: '설정',
};
const riskFields = [
  ['max_investment_krw', '총 투자 한도 (원, 공란은 가용 현금)', 1, 100000000000, 'any'],
  ['max_order_krw', '단일 주문 한도 (원)', 1, 100000000000, 'any'],
  ['strategy_buy_fraction', '전략의 1회 매수 비중 (%)', .01, 100, 'any', 100],
  ['max_symbol_fraction', '종목별 최대 비중 (%)', 0, 100, .1, 100],
  ['max_market_fraction', '시장별 최대 비중 (%)', 0, 100, .1, 100],
  ['max_daily_loss_fraction', '일일 손실 한도 (%)', 0, 100, .1, 100],
  ['max_drawdown_fraction', '최대 낙폭 한도 (%)', 0, 100, .1, 100],
  ['max_spread_bps', '최대 스프레드 (bps)', 0.01, 500, 'any'],
  ['max_data_age_seconds', '시세 유효 시간 (초)', 1, 300, 1],
];
const aiForms = [
  {id:'ai', stateKey:'ai_settings', path:'/api/ai-settings', draft:false, dirty:false, snapshot:''},
  {id:'live-ai', stateKey:'live_ai_settings', path:'/api/live-ai-settings', draft:true, dirty:false, snapshot:''}
];
let autoBusy = false, strategyCardsState = '', applyingStrategy = false;
let state = null, marketFilter = 'ALL', polling = false, riskDirty = false, riskSnapshot = '', toastTimer;
let currentView = 'home', lastFocus = null;
const settingsPanels = new Map([...document.querySelectorAll('[data-settings-panel]')]
  .map(panel => [panel.dataset.settingsPanel, panel]));
let settingsPage = '';
let homeQuote = { symbol: null, history: [], requestedAt: -Infinity, loading: false, failed: false };
const newsCache = new Map();
let token = sessionStorage.getItem('orbit_admin_token') || '';
const paperActivity = $('paper-activity');
let paperActivitySession = null;

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}
function set(id, value) { const node=$(id), label=String(value??'—'); if (node.textContent!==label) node.textContent=label; }
function number(value) { return Number.isFinite(Number(value)) && value !== null && value !== undefined ? nf.format(value) : '—'; }
function price(value, currency = 'KRW') { return value == null ? '—' : `${currency === 'USD' ? '$' : currency === 'KRW' ? '₩' : currency + ' '}${currency === 'USD' ? Number(value).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : number(value)}`; }
function pct(value) { return value == null ? '—' : `${Number(value) > 0 ? '+' : ''}${Number(value).toFixed(2)}%`; }
function signed(value) { return value == null ? '—' : `${Number(value) > 0 ? '+' : ''}${number(value)}`; }
function time(value, date = false) {
  if (!value) return '—';
  const d = new Date(typeof value === 'number' && value < 100000000000 ? value * 1000 : value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleString('ko-KR', date ? { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false } : { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
}
function changeClass(value) { return Number(value) > 0 ? 'positive' : Number(value) < 0 ? 'negative' : ''; }
function empty(target, text = '아직 기록이 없습니다.') { target.replaceChildren(el('div', text, 'empty-state')); }
function emptyTable(target, columns, text) { const tr = el('tr'); const td = el('td', text, 'empty-state'); td.colSpan = columns; tr.append(td); target.replaceChildren(tr); }
function toast(message, error = false) { clearTimeout(toastTimer); $('toast').textContent = message; $('toast').className = `toast${error ? ' error' : ''}`; $('toast').hidden = false; toastTimer = setTimeout(() => { $('toast').hidden = true; }, error ? 6500 : 4000); }

async function api(path, { timeoutMs = 15000, ...options } = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(path, { ...options, headers: { 'Accept': 'application/json', ...(options.body ? { 'Content-Type': 'application/json' } : {}), ...(token ? { 'Authorization': `Bearer ${token}` } : {}), ...options.headers }, signal: controller.signal, cache: 'no-store' });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      if (response.status === 401 || response.status === 403) { showAuth(); }
      const detail = data.detail ?? data.error ?? `HTTP ${response.status}`;
      throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    }
    return data;
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('서버 응답 시간이 초과되었습니다. 연결 상태를 확인하세요.');
    throw error;
  } finally { clearTimeout(timeout); }
}
function showAuth() {
  if (paperActivity.open) paperActivity.close();
  $('auth-overlay').hidden = false;
  setTimeout(() => $('auth-token').focus(), 0);
}
async function refresh() {
  if (polling || document.hidden || !token || !$('auth-overlay').hidden) return;
  polling = true;
  try {
    state = await api('/api/state');
    render();
    $('connection').className = 'connection connected';
    $('connection').replaceChildren(el('i'), document.createTextNode('서버 연결됨'));
    $('connection-error').hidden = true;
  } catch (error) {
    $('connection').className = 'connection failed';
    $('connection').replaceChildren(el('i'), document.createTextNode('연결 확인 필요'));
    $('connection-error').textContent = `업데이트를 받지 못했습니다. 표시된 데이터는 최신 상태가 아닐 수 있습니다. ${error.message}`;
    $('connection-error').hidden = false;
  } finally { polling = false; }
}
function navigate(view) {
  const activity = view === 'paper-activity' || view === 'portfolio';
  const previousSettingsPage = currentView === 'settings' ? settingsPage : '';
  settingsPage = view.startsWith('settings/') ? view.slice('settings/'.length) : '';
  if (view.startsWith('settings/')) view = 'settings';
  if (!settingsPanels.has(settingsPage)) settingsPage = '';
  if (activity) view = 'overview';
  if (view === 'research') view = 'strategy';
  if (!Object.hasOwn(titles, view)) view = 'home';
  document.querySelector('.setting-help-note:popover-open')?.hidePopover();
  currentView = view;
  document.querySelectorAll('.view').forEach(node => node.classList.toggle('active', node.id === `view-${view}`));
  document.querySelectorAll('.nav-link').forEach(node => { node.classList.toggle('active', node.dataset.view === view); node.setAttribute('aria-current', node.dataset.view === view ? 'page' : 'false'); });
  const panel = settingsPanels.get(settingsPage);
  if (view === 'settings') {
    $('settings-menu').hidden = Boolean(panel);
    $('settings-back').hidden = !panel;
    for (const section of settingsPanels.values()) section.hidden = section !== panel;
  }
  set('page-title', titles[view]);
  const route = settingsPage ? `${view}/${settingsPage}` : view;
  history.replaceState(null, '', activity ? '#paper-activity' : `#${route}`);
  if (state) renderView();
  window.scrollTo({ top: 0, behavior: 'auto' });
  if ($('auth-overlay').hidden && (panel || (view === 'settings' && previousSettingsPage))) {
    (panel?.querySelector('h2') || $('settings-menu').querySelector(`[href="#settings/${previousSettingsPage}"]`))?.focus({ preventScroll: true });
  }
  if (activity && state && $('auth-overlay').hidden) openPaperActivity();
  else if (!activity && paperActivity.open) paperActivity.close();
}
function asset(tick) {
  const box = el('div', null, 'asset-cell');
  const iconText = tick.symbol?.includes('BTC') ? '₿' : tick.symbol?.includes('ETH') ? 'Ξ' : (tick.symbol || '?').replace('KRW-', '').slice(0, 1);
  box.append(el('span', iconText, 'asset-icon'));
  const labels = el('div'); labels.append(el('div', tick.name || tick.symbol, 'asset-name'), el('div', tick.symbol, 'asset-symbol'));
  box.append(labels); return box;
}
function renderMarkets() {
  const engineTicks = state.ticks || [];
  const ticks = state.watchlist_quotes || engineTicks;
  if (currentView === 'home') {
    const compact = $('home-markets');
    const chosen = ['CRYPTO', 'KR', 'US'].map(market => ticks.find(tick => tick.market === market)).filter(Boolean);
    for (const tick of ticks) if (chosen.length < 5 && !chosen.includes(tick)) chosen.push(tick);
    const selected = chosen.find(tick => tick.symbol === homeQuote.symbol) || chosen[0];
    renderHomeQuote(selected);
    const signature = JSON.stringify(chosen.map(({ symbol, name, market, price, currency, change_pct }) => [symbol, name, market, price, currency, change_pct]));
    if (compact.dataset.quotes === signature) return;
    compact.dataset.quotes = signature;
    compact.replaceChildren();
    for (const tick of chosen) {
      const row = el('tr'), name = el('td');
      const picker = el('button', null, 'quote-picker');
      picker.type = 'button'; picker.dataset.homeSymbol = tick.symbol;
      picker.setAttribute('aria-pressed', String(tick === selected));
      picker.setAttribute('aria-controls', 'home-quote');
      picker.append(asset(tick)); name.append(picker);
      row.append(name, el('td', price(tick.price, tick.currency)),
        el('td', pct(tick.change_pct), changeClass(tick.change_pct)),
        el('td', marketNames[tick.market] || tick.market));
      compact.append(row);
    }
    if (!chosen.length) emptyTable(compact, 4, '시세를 기다리고 있습니다.');
    return;
  }
  const full = $('markets-table');
  const marketKey = JSON.stringify([marketFilter,ticks,Boolean(state.watchlist_quotes)]);
  if (full.dataset.quoteState === marketKey) {
    if (typeof marketChart !== 'undefined') marketChart.update();
    return;
  }
  full.dataset.quoteState = marketKey;
  full.replaceChildren();
  const filtered = ticks.filter(t => marketFilter === 'ALL' || t.market === marketFilter);
  for (const tick of filtered) { const tr = el('tr'), name = el('td'); const assetNode = asset(tick);
    if (state.watchlist_quotes) {
      const picker = el('button', null, 'quote-picker'); picker.type = 'button'; picker.dataset.quoteSymbol = tick.symbol;
      picker.append(assetNode); name.append(picker);
    } else { name.append(assetNode); }
    tr.append(name, el('td', marketNames[tick.market] || tick.market), el('td', price(tick.price, tick.currency)), el('td', pct(tick.change_pct), changeClass(tick.change_pct)), el('td', number(tick.volume)), el('td', time(tick.ts, true)));
    const source = el('td', tick.source === 'synthetic' ? '합성' : tick.source || '—');
    if (tick.status) source.append(el('div', ({exchange:'거래소 최근 체결', reference:'정규장 기준 · 지연 가능', pending:'조회 중', unavailable:tick.price == null ? '조회 불가' : '갱신 실패 · 마지막 값'})[tick.status], 'asset-symbol'));
    if (tick.strategy_status) {
      const ruleStatus = {reference:'시세만 표시',disabled:'자동매매 OFF',awaiting_quote:'전략 시세 대기',closed:'정규장 외',warming:'전략 데이터 대기',monitoring:'자동 모의 감시'};
      source.append(el('div',ruleStatus[tick.strategy_status],'strategy-tag'));
    }
    tr.append(source); full.append(tr); }
  if (!filtered.length) emptyTable(full, 7, '이 시장의 시세가 아직 없습니다.');
  if (typeof marketChart !== 'undefined' && currentView === 'markets') marketChart.update();
}
function renderHomeQuote(quote) {
  const symbol = quote?.symbol || null;
  if (homeQuote.symbol !== symbol) {
    homeQuote = { symbol, history: [], requestedAt: -Infinity, loading: false, failed: false };
  }
  set('home-quote-name', quote?.name || symbol || '종목 가격');
  set('home-quote-price', price(quote?.price, quote?.currency));
  set('home-quote-change', pct(quote?.change_pct));
  $('home-quote-change').className = changeClass(quote?.change_pct);
  if (symbol && state.watchlist_quotes && !homeQuote.loading && performance.now() - homeQuote.requestedAt >= 90000) {
    void loadHomeQuote(homeQuote);
  }
  requestAnimationFrame(drawHomeQuote);
}
async function loadHomeQuote(selection) {
  selection.requestedAt = performance.now();
  selection.loading = true;
  selection.failed = false;
  try {
    const result = await api(`/api/market-chart/${encodeURIComponent(selection.symbol)}?period=1d`);
    selection.history = result.points.map(point => ({ at: point.t * 1000, value: point.c }))
      .filter(point => Number.isFinite(point.at) && Number.isFinite(point.value));
  } catch {
    selection.failed = true;
  } finally {
    selection.loading = false;
    if (homeQuote === selection) drawHomeQuote();
  }
}
function drawHomeQuote() {
  if (currentView !== 'home') return;
  const { history, symbol, loading, failed } = homeQuote;
  const empty = !symbol ? '관심 종목 시세를 기다리는 중입니다.'
    : loading ? '가격 이력을 불러오는 중입니다.'
    : failed ? '가격 이력을 불러오지 못했습니다.' : '표시할 가격 이력이 없습니다.';
  const market = (state?.watchlist_quotes || state?.ticks || []).find(tick => tick.symbol === symbol)?.market;
  const caption = market === 'CRYPTO' ? '최근 24시간' : market ? '최근 정규장' : '가격 추이';
  set('home-quote-empty', empty);
  drawSummaryChart('home-quote-', 'home-quote-chart', history, {
    gapMs: market === 'CRYPTO' ? 30 * 60 * 1000 : 15 * 60 * 1000,
    caption: failed && history.length ? `${caption} · 마지막 조회` : caption,
    flatCaption: '가격 변동 없음',
  });
}
function renderBacktestSymbols() {
  const engineTicks = state.ticks || [];
  const selected = $('backtest-symbol').value;
  const symbolKey = engineTicks.map(t => t.symbol).join(',');
  if ($('backtest-symbol').dataset.symbols !== symbolKey && engineTicks.length) {
    $('backtest-symbol').replaceChildren(...engineTicks.map(t => { const option = el('option', `${t.name || t.symbol} · ${t.symbol}`); option.value = t.symbol; return option; }));
    if (engineTicks.some(t => t.symbol === selected)) $('backtest-symbol').value = selected;
    $('backtest-symbol').dataset.symbols = symbolKey;
  }
}
const kindNames = { strategy_bar: '전략 신호', volume_spike: '거래량 급증', price_spike: '가격 급변', momentum: '모멘텀 감지', volatility: '변동성 확대', breakout: '돌파 신호', news: '뉴스 이벤트', BUY: '매수', SELL: '매도', HOLD: '관망', buy: '매수', sell: '매도', hold: '관망', ENTER: '진입', EXIT: '청산', WATCH: '관망' };
function eventCard(event, decision = false) {
  const button = el('button', null, 'activity-item'); button.type = 'button';
  button.append(el('span', decision ? '✧' : '⌁', 'event-icon'));
  const body = el('div', null, 'activity-content');
  const action = decision ? event.action : event.kind;
  body.append(el('div', `${event.symbol || '시스템'} · ${kindNames[action] || action || '이벤트'}`, 'activity-title'), el('div', event.reason || '상세 근거를 확인하세요.', 'activity-reason'));
  const meta = el('div', null, 'activity-meta'); meta.append(el('span', time(event.ts || event.created_at || event.valid_until)));
  const metric = decision ? event.confidence : event.score;
  if (metric != null) meta.append(el('span', `${decision ? '신뢰도' : '점수'} ${Number(metric) <= 1 ? (Number(metric) * 100).toFixed(0) + '%' : Number(metric).toFixed(1)}`, 'activity-score'));
  body.append(meta); button.append(body);
  button.addEventListener('click', () => openEvidence(event, decision)); return button;
}
function renderEvents() {
  const events = state.events || []; const decisions = state.decisions || [];
  const lists = [['events-list', events, false], ['decisions-list', decisions, true]];
  for (const [id, items, isDecision] of lists) {
    const target = $(id), signature = items.map(item => item.id).join(',');
    if (target.dataset.items === signature) continue;
    target.dataset.items = signature;
    target.replaceChildren(...items.map(item => eventCard(item,isDecision)));
    if (!items.length) empty(target, isDecision ? '판단이 생성되면 이곳에 표시됩니다.' : '새로운 시장 이벤트를 기다리고 있습니다.');
  }
  set('event-count', `${events.length}건`);
}
function articleRow(article) {
  const row = el('article', null, 'news-row');
  const headline = el('a', article.title, 'news-title');
  headline.href = article.url;
  headline.target = '_blank'; headline.rel = 'noopener noreferrer';
  const meta = el('div', null, 'news-meta');
  const sentiment = { positive: ['긍정', 'positive'], negative: ['부정', 'negative'], neutral: ['중립', ''] }[article.sentiment];
  meta.append(el('span', `${article.source} · ${equityTime.format(new Date(article.published_at))}`));
  if (sentiment) meta.append(el('span', sentiment[0], sentiment[1]));
  if (article.keywords.length) meta.append(el('span', article.keywords.join(' · ')));
  if (article.method === 'model') meta.append(el('span', '로컬 AI'));
  row.append(headline, meta);
  return row;
}
function syncNewsOptions() {
  const symbols = state?.news_symbols || [];
  if (!symbols.length) return;
  const select = $('news-symbol');
  const key = JSON.stringify(symbols);
  if (select.dataset.options === key) return;
  const options = symbols.map(({ symbol, name }) => {
    const option = el('option', name);
    option.value = symbol;
    return option;
  });
  const prior = select.value || preferences.get('newsSymbol');
  select.dataset.options = key;
  select.replaceChildren(...options);
  select.value = symbols.some(item => item.symbol === prior) ? prior : symbols[0].symbol;
  const defaultSelect = $('pref-news-symbol');
  const first = el('option', '첫 관심 종목'); first.value = '';
  defaultSelect.replaceChildren(first, ...options.map(option => option.cloneNode(true)));
  const saved = preferences.get('newsSymbol');
  defaultSelect.value = symbols.some(item => item.symbol === saved) ? saved : '';
  defaultSelect.disabled = false;
}
function renderWatchlistNews(force = false) {
  if (currentView !== 'home' && currentView !== 'decisions') return;
  const symbols = state?.news_symbols || [];
  if (!symbols.length) return;
  const select = $('news-symbol');
  const isHome = currentView === 'home';
  const preferred = isHome ? homeQuote.symbol : select.value || preferences.get('newsSymbol');
  const symbol = symbols.find(item => item.symbol === preferred)?.symbol || symbols[0].symbol;
  if (!newsCache.has(symbol)) newsCache.set(symbol, { nextCheck: 0 });
  const entry = newsCache.get(symbol);
  const autoRefresh = preferences.get('newsAutoRefresh');
  const shouldCheck = (autoRefresh || entry.result?.analysis_pending) && Date.now() >= entry.nextCheck;
  if (!entry.loading && (force || !entry.nextCheck || shouldCheck)) void loadWatchlistNews(symbol, entry, force);
  const target = $(isHome ? 'home-news' : 'news-list');
  const { result, error, loading } = entry;
  const articles = result?.articles.slice(0, isHome ? 3 : undefined) || [];
  const hint = error ? '뉴스를 불러오지 못했습니다.' : loading ? '뉴스를 불러오는 중입니다.' : '최근 7일간 확인된 뉴스가 없습니다.';
  const signature = JSON.stringify([symbol, articles.length ? articles : hint]);
  if (target.dataset.articles !== signature) {
    target.dataset.articles = signature;
    if (articles.length) target.replaceChildren(...articles.map(articleRow));
    else empty(target, hint);
  }
  if (!isHome) {
    $('news-refresh').disabled = Boolean(loading);
    const checked = result ? `마지막 확인 ${equityTime.format(new Date(result.checked_at))} KST` : '';
    const status = loading ? '뉴스 확인 중' : error || result?.stale ? '뉴스 갱신 실패'
      : result?.analysis_pending ? '로컬 AI 분석 중' : autoRefresh ? '2분마다 확인' : '수동 새로고침';
    set('news-status', [checked, status].filter(Boolean).join(' · '));
  }
}
async function loadWatchlistNews(symbol, entry, force) {
  entry.loading = true;
  entry.nextCheck = Date.now() + 120000;
  try {
    entry.result = await api(`/api/watchlist-news/${encodeURIComponent(symbol)}${force ? '?refresh=true' : ''}`);
    entry.error = false;
    if (entry.result.analysis_pending) entry.nextCheck = Date.now() + 5000;
  } catch {
    entry.error = true;
  } finally {
    entry.loading = false;
    renderWatchlistNews();
  }
}
function renderPaperPositions(snapshot) {
  const positions = snapshot.portfolio?.positions || [];
  const quotes = snapshot.watchlist_quotes || snapshot.ticks || [];
  const target = $('positions-table'); target.replaceChildren();
  set('paper-positions-count', `${positions.length}종목`);
  for (const position of positions) {
    const row = el('tr'), name = el('td');
    const quote = quotes.find(tick => tick.symbol === position.symbol);
    name.append(asset({ ...position, name: quote?.name }));
    const rule = position.trade_plan;
    const exit = el('td',rule ? `손절 ${pct(-Number(rule.risk_fraction))} · 목표 ${pct(rule.target_return)}` : '기존 진입 기준');
    if (rule) {
      const armed = Number(position.peak_return) >= Number(rule.trail_start);
      exit.append(el('div', armed ? '추적 청산 활성' : `추적 청산 시작 ${pct(rule.trail_start)}`, 'asset-symbol'));
    }
    row.append(name, el('td', signed(position.pnl_krw), changeClass(position.pnl_krw)),
      el('td', number(position.value_krw)), el('td', decimal.format(position.quantity)),
      el('td', price(position.avg_price, position.currency)), el('td', price(position.last_price, position.currency)), exit);
    target.append(row);
  }
  if (!positions.length) emptyTable(target,7,'모의 보유 종목이 없습니다.');
}
const paperOrderStates = {
  SUBMITTING: '제출 중', OPEN: '미체결', PARTIAL: '부분 체결', FILLED: '체결',
  CANCELED: '취소', REJECTED: '거절', UNKNOWN: '확인 필요',
};
function renderPaperOrders(session) {
  const snapshot = session.snapshot;
  const allOrders = snapshot.orders || [];
  const orders = allOrders.filter(order => session.side === 'ALL' || order.side.toUpperCase() === session.side);
  const target = $('orders-table'); target.replaceChildren();
  $('paper-orders-limit').hidden = allOrders.length < 100;
  for (const order of orders) {
    const row = el('tr'), status = el('td'), manage = el('td');
    const orderState = String(order.state || '').toUpperCase();
    status.append(el('span', paperOrderStates[orderState] || order.state, 'status-label'));
    if (['NEW', 'OPEN', 'PENDING', 'ACCEPTED', 'PARTIALLY_FILLED', 'SUBMITTED', 'PARTIAL'].includes(orderState)) {
      const button = el('button', '취소', 'cancel-button');
      button.type = 'button'; button.dataset.orderId = order.id; button.disabled = session.pending.has(order.id);
      button.addEventListener('click', () => cancelPaperOrder(session, order.id, button));
      manage.append(button);
    } else manage.append(el('span', '—'));
    const currency = order.currency || snapshot.ticks?.find(tick => tick.symbol === order.symbol)?.currency || 'KRW';
    row.append(el('td', order.symbol), el('td', kindNames[order.side] || order.side,
      order.side.toUpperCase() === 'BUY' ? 'positive' : 'negative'), status, el('td', time(order.created_at, true)),
      el('td', decimal.format(order.quantity)), el('td', decimal.format(order.filled_quantity ?? 0)),
      el('td', price(order.price, currency)), manage);
    target.append(row);
  }
  if (!orders.length) emptyTable(target, 8, session.side === 'ALL' ? '아직 제출된 주문이 없습니다.' : `${kindNames[session.side]} 주문이 없습니다.`);
}
function selectPaperOrderSide(session, side) {
  session.side = side;
  for (const button of $('paper-order-filter').querySelectorAll('button')) {
    const selected = button.dataset.side === side;
    button.classList.toggle('selected', selected);
    button.setAttribute('aria-pressed', String(selected));
  }
  if (session.snapshot) renderPaperOrders(session);
}
function setPaperActivityNotice(message, failed = false) {
  const notice = $('paper-activity-status');
  set('paper-activity-status', message);
  notice.classList.toggle('error', failed);
  notice.hidden = !message;
  $('paper-activity-retry').hidden = !failed;
}
async function loadPaperActivity(session, message = '') {
  const request = ++session.request;
  setPaperActivityNotice('보유 종목과 주문을 조회하는 중…');
  try {
    const snapshot = await api('/api/state');
    if (!paperActivity.open || paperActivitySession !== session || request !== session.request) return;
    session.snapshot = snapshot;
    const capturedAt = $('paper-activity-time');
    capturedAt.dateTime = snapshot.time;
    const timestamp = new Date(snapshot.time).toLocaleString('ko-KR', {
      timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
      second: '2-digit', hour12: false,
    });
    set('paper-activity-time', `${timestamp} KST 기준`);
    capturedAt.hidden = false;
    renderPaperPositions(snapshot);
    renderPaperOrders(session);
    $('paper-activity-content').hidden = false;
    setPaperActivityNotice(message);
  } catch (error) {
    if (paperActivity.open && paperActivitySession === session && request === session.request) {
      setPaperActivityNotice(`조회를 완료하지 못했습니다. ${error.message}`, true);
    }
  }
}
function openPaperActivity() {
  if (paperActivity.open) return;
  if (location.hash === '#paper-activity') history.replaceState(null, '', '#overview');
  const session = { snapshot: null, side: 'ALL', request: 0, pending: new Set() };
  paperActivitySession = session;
  $('paper-activity-content').hidden = true;
  $('paper-activity-time').hidden = true;
  paperActivity.querySelector('.paper-activity-body').scrollTop = 0;
  selectPaperOrderSide(session, 'ALL');
  paperActivity.showModal();
  loadPaperActivity(session);
}
async function cancelPaperOrder(session, id, button) {
  if (session.pending.has(id)) return;
  session.pending.add(id);
  button.disabled = true;
  try {
    await api(`/api/orders/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
    if (paperActivity.open && paperActivitySession === session) {
      await loadPaperActivity(session, '주문 취소 요청을 처리했습니다.');
    }
  } catch (error) {
    if (paperActivity.open && paperActivitySession === session) setPaperActivityNotice(error.message, true);
  } finally {
    session.pending.delete(id);
    if (paperActivity.open && paperActivitySession === session) {
      const displayed = $('orders-table').querySelector(`[data-order-id="${CSS.escape(id)}"]`);
      if (displayed) displayed.disabled = false;
    }
  }
}
function buildRiskForm() {
  for (const [name, label, min, max, step] of riskFields) { const wrapper = el('label', label); const input = el('input'); Object.assign(input, { type: 'number', id: `risk-${name}`, min: String(min), max: String(max), step: String(step), required: name !== 'max_investment_krw' }); wrapper.append(input); $('risk-fields').append(wrapper); }
  for (const market of ['CRYPTO', 'KR', 'US']) {
    const label = el('label', null, 'switch-control market-switch');
    const input = el('input');
    Object.assign(input, { type: 'checkbox', id: `risk-market-${market}` });
    input.setAttribute('role', 'switch');
    const track = el('span', null, 'switch-track');
    track.setAttribute('aria-hidden', 'true');
    label.append(input, track, document.createTextNode(marketNames[market]));
    $('market-toggles').append(label);
  }
  $('risk-form').addEventListener('input', () => { riskDirty = true; $('risk-dirty').hidden = false; });
}
function populateRisk(force = false) {
  const risk = state.risk || {}; const snapshot = JSON.stringify(risk);
  if (!force && (riskDirty || snapshot === riskSnapshot)) return;
  riskSnapshot = snapshot;
  for (const [name, , , , , factor = 1] of riskFields) $(`risk-${name}`).value = risk[name] == null ? '' : Number((Number(risk[name]) * factor).toFixed(6));
  for (const market of ['CRYPTO', 'KR', 'US']) $(`risk-market-${market}`).checked = !!risk.enabled_markets?.[market];
  $('disabled-symbols').value = (risk.disabled_symbols || []).join(', ');
  riskDirty = false; $('risk-dirty').hidden = true;
}
function human(value) { if (value == null) return '—'; if (typeof value === 'boolean') return value ? '활성' : '비활성'; if (typeof value === 'object') return JSON.stringify(value); return String(value); }
function renderHealth() {
  const controls = state.controls || {};
  const kill = !!controls.kill_switch;
  const halt = controls.halt_reason;
  const paused = !!controls.entries_paused;
  const stopped = kill || Boolean(halt);
  set('engine-status', stopped ? '모든 주문 정지' : paused ? '신규 매수 일시정지' : state.status === 'running' ? '모의 엔진 운용 중' : '운영 상태 확인 필요');
  $('engine-dot').className = `status-dot${kill || state.status === 'stopped' ? ' stopped' : state.status === 'degraded' ? ' failed' : ''}`;
  set('engine-detail', halt === 'unresolved_order' ? (controls.reconciled ? '주문 대조가 끝났습니다. 재개를 선택할 수 있습니다.' : '미확정 주문을 대조하고 있습니다.') : halt || (state.feed === 'synthetic' ? '합성 시세를 관측합니다.' : '시장 시세로 가상 주문을 평가합니다.'));
  const toggle = $('kill-button');
  toggle.setAttribute('aria-checked', String(!paused && !stopped));
  toggle.disabled = autoBusy || stopped;
  const hardStop = $('paper-stop-all');
  hardStop.textContent = stopped ? '주문 처리 재개' : '모든 주문 정지';
  hardStop.disabled = autoBusy || (stopped && !controls.resume_allowed);
  set('kill-state', stopped ? '모의 주문 정지' : paused ? '신규 매수 일시정지' : '모의 주문 허용');
  const health = $('health-list'); health.replaceChildren();
  for (const [key, value] of Object.entries(state.health || {})) { const row = el('div', null, 'health-row'); row.append(el('span', key), el('span', human(value))); health.append(row); }
  if (!health.childElementCount) empty(health, '연결 상태 정보가 없습니다.');
  const cap = $('capabilities'); cap.replaceChildren();
  for (const capability of state.capabilities || []) cap.append(el('div', `${capability.broker || capability.name || '어댑터'} · 시세 ${human(capability.market_data)} · 주문 ${human(capability.orders)} · ${human(capability.status)}`, 'capability'));
  aiForms.forEach(renderAIForm);
  const limits = state.paper_limits;
  set('paper-order-limit', price(state.risk?.max_order_krw));
  set('paper-strategy-limit', price(limits?.strategy_buy_cap_krw));
  set('paper-risk-applied', limits?.applied_at ? time(limits.applied_at, true) : '초기 설정');
  let riskNote = limits
    ? `전략은 1회 매수에 계좌 평가액의 최대 ${decimal.format(limits.strategy_buy_cap_pct)}%까지 제안합니다. 주문 한도나 가용 현금, 종목 비중에 따라 실제 주문은 더 작을 수 있습니다.`
    : '저장된 리스크는 다음 새 주문부터 적용됩니다.';
  if (state.ai_settings?.active_model === 'local' && state.strategy?.uses_trade_plan && state.strategy.planned_risk_pct) {
    const risk = state.strategy.planned_risk_pct;
    riskNote += ` 로컬 전략은 예상 손실을 거래당 ${pct(risk.trade).replace('+','')}, 시장당 ${pct(risk.market).replace('+','')}, 전체 ${pct(risk.account).replace('+','')} 이내로 추산해 주문을 줄입니다.`;
  }
  set('paper-risk-note', riskNote);
  const usage = $('usage-cards'); usage.replaceChildren();
  for (const [period, label] of [['hour', '최근 1시간'], ['day', '최근 24시간'], ['month', '이번 달']]) { const data = state.usage?.[period] || {}; const box = el('div', null, 'usage-card'); box.append(el('div', label, 'section-label'), el('div', data.cost_usd == null ? '—' : `$${Number(data.cost_usd).toFixed(4)}`, 'usage-price')); const details = el('div', null, 'usage-details'); details.append(el('span', `${number(data.calls)}${data.cap_calls == null ? "" : " / " + number(data.cap_calls)}회`), el('span', `${number(data.tokens)} tokens`)); box.append(details); usage.append(box); }
}
function renderAIForm(form) {
  const {id, stateKey, draft} = form;
  const settings = state[stateKey];
  if (!settings) return;
  const snapshot = JSON.stringify(settings);
  if (!form.dirty && form.snapshot !== snapshot) {
    form.snapshot = snapshot;
    const select = $(`${id}-model`);
    select.replaceChildren();
    for (const model of settings.models) {
      const option = el('option', model === 'local' ? '로컬 규칙 (API 미사용)' : model);
      option.value = model;
      option.disabled = !draft && model !== 'local' && !settings.api_key_configured;
      select.append(option);
    }
    select.value = settings.model;
    $(`${id}-day-calls`).value = settings.day_calls;
    $(`${id}-day-usd`).value = settings.day_usd;
    $(`${id}-month-usd`).value = settings.month_usd;
  }
  set(`${id}-settings-note`, draft
    ? '저장한 설정은 실계좌 연결 전까지 실행되지 않습니다.'
    : settings.api_key_configured
      ? '호출 한도를 0회로 설정하면 외부 모델을 일시 정지합니다.'
      : '외부 모델을 쓰려면 서버 환경에 OPENAI_API_KEY를 설정하세요.');
}
const fieldNames = { symbol: '종목', strategy: '전략', strategy_id: '전략', strategy_name: '전략', bars: '데이터 수', return_pct: '수익률 (%)', total_return_pct: '누적 수익률 (%)', max_drawdown_pct: '최대 낙폭 (%)', sharpe: '샤프 비율', sharpe_ratio: '샤프 비율', trades: '거래 횟수', trade_count: '거래 횟수', win_rate: '승률', win_rate_pct: '승률 (%)', final_equity: '최종 자산', initial_equity: '초기 자산', status: '상태', name: '이름', description: '설명', created_at: '실행 시각', synthetic: '합성 데이터', data_source: '데이터 출처', total_return: '누적 수익률', max_drawdown: '최대 낙폭', fees: '수수료', slippage: '슬리피지', approved: '승인', enabled: '활성', version: '버전', samples: '표본 수' };
function dataPairs(data, className = '') {
  const dl = el('dl', null, className);
  for (const [key, value] of Object.entries(data)) {
    if (key === 'equity_curve' || key === 'equity_history' || key === 'id') continue;
    const row = el('div', null, 'data-pair'); row.append(el('dt', fieldNames[key] || key), el('dd', typeof value === 'number' ? decimal.format(value) : human(value))); dl.append(row);
  }
  return dl;
}
function renderBacktestResults() {
  const results = $('backtest-results'); results.replaceChildren();
  for (const result of (state.backtests || []).slice(0, 8)) {
    const card = el('div', null, 'result-card'), m = result.metrics || {}, b = result.buy_hold_metrics || {};
    const fraction = v => v == null ? '—' : `${(Number(v)*100).toFixed(2)}%`;
    card.append(el('h3', `${result.symbol || '전략'} · 합성 데이터 ${result.bars || ''}봉`));
    card.append(dataPairs({'전략 수익률':fraction(m.cumulative_return),'매수 후 보유 수익률':fraction(b.cumulative_return),
      '최대 낙폭':fraction(m.max_drawdown),'샤프 비율':m.sharpe,'소르티노 비율':m.sortino,
      '손익비 (Profit Factor)':m.profit_factor,'승률':fraction(m.win_rate),'청산 거래 수':m.closed_trades,
      '순손익 (비용 차감)':price(m.net_profit),'평균 손익':price(m.average_pnl),'수수료':price(m.fees),
      '슬리피지 비용':price(m.slippage),'AI 비용':price(m.ai_cost),'최종 자산':price(m.final_equity)},'result-metrics'));
    card.append(el('p','단일 종목 · 소수 수량 허용 · 배당·세금·호가 충격 제외. 과거 뉴스는 재현하지 않습니다.','field-help'));
    results.append(card);
  }
  if (!results.childElementCount) empty(results, '첫 백테스트를 실행하면 결과가 표시됩니다.');
}

let replayDigest = '';
function renderPaperReplay() {
  const node = $('paper-replay-results');
  const report = state.paper_replays?.[0];
  const digest = JSON.stringify(report || null);
  if (digest === replayDigest) return;
  replayDigest = digest;
  node.replaceChildren();
  if (!report) {
    empty(node, '업비트 호가가 기록되면 같은 구간에서 전략을 비교할 수 있습니다.');
    return;
  }
  node.append(el('p', `${time(report.from, true)}–${time(report.through, true)} · ${number(report.quotes)}개 호가 · ${report.symbols.join(', ')}`, 'field-help'));
  node.append(paperComparisonTable(report.results));
  node.append(el('p', `수수료 편도 ${report.fee_bps}bp. 1,500ms 행은 슬리피지 가정도 1.5배로 적용합니다. 보유분은 마지막 매수호가로 평가합니다.`, 'field-help'));
  if (report.results.some(row => row.halt_reason)) node.append(el('p', '일부 전략이 주문 대조 또는 처리 오류로 중단됐습니다.', 'field-help'));
}

function paperComparisonTable(rows) {
  const names = Object.fromEntries((state.strategies || []).map(item => [item.runtime_id, item.detail?.title]));
  const scroll = el('div', null, 'table-scroll');
  const table = el('table'), head = el('thead'), header = el('tr'), body = el('tbody');
  for (const label of ['전략', '체결 지연', '순손익', '최대 낙폭', '체결 / 제출', '부분 체결']) {
    const th = el('th', label); th.scope = 'col'; header.append(th);
  }
  head.append(header);
  for (const row of rows) {
    const tr = el('tr');
    for (const value of [names[row.version] || row.version, `${row.delay_ms}ms`, `${signed(row.net_krw)}원 (${pct(row.net_pct)})`,
      `${decimal.format(row.drawdown_pct)}%`, `${row.filled} / ${row.submitted}`, number(row.partial)]) tr.append(el('td', value));
    body.append(tr);
  }
  table.append(head, body); scroll.append(table);
  return scroll;
}

let shadowDigest = '', shadowBusy = false;
function renderPaperShadow() {
  const report = state.paper_shadow;
  const button = $('paper-shadow-toggle');
  button.disabled = shadowBusy || !['upbit', 'brokers'].includes(state.feed);
  button.textContent = report?.running ? '병행 관찰 종료' : '병행 관찰 시작';
  set('paper-shadow-status', report?.error || (report ? `${report.running ? '관찰 중' : '관찰 종료'} · 호가 ${number(report.quotes)}건` : '독립 모의 계좌로 같은 실시간 시세를 비교합니다.'));
  const digest = JSON.stringify(report?.results || []);
  if (digest === shadowDigest) return;
  shadowDigest = digest;
  const node = $('paper-shadow-results');
  node.replaceChildren();
  if (report?.results.length) node.append(paperComparisonTable(report.results));
}

function renderStrategies() {
  const strategies = $('strategies');
  const selection = state.strategy || {};
  const entries = state.strategies || [];
  set('settings-active-strategy', `${selection.local_active ? '모의 적용' : '로컬 선택'} · ${selection.version || '—'}`);
  const digest = JSON.stringify([entries,selection.version,selection.local_active,applyingStrategy]);
  if (digest === strategyCardsState) return;
  strategyCardsState = digest;
  const opened = new Set([...strategies.querySelectorAll('details[open]')].map(node => node.dataset.strategyKey));
  strategies.replaceChildren();
  for (const strategy of entries) {
    const detail = strategy.detail || {};
    const applied = !!strategy.runtime_id && strategy.runtime_id === selection.version;
    const card = el('details', null, 'strategy-card');
    card.dataset.strategyKey = strategy.id;
    card.open = opened.has(strategy.id);
    const summary = el('summary');
    const label = el('strong', detail.title || strategy.name);
    summary.append(label, el('span', applied ? (selection.local_active ? '적용 중' : '선택됨') : strategy.selectable ? '선택 가능' : '연구 기록', applied ? 'badge paper' : 'badge muted'));
    card.append(summary);
    const content = el('div', null, 'strategy-card-content');
    content.append(el('p', `${strategy.runtime_id || strategy.name} · ${detail.summary || '전략 기록'}`, 'field-help'));
    const rules=detail.rules || {};
    content.append(dataPairs(rules));
    if (!strategy.selectable) {
      content.append(dataPairs(strategy.parameters || {}));
      content.append(el('p','연구 기록으로 보관한 버전이라 모의 엔진에서 선택할 수 없습니다.','field-help'));
    } else {
      const apply = el('button', applied ? '선택한 버전' : selection.local_active ? '모의투자에 적용' : '로컬 전략으로 저장', 'primary');
      apply.type = 'button';
      apply.disabled = applied || applyingStrategy;
      apply.dataset.applyStrategy = strategy.runtime_id;
      content.append(el('p',selection.local_active ? '이후 신규 판단에 적용됩니다. 보유 중인 포지션은 기존 청산 기준을 유지합니다.' : '외부 모델이 선택돼 있습니다. 로컬 모델로 바꿀 때 이 전략이 실행됩니다.', 'field-help'),apply);
    }
    const history = strategy.evidence || [];
    if (history.length) {
      content.append(el('h3','평가 기록'));
      for (const report of history.slice().reverse().slice(0,5)) {
        content.append(dataPairs({'평가 유형':report.stage === 'paper' ? '모의투자' : '백테스트',
          '결과':report.passed ? '통과 기록' : '미통과 기록','일시':time(report.created_at,true)}));
      }
    }
    card.append(content);
    strategies.append(card);
  }
  if (!strategies.childElementCount) empty(strategies,'등록된 전략 정보가 없습니다.');
}

async function applyPaperStrategy(event) {
  const button = event.target.closest('[data-apply-strategy]');
  if (!button || applyingStrategy) return;
  applyingStrategy = true;
  const version = button.dataset.applyStrategy;
  renderStrategies();
  try {
    const result = await api('/api/paper-strategy',{method:'PATCH',body:JSON.stringify({version})});
    state.strategy.version = result.version;
    toast(state.strategy.local_active ? '모의투자 전략을 적용했습니다.' : '로컬 전략을 저장했습니다.');
    await refresh();
  } catch (error) {
    toast(error.message,true);
  } finally {
    applyingStrategy = false;
    renderStrategies();
    [...$('strategies').querySelectorAll('details')].find(item => item.querySelector(`[data-apply-strategy="${version}"]`))?.querySelector('summary')?.focus({preventScroll:true});
  }
}
function renderAccountSummary() {
  const portfolio = state.portfolio || {};
  const isHome = currentView === 'home';
  const prefix = isHome ? 'home-' : '';
  const balance = $(`${prefix}equity`), value = number(portfolio.equity_krw);
  if (balance.textContent !== `₩${value}`) balance.replaceChildren(el('span', '₩', 'currency'), document.createTextNode(value));
  for (const [id, amount, rate] of [
    ['equity-pnl', portfolio.pnl_krw, portfolio.return_pct],
    ['day-pnl', portfolio.day_pnl_krw, portfolio.day_return_pct],
  ]) {
    set(prefix + id, amount == null ? '—' : `${signed(amount)}원 (${pct(rate)})`);
    $(prefix + id).className = changeClass(amount);
  }
  set(`${prefix}cash`, price(portfolio.cash_krw));
  set(`${prefix}invested`, price(portfolio.invested_krw));
  if (isHome) {
    set('home-position-count', `${portfolio.positions?.length || 0}종목`);
    const stopped = state.status === 'stopped', failed = state.status === 'degraded';
    set('home-engine-status', stopped ? '자동매매 정지' : failed ? '연결 확인 필요' : '자동매매 운용 중');
    $('home-engine-dot').className = `status-dot${stopped ? ' stopped' : failed ? ' failed' : ''}`;
  } else {
    const allocation = Number(portfolio.equity_krw) > 0 ? Number(portfolio.invested_krw || 0) / Number(portfolio.equity_krw) * 100 : 0;
    set('allocation', `${allocation.toFixed(1)}%`); $('allocation-bar').style.width = `${Math.max(0, Math.min(100, allocation))}%`;
  }
  requestAnimationFrame(drawChart);
}
function render() {
  syncNewsOptions();
  set('current-time', `${time(state.time, true)} KST`);
  $('current-time').hidden = false;
  const feedName = ({upbit:'업비트', toss:'토스증권', brokers:'업비트·토스증권'})[state.feed] || '';
  const sourceText = state.feed === 'synthetic' ? '합성 시세 · 모의 주문. 실제 자금을 사용하지 않습니다.' : feedName + ' 시세 · 모의 주문';
  document.querySelector('footer span:last-child').textContent = sourceText;
  set('home-market-source', state.watchlist_quotes ? '시장 시세 · 주식 시세는 지연될 수 있습니다.' : state.feed === 'synthetic' ? '합성 시세' : feedName + ' 시세');
  document.querySelector('#view-markets .card-head p').textContent = state.watchlist_quotes ? '업비트 최근 체결 · 주식 정규장 기준 시세(지연 가능). 휴장 중 마지막 가격을 표시합니다.' : state.feed === 'synthetic' ? '합성 시세입니다. 실제 시장 가격으로 해석하지 마세요.' : feedName + ' 시세 · 모의 계좌';
  renderView();
  if (location.hash === '#paper-activity' && $('auth-overlay').hidden) openPaperActivity();
}
function renderView() {
  if (currentView === 'home') {
    renderAccountSummary(); renderMarkets(); renderWatchlistNews();
  } else if (currentView === 'overview') {
    renderAccountSummary(); renderHealth();
  } else if (currentView === 'markets') {
    renderMarkets();
  } else if (currentView === 'decisions') {
    renderWatchlistNews();
    if ($('internal-events').open) renderEvents();
  } else if (currentView === 'settings') {
    if (settingsPage === 'risk') populateRisk();
    else if (settingsPage === 'strategy') renderStrategies();
    else if (settingsPage === 'connections') renderHealth();
    else if (settingsPage === 'backtest') { renderPaperReplay(); renderPaperShadow(); renderBacktestSymbols(); renderBacktestResults(); }
  } else if (currentView === 'live') {
    renderAIForm(aiForms[1]);
  }
}
function drawChart() {
  if (currentView !== 'home' && currentView !== 'overview') return;
  const prefix = currentView === 'home' ? 'home-' : '';
  const history = (state?.equity_history || []).map(p => ({ at: Date.parse(p.ts), value: Number(p.equity) }))
    .filter(p => Number.isFinite(p.at) && Number.isFinite(p.value));
  drawSummaryChart(`${prefix}chart-`, `${prefix}equity-chart`, history, {
    gapMs: equityGapMs, caption: '최근 24시간', flatCaption: '평가액 변동 없음',
  });
}
function drawSummaryChart(prefix, canvasId, history, { gapMs, caption, flatCaption }) {
  const canvas = $(canvasId);
  const rect = canvas.getBoundingClientRect(); if (!rect.width) return;
  const dpr = window.devicePixelRatio || 1; canvas.width = Math.round(rect.width * dpr); canvas.height = Math.round(rect.height * dpr);
  const ctx = canvas.getContext('2d'); if (!ctx) return; ctx.scale(dpr, dpr);
  const w = rect.width, h = rect.height; ctx.clearRect(0, 0, w, h);
  $(`${prefix}empty`).hidden = history.length > 0;
  ctx.strokeStyle = '#292b2f'; ctx.lineWidth = 1; ctx.setLineDash([3, 5]);
  for (let i = 1; i <= 3; i++) { const y = h * i / 4; ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(w, y); ctx.stroke(); }
  ctx.setLineDash([]);
  if (!history.length) {
    set(`${prefix}start`, '—'); set(`${prefix}end`, '—'); set(`${prefix}caption`, caption);
    return;
  }
  const values = history.map(p => p.value);
  const min = Math.min(...values), max = Math.max(...values);
  const padding = (max - min || Math.max(max * .003, 1)) * .2;
  const lower = min - padding, upper = max + padding;
  const start = history[0].at, end = history[history.length - 1].at;
  const segments = [];
  for (const [index, mark] of history.entries()) {
    if (index === 0 || mark.at - history[index - 1].at > gapMs) segments.push([]);
    const x = end > start ? (mark.at - start) / (end - start) * (w - 8) + 4 : w / 2;
    const y = h - 12 - (mark.value - lower) / (upper - lower) * (h - 24);
    segments.at(-1).push([x, y]);
  }
  const gradient = ctx.createLinearGradient(0, 0, 0, h); gradient.addColorStop(0, '#a0e18922'); gradient.addColorStop(1, '#a0e18900');
  ctx.strokeStyle = '#b1ed9b'; ctx.lineWidth = 2; ctx.lineJoin = 'round';
  for (const [index, points] of segments.entries()) {
    const first = points[0], last = points.at(-1);
    if (points.length > 1) {
      ctx.beginPath(); ctx.moveTo(first[0], h);
      for (const point of points) ctx.lineTo(...point);
      ctx.lineTo(last[0], h); ctx.closePath(); ctx.fillStyle = gradient; ctx.fill();
      ctx.beginPath(); ctx.moveTo(...first);
      for (const point of points.slice(1)) ctx.lineTo(...point);
      ctx.stroke();
    }
    if (points.length === 1 || index === segments.length - 1) {
      ctx.beginPath(); ctx.arc(...last, 3.4, 0, Math.PI * 2); ctx.fillStyle = '#c9f7b8'; ctx.fill();
    }
  }
  set(`${prefix}start`, equityTime.format(start)); set(`${prefix}end`, equityTime.format(end));
  set(`${prefix}caption`, segments.length > 1 ? `${caption} · 일부 기록 없음`
    : history.length > 1 && min === max ? flatCaption : caption);
}
function drawer(title) { lastFocus = document.activeElement; set('drawer-title', title); $('drawer-content').replaceChildren(); $('evidence-drawer').hidden = false; $('drawer-backdrop').hidden = false; document.body.style.overflow = 'hidden'; $('drawer-close').focus(); }
function closeDrawer() { $('evidence-drawer').hidden = true; $('drawer-backdrop').hidden = true; document.body.style.overflow = ''; lastFocus?.focus(); }
function section(title, text) { const box = el('section', null, 'drawer-section'); box.append(el('h3', title), el('p', human(text))); $('drawer-content').append(box); return box; }
function openEvidence(item, isDecision) {
  const decision = isDecision ? item : [...(state.decisions || [])].reverse().find(d => String(d.event_id) === String(item.id));
  drawer(`${item.symbol || '시스템'} · 판단 근거`);
  if (!isDecision) { section('감지 이벤트', kindNames[item.kind] || item.kind); section('감지 근거', item.reason); section('발생 시각', time(item.ts, true)); }
  if (!decision) { section('판단 상태', '이 이벤트에 연결된 판단이 아직 없습니다.'); return; }
  section('판단', kindNames[decision.action] || decision.action); section('판단 근거', decision.reason);
  const dl = dataPairs({ '신뢰도': decision.confidence == null ? '—' : pct(Number(decision.confidence) * 100).replace('+', ''), '포지션 비중': decision.position_fraction == null ? '—' : `${(Number(decision.position_fraction) * 100).toFixed(1)}%`, '유효 기한': time(decision.valid_until, true) }); $('drawer-content').append(dl);
  section('판단 무효화 조건', decision.invalidation || '별도 조건이 제공되지 않았습니다.');
  const riskSection = section('위험 요소', ''); const risks = Array.isArray(decision.risks) ? decision.risks : decision.risks ? [decision.risks] : ['등록된 위험 설명이 없습니다.']; const ul = el('ul'); risks.forEach(r => ul.append(el('li', human(r)))); riskSection.append(ul);
  const sources = Array.isArray(decision.sources) ? decision.sources : decision.sources ? [decision.sources] : [];
  const sourceSection = section('참고 자료 / 증거', sources.length ? '' : '외부 출처가 제공되지 않았습니다. 합성 데이터 판단입니다.');
  for (const source of sources) sourceSection.append(el('pre', human(source)));
  section('판단 ID', decision.id);
}

function positionSettingHelp(note) {
  const button = note.parentElement.querySelector('.setting-help-trigger');
  const anchor = button.getBoundingClientRect();
  const edge = 12, gap = 6;
  if (anchor.bottom < 0 || anchor.top > window.innerHeight || !anchor.width) {
    note.hidePopover();
    return;
  }
  const { width, height } = note.getBoundingClientRect();
  const left = Math.max(edge, Math.min(anchor.left, window.innerWidth - width - edge));
  const below = anchor.bottom + gap;
  const top = below + height <= window.innerHeight - edge ? below : Math.max(edge, anchor.top - height - gap);
  note.style.left = `${left}px`;
  note.style.top = `${top}px`;
}
for (const region of document.querySelectorAll('.setting-help')) {
  const button = region.querySelector('.setting-help-trigger');
  const note = $(button.getAttribute('popovertarget'));
  let hoverOpened = false, dismiss;
  region.addEventListener('pointerenter', event => {
    clearTimeout(dismiss);
    if (event.pointerType === 'mouse' && !note.matches(':popover-open')) {
      hoverOpened = true;
      note.showPopover();
      positionSettingHelp(note);
    }
  });
  region.addEventListener('pointerleave', () => {
    if (hoverOpened) dismiss = setTimeout(() => { if (hoverOpened) note.hidePopover(); }, 120);
  });
  button.addEventListener('click', event => {
    if (hoverOpened && note.matches(':popover-open')) {
      event.preventDefault();
      hoverOpened = false;
      clearTimeout(dismiss);
    }
  });
  note.addEventListener('toggle', event => {
    if (event.newState === 'open') positionSettingHelp(note);
    else { hoverOpened = false; clearTimeout(dismiss); }
  });
}
function moveOpenSettingHelp() {
  const open = document.querySelector('.setting-help-note:popover-open');
  if (open) positionSettingHelp(open);
}
window.addEventListener('scroll', moveOpenSettingHelp, { passive: true });
window.addEventListener('resize', moveOpenSettingHelp);

$('strategies').addEventListener('click', applyPaperStrategy);
$('news-symbol').addEventListener('change', () => renderWatchlistNews());
$('news-refresh').addEventListener('click', () => renderWatchlistNews(true));
for (const control of document.querySelectorAll('[data-preference]')) {
  const name = control.dataset.preference;
  const checkbox = control.type === 'checkbox';
  control[checkbox ? 'checked' : 'value'] = preferences.get(name);
  control.addEventListener('change', () => {
    const saved = preferences.update(name, checkbox ? control.checked : control.value);
    if (name === 'newsSymbol') $('news-symbol').value = control.value || state?.news_symbols?.[0]?.symbol || '';
    toast(saved ? '환경설정을 저장했습니다.' : '이 탭에 적용했습니다. 브라우저가 저장을 허용하지 않습니다.', !saved);
  });
}
$('internal-events').addEventListener('toggle', () => { if ($('internal-events').open && state) renderEvents(); });
document.querySelector('.skip').addEventListener('click', event => {
  event.preventDefault(); $('main').focus({ preventScroll: true }); $('main').scrollIntoView();
});
document.querySelectorAll('[data-paper-activity]').forEach(button => button.addEventListener('click', openPaperActivity));
$('paper-activity-close').addEventListener('click', () => paperActivity.close());
$('paper-activity-retry').addEventListener('click', () => loadPaperActivity(paperActivitySession));
paperActivity.addEventListener('click', event => { if (event.target === paperActivity) paperActivity.close(); });
$('paper-order-filter').addEventListener('click', event => {
  const button = event.target.closest('button[data-side]');
  if (button) selectPaperOrderSide(paperActivitySession, button.dataset.side);
});
document.querySelectorAll('[data-view]').forEach(button => button.addEventListener('click', () => navigate(button.dataset.view)));
document.querySelectorAll('[data-goto]').forEach(button => button.addEventListener('click', () => navigate(button.dataset.goto)));
const marketFilterButtons = [...document.querySelectorAll('[data-market]')];
function setMarketFilter(market) {
  marketFilter = market;
  marketFilterButtons.forEach(button => button.classList.toggle('selected', button.dataset.market === market));
}
marketFilterButtons.forEach(button => button.addEventListener('click', () => { setMarketFilter(button.dataset.market); if (state) renderMarkets(); }));
$('home-markets').addEventListener('click', event => {
  const picker = event.target.closest('[data-home-symbol]');
  if (!picker) return;
  const quote = (state.watchlist_quotes || state.ticks || []).find(tick => tick.symbol === picker.dataset.homeSymbol);
  if (!quote) return;
  renderHomeQuote(quote);
  if (state.news_symbols?.some(item => item.symbol === quote.symbol)) $('news-symbol').value = quote.symbol;
  renderWatchlistNews();
  for (const button of $('home-markets').querySelectorAll('[data-home-symbol]')) {
    button.setAttribute('aria-pressed', String(button === picker));
  }
  const chart = $('home-quote'), bounds = chart.getBoundingClientRect();
  if (bounds.top < document.querySelector('.site-header').offsetHeight || bounds.bottom > innerHeight) {
    chart.scrollIntoView({ block: 'start', behavior: preferences.isReduced() ? 'instant' : 'smooth' });
  }
});
$('drawer-close').addEventListener('click', closeDrawer); $('drawer-backdrop').addEventListener('click', closeDrawer);
document.addEventListener('keydown', event => {
  if (!$('evidence-drawer').hidden && event.key === 'Escape') closeDrawer();
  if (event.key === 'Tab' && (!$('evidence-drawer').hidden || !$('auth-overlay').hidden)) {
    const root = !$('auth-overlay').hidden ? $('auth-overlay') : $('evidence-drawer');
    const nodes = [...root.querySelectorAll('button:not(:disabled),input,select,a[href]')];
    if (nodes.length && event.shiftKey && document.activeElement === nodes[0]) { event.preventDefault(); nodes[nodes.length - 1].focus(); }
    else if (nodes.length && !event.shiftKey && document.activeElement === nodes[nodes.length - 1]) { event.preventDefault(); nodes[0].focus(); }
  }
});
$('auth-form').addEventListener('submit', async event => {
  event.preventDefault(); const button = event.submitter; button.disabled = true; set('auth-error', ''); token = $('auth-token').value.trim();
  try { state = await api('/api/state'); sessionStorage.setItem('orbit_admin_token', token); $('auth-overlay').hidden = true; $('auth-token').value = ''; render(); $('connection').className = 'connection connected'; $('connection').replaceChildren(el('i'), document.createTextNode('서버 연결됨')); $('connection-error').hidden = true; }
  catch (error) { set('auth-error', error.message); token = ''; }
  finally { button.disabled = false; }
});
$('logout').addEventListener('click', () => { token = ''; sessionStorage.removeItem('orbit_admin_token'); set('auth-error', ''); showAuth(); });
$('risk-reset').addEventListener('click', () => { if (state) populateRisk(true); });
for (const config of aiForms) {
  const {id, stateKey, path, draft} = config;
  const form = $(`${id}-settings-form`);
  form.addEventListener('input', () => { config.dirty = true; });
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      const payload = {
        model:$(`${id}-model`).value,
        day_calls:$(`${id}-day-calls`).valueAsNumber,
        day_usd:$(`${id}-day-usd`).valueAsNumber,
        month_usd:$(`${id}-month-usd`).valueAsNumber,
      };
      state[stateKey] = await api(path, {method:'PATCH',body:JSON.stringify(payload)});
      config.dirty = false;
      config.snapshot = '';
      renderAIForm(config);
      toast(draft ? '설정을 저장했습니다.' : '설정을 적용했습니다.');
      await refresh();
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
    }
  });
}
$('risk-form').addEventListener('submit', async event => {
  event.preventDefault(); const payload = {};
  for (const [name, , min, max, , factor = 1] of riskFields) { const input = $(`risk-${name}`); if (name === 'max_investment_krw' && !input.value) { payload[name] = null; continue; } const value = Number(input.value); if (!input.value || !Number.isFinite(value) || value < min || value > max) { input.reportValidity(); toast('리스크 설정의 허용 범위를 확인하세요.', true); return; } payload[name] = value / factor; }
  payload.enabled_markets = Object.fromEntries(['CRYPTO', 'KR', 'US'].map(m => [m, $(`risk-market-${m}`).checked]));
  payload.disabled_symbols = [...new Set($('disabled-symbols').value.split(',').map(s => s.trim()).filter(Boolean))];
  const button = event.submitter; button.disabled = true;
  try { state.risk = await api('/api/risk', { method: 'PATCH', body: JSON.stringify(payload) }); riskDirty = false; riskSnapshot = ''; populateRisk(true); toast('다음 모의 주문에 리스크 설정이 적용됩니다.'); await refresh(); } catch (error) { toast(error.message, true); } finally { button.disabled = false; }
});
$('kill-button').addEventListener('click', async () => {
  if (!state || autoBusy) return;
  const pause = !state.controls?.entries_paused;
  autoBusy = true;
  renderHealth();
  try {
    const result = await api('/api/paper-entries', {method:'PATCH',body:JSON.stringify({entries_paused:pause})});
    state.controls.entries_paused = result.entries_paused;
    toast(pause ? '신규 매수를 일시정지했습니다.' : '신규 매수를 재개했습니다.');
    await refresh();
  } catch (error) {
    toast(error.message,true);
  } finally {
    autoBusy = false;
    renderHealth();
  }
});
$('paper-stop-all').addEventListener('click', async () => {
  if (!state || autoBusy) return;
  const stop = !(state.controls.kill_switch || state.controls.halt_reason);
  autoBusy = true;
  renderHealth();
  try {
    const result = await api('/api/control', {method:'POST',body:JSON.stringify({kill_switch:stop})});
    Object.assign(state.controls, result);
    toast(stop ? '모든 모의 주문을 정지했습니다.' : '모의 주문 처리를 재개했습니다.');
    await refresh();
  } catch (error) { toast(error.message, true); }
  finally { autoBusy = false; renderHealth(); }
});
$('backtest-form').addEventListener('submit', async event => {
  event.preventDefault(); const button = event.submitter; button.disabled = true; button.textContent = '실험 실행 중…';
  try { await api('/api/backtest', { method: 'POST', body: JSON.stringify({ symbol: $('backtest-symbol').value, bars: Number($('backtest-bars').value) }) }); toast('합성 데이터 백테스트를 완료했습니다.'); await refresh(); }
  catch (error) { toast(error.message, true); } finally { button.disabled = false; button.replaceChildren(document.createTextNode('백테스트 실행 '), el('span', '↗')); }
});
$('paper-replay-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true; button.textContent = '비교 중…';
  try {
    const report = await api('/api/paper-replay', {method:'POST', timeoutMs:180000,
      body:JSON.stringify({minutes:Number($('paper-replay-minutes').value)})});
    state.paper_replays = [report]; renderPaperReplay();
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; button.textContent = '실제 시세 비교'; }
});
$('paper-shadow-toggle').addEventListener('click', async () => {
  if (!state || shadowBusy) return;
  shadowBusy = true; renderPaperShadow();
  try {
    state.paper_shadow = await api('/api/paper-shadow', { method:'POST', body:JSON.stringify({running:!state.paper_shadow?.running}) });
  } catch (error) { toast(error.message, true); }
  finally { shadowBusy = false; renderPaperShadow(); }
});
$('audit-button').addEventListener('click', async () => {
  drawer('감사 로그'); section('조회 중', '서버에서 감사 기록을 불러오고 있습니다.');
  try { const response = await api('/api/audit'); const entries = Array.isArray(response) ? response : response.entries || response.records || []; $('drawer-content').replaceChildren(); if (!entries.length) section('기록 없음', '아직 감사 로그가 없습니다.'); for (const entry of [...entries].reverse().slice(0, 100)) { const box = el('section', null, 'drawer-section'); box.append(el('pre', JSON.stringify(entry, null, 2))); $('drawer-content').append(box); } }
  catch (error) { $('drawer-content').replaceChildren(); section('조회 실패', error.message); }
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
window.addEventListener('resize', () => { drawChart(); drawHomeQuote(); });
window.addEventListener('hashchange', () => navigate(location.hash.slice(1)));
buildRiskForm(); navigate(location.hash.slice(1) || preferences.get('startView'));
if (token) refresh(); else showAuth();
setInterval(refresh, 2000);
