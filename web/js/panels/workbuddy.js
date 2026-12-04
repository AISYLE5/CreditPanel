/**
 * WorkBuddy 面板：账号池、KPI、积分包表、加载编排。
 *
 * 这一块的核心是"账号池决定这一页在看谁"：账号池必须在任何 WorkBuddy 请求
 * 之前落地，否则首屏会先显示服务端的默认账号、再在用户眼皮底下换掉。
 */

import {
  $, escapeHtml, fmtNum, fmtInt, showAlert, showToast, setBusy, stampNow,
  daysBetween, grainFor,
} from '../format.js';
import {
  packRow, splitPacks, packsNote, packsSummary, packsEmpty, PACKS_ALL_DEAD, PACK_COLUMNS,
} from '../packs.js';
import { createChart } from '../chart.js';
import { createRangePicker } from '../range-picker.js';
import { createCheckinCard, tipRow } from '../checkin-card.js';
import { api } from '../api.js';
import { positionThumb, enableDrag } from '../segmented.js';
import { currentTab, requestStampRefresh } from '../ui-state.js';

const { getJSON, postJSON } = api;

/** 与后端 MAX_QUERY_DAYS 一致：超过这个跨度就不发请求，直接提示。 */
export const MAX_DAYS = 730;

export function renderCredits(credits) {
  if (!credits) {
    $('kpi-remain').textContent = '–';
    return;
  }
  $('kpi-remain').textContent = fmtNum(credits.remain);
}

/* ---------------- credit packages ---------------- */

/** 行渲染在 `web/js/packs.js`：三个面板共用同一套表格。 */

export function renderPacks(credits) {
  const tbody = $('packs');
  if (!credits || !credits.items || !credits.items.length) {
    tbody.innerHTML = `<tr><td colspan="${PACK_COLUMNS}" class="empty">${packsEmpty(Boolean(credits))}</td></tr>`;
    $('packs-note').textContent = '';
    $('packs-more').hidden = true;
    return;
  }

  const { all, live, dead } = splitPacks(credits.items);

  tbody.innerHTML = live.length
    ? live.map(packRow).join('')
    : `<tr><td colspan="${PACK_COLUMNS}" class="empty">${PACKS_ALL_DEAD}</td></tr>`;

  $('packs-note').textContent = packsNote({ all, live });

  if (dead.length) {
    $('packs-more').hidden = false;
    $('packs-more-summary').textContent = packsSummary(dead.length);
    $('packs-dead').innerHTML = dead.map(packRow).join('');
  } else {
    $('packs-more').hidden = true;
  }
}

/* ---------------- 每日签到 tooltip ---------------- */

/**
 * Build the hover panel for WorkBuddy's check-in button.
 *
 * Every value comes from the /api/checkin payload — nothing is inferred.
 *
 *   claimedDays days claimed this season, NOT a streak (the upstream
 *               `streak_days` counts entries in `checkin_dates`, which have
 *               gaps), so it is labelled 本期已领.
 *
 * There is no 连续签到 row: a consecutive-day counter was derived from the same
 * dates for a while, but it read as a live streak while it was really the
 * longest historical run, and it showed 0 whenever the upstream sent no dates
 * at all. The panel now reports only what the server actually knows.
 */

export function wbTipHtml(c) {
  const rows = [];
  const perDay = c.dailyCredit > 0 ? `${fmtInt(c.dailyCredit)} 积分` : '积分';

  if (c.claimable) {
    rows.push(tipRow('今日可领', c.todayCredit > 0 ? `${fmtInt(c.todayCredit)} 积分` : perDay));
  } else {
    rows.push(tipRow('今日已领', c.todayCredit > 0 ? `${fmtInt(c.todayCredit)} 积分` : '—'));
  }
  rows.push(tipRow('本期已领', `${c.claimedDays} 天`));
  if (c.totalCredits > 0) rows.push(tipRow('本期累计', `${fmtInt(c.totalCredits)} 积分`));

  // Week strip: the server sends a 7-slot progress array, so show it directly
  // rather than deriving a week from the date list (which would disagree).
  let week = '';
  if (c.weekProgress && c.weekProgress.length) {
    const dots = c.weekProgress.map((on) => `<i class="${on ? 'on' : ''}"></i>`).join('');
    week =
      `<div class="tip-row"><span class="tip-k">本周签到</span>` +
      `<span class="tip-v"><span class="tip-week">${dots}</span> ` +
      `${c.weekCheckinDays}/${c.weekProgress.length}</span></div>`;
  }

  const parts = [
    `<div class="tip-title">${escapeHtml(c.activityName || '每日签到')}</div>`,
    `<div class="tip-sep"></div>`,
    rows.join(''),
    week,
  ];

  // Closing line: what happens next, which is what a user hovers to find out.
  parts.push(
    `<div class="tip-note">` +
      (c.claimable
        ? `领取后明日可再领 ${perDay}`
        : `明日可再领 ${perDay}`) +
      (c.endTime ? ` · 活动截止 ${escapeHtml(c.endTime.slice(0, 10))}` : '') +
    `</div>`
  );

  return parts.join('');
}

/* ---------------- the WorkBuddy instance of everything ---------------- */


export const wbTip = createCheckinCard({
  prefix: 'wb',
  tipHtml: wbTipHtml,
  // The claim targets the account the tab is showing, not "whatever the server
  // considers current" - with a pool those are two different accounts.
  claim: () => claimSelectedAccount(),
  afterClaim: () => Promise.all([loadCheckin(), refreshBalances()]),
});

// The oldest day with usage, from /api/coverage. The 全部 preset needs a real
// anchor: guessing "N days back" would either miss history or chart a stretch
// of guaranteed-empty days.

export const wbChart = createChart({
  svgId: 'wb-chart',
  wrapId: 'wb-chart-wrap',
  emptyId: 'wb-chart-empty',
  tipId: 'wb-tip',
  countLabel: '请求次数',
});


export let wbStamp = '';


export const wbPicker = createRangePicker({
  mount: $('wb-range'),
  initialPreset: '30d',
  onChange: (start, end) => loadRange(start, end),
  // The oldest day with usage is a property of the ACCOUNT, so the lookup is
  // scoped to the one being shown.
  loadEarliest: loadCoverage,
});


export function applyWbData(data) {
  wbChart.setData(data);
  $('kpi-used').textContent = fmtNum(data.totalCredit);
  $('kpi-req').textContent = fmtInt(data.totalRequests);
}


export function finishLoad(data) {
  renderCredits(data.credits);
  renderPacks(data.credits);
  // `checkin` is null when the upstream status call failed; keep whatever the
  // dedicated /api/checkin load already rendered rather than hiding a working
  // button just because the overview's copy came back empty.
  if (data.checkin) wbTip.render(data.checkin);
  applyWbData(data);
  wbStamp = stampNow();
  if (currentTab() === 'wb') requestStampRefresh();
  warnIfTruncated(data);
}

/**
 * The upstream API caps responses at 3000 rows, which can silently shorten a
 * day's data. We fetch per-day to stay under it, but say so if a single day
 * still hits the ceiling rather than showing a quietly incomplete chart.
 */

export function warnIfTruncated(data) {
  const days = data.truncatedDays || [];
  if (!days.length) return;
  const list = days.slice(0, 3).join('、') + (days.length > 3 ? ' 等' : '');
  showAlert(`以下日期记录数超过接口上限 3000 条，数据可能不完整：${list}`);
}


/**
 * 每次取数领一个序号，只有最新的那次可以写进 DOM。
 *
 * 区间切换是异步的：点「全部」再点「上月」，两个请求同时在飞，谁先回来
 * 谁后回来都不由人定。没有这道闸，慢的那个后到就会把新的视图覆盖成旧的——
 * 用户看到的是「点了没反应」或者「数据对不上区间」。
 */
let loadSeq = 0;

function beginLoad() {
  loadSeq += 1;
  return loadSeq;
}

function isCurrent(seq) {
  return seq === loadSeq;
}

export async function loadOverview(days, { force = false } = {}) {
  const seq = beginLoad();
  setBusy(true);
  showAlert('');
  try {
    // The server derives the window from `days` (end = today, start = end -
    // days + 1), so a one-day request is the only hourly one. Asking for the
    // grain up front avoids a second round trip to correct it.
    const grain = days === 1 ? 'hour' : 'day';
    const url = `/api/overview?days=${days}&grain=${grain}${force ? '&refresh=true' : ''}`;
    const data = await getJSON(withAccount(url));
    if (!isCurrent(seq)) return;
    finishLoad(data);
  } catch (err) {
    if (!isCurrent(seq)) return;
    showAlert(err.message);
    markKpisFailed();
  } finally {
    setBusy(false);
  }
}


export async function loadRange(start, end, { force = false } = {}) {
  const seq = beginLoad();
  setBusy(true);
  showAlert('');
  try {
    const g = grainFor(start, end);
    const data = await getJSON(withAccount(
      `/api/usage?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}` +
        `&grain=${g}${force ? '&refresh=true' : ''}`
    ));
    if (!isCurrent(seq)) return;
    applyWbData(data);
    wbStamp = stampNow();
    if (currentTab() === 'wb') requestStampRefresh();
    if (data.credits) {
      renderCredits(data.credits);
      renderPacks(data.credits);
    }
    warnIfTruncated(data);
  } catch (err) {
    if (!isCurrent(seq)) return;
    showAlert(err.message);
    markKpisFailed();
  } finally {
    setBusy(false);
  }
}


export function markKpisFailed() {
  for (const id of ['kpi-remain', 'kpi-used', 'kpi-req']) {
    $(id).textContent = '—';
  }
}


export async function loadHealth() {
  // The header no longer carries a credential line (see index.html), so the
  // alert slot is the only place a broken credential is reported now. A healthy
  // account needs no message: the account pool row already shows who it is.
  try {
    const h = await getJSON(withAccount('/api/health'));
    if (!h.loggedIn) {
      showAlert(
        `${h.detail || '未找到 WorkBuddy 登录凭证。'}打开一次 WorkBuddy 桌面端即可自动刷新，然后点「刷新」。`
      );
    }
  } catch {
    // A transport failure is reported by the overview load; nothing to add here.
  }
}


export async function loadCheckin() {
  try {
    wbTip.render(await getJSON(withAccount('/api/checkin')));
  } catch {
    // A missing status must not block the dashboard; just hide the button.
    wbTip.render(null);
  }
}

/** Pull just the balances + check-in state, leaving the chart range alone. */

export async function refreshBalances() {
  try {
    const credits = await getJSON(withAccount('/api/credits'));
    renderCredits(credits);
    renderPacks(credits);
  } catch {
    /* the toast already reported the outcome; balances can catch up on refresh */
  }
}


export const WB_ACCOUNT_KEY = 'wbp.wbAccount';

/**
 * The pool state.
 *
 * `accountId` is the account every WorkBuddy request carries. `serverCurrent`
 * is what the server would use if a request said nothing - kept apart from
 * `accountId` because the two can differ: the user picked a row in this
 * browser while the launcher still defaults to another one.
 */

export const wbPool = {
  accounts: [],
  accountId: null,
  serverCurrent: null,
  loaded: false,
  failed: null,
};

/**
 * Append the selected account to a WorkBuddy URL.
 *
 * Every WorkBuddy route accepts an optional `account`; omitting it means "the
 * server's current account", which is what the panel did before the pool
 * existed. The pool always sends one, so the tab shows the row the user picked
 * rather than whichever credential the launcher last wrote.
 */

export function withAccount(url) {
  if (!wbPool.accountId) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}account=${encodeURIComponent(wbPool.accountId)}`;
}

/** The oldest day with usage, for the account being shown. */

export async function loadCoverage() {
  const c = await getJSON(withAccount('/api/coverage'));
  return c.earliest || null;
}

/** The account's display name; a credential can exist without a nickname. */

export function accountName(a) {
  return a.nickname || a.uid || a.id || '未命名账号';
}

/**
 * One flat segment in the WorkBuddy account switcher.
 *
 * Same control as the provider tabs: one button per account, selected state in
 * ink. No dropdown, no second dashboard -- just a name to switch to.
 */
function accountSegment(a) {
  const selected = a.id === wbPool.accountId;
  const label = accountName(a);
  return `<button class="tab" role="tab" data-id="${escapeHtml(a.id)}"
              aria-selected="${selected}" tabindex="${selected ? 0 : -1}"
              title="${escapeHtml(label)}">${escapeHtml(label)}</button>`;
}

/** Paint the flat account segments from the current pool state. */
export function renderPool() {
  const box = $('acct-switch');
  if (!box) return;

  if (!wbPool.loaded) {
    box.innerHTML = '<span class="acct-empty">读取中…</span>';
  } else if (!wbPool.accounts.length) {
    box.innerHTML = '<span class="acct-empty">无账号</span>';
  } else {
    // 滑块是容器的子元素，innerHTML 会把上一次已经摆好位置的它一起删掉。
    // 新建的滑块从 translateX(0)（第一段）出发，再带着 .2s 过渡滑到真正选中的
    // 那一段——于是每次重绘（刷新、领取后）都能看到选中块「先瞬移到第一个再
    // 瞬移回来」。先摘下它，重建按钮后再原样放回，位置就从头到尾没动过。
    const thumb = box.querySelector('.tab-thumb');
    if (thumb) thumb.remove();
    box.innerHTML = wbPool.accounts.map(accountSegment).join('');
    if (thumb) box.appendChild(thumb);
  }
  positionThumb(box);
}

/** No-credential state: the switcher itself says so instead of a dropdown. */
export function setPoolAlert(msg) {
  // The account switcher shows 无账号 when empty; the reason is already shown
  // by the top-level alert, so there is nothing extra to paint here.
}

/** The account this browser last selected, if any. */

export function readRememberedAccount() {
  try {
    return localStorage.getItem(WB_ACCOUNT_KEY);
  } catch {
    return null;
  }
}

/**
 * Load the pool and reconcile it with the current selection.
 *
 * The remembered id wins over the server's `current`: the user picked a row in
 * this browser, and the server's default only says what the launcher would
 * start with. A remembered id that is no longer in the list (its credential
 * file was deleted) falls back to the server's current account.
 */

export async function loadPool() {
  try {
    // 切换器只用 id 与昵称：余额与签到态由 /api/overview 负责，这里再要一遍
    // 就是让首屏多等每个账号两次上游往返（实测 ~0.5s）。
    const data = await getJSON('/api/workbuddy/accounts?balances=0');
    const accounts = Array.isArray(data.accounts) ? data.accounts : [];
    wbPool.accounts = accounts.filter((a) => a && a.id);
    wbPool.serverCurrent = data.current || null;
    wbPool.loaded = true;
    wbPool.failed = null;

    const ids = new Set(wbPool.accounts.map((a) => a.id));
    const remembered = readRememberedAccount();
    const target = (remembered && ids.has(remembered) ? remembered : null)
      || wbPool.serverCurrent
      || (wbPool.accounts[0] && wbPool.accounts[0].id)
      || null;
    wbPool.accountId = target;

    setPoolAlert(wbPool.accounts.length ? '' :
      '没有找到任何 WorkBuddy 登录凭证。打开一次 WorkBuddy 桌面端登录后，DSH 插件会把它写进凭据库，这里就会出现对应账号；也可以点「刷新」重新读取。');
    renderPool();

    // The server's current is what the launcher defaults to, so a UI choice
    // that differs from it is pushed there. Only when it differs: the boot
    // path should not spend a pointless POST.
    if (target && target !== wbPool.serverCurrent) {
      try {
        await postJSON('/api/workbuddy/select', { account: target });
        wbPool.serverCurrent = target;
      } catch (err) {
        showToast(`设置当前账号失败：${err.message}`, 'warn');
      }
    }
  } catch (err) {
    wbPool.loaded = true;
    wbPool.failed = err.message;
    setPoolAlert(`读取账号池失败：${err.message}`);
    renderPool();
  }
}

/**
 * Switch the WorkBuddy tab to another account.
 *
 * Three things happen: the server is told which account is current (so the
 * launcher starts on this one), the choice is remembered in this browser, and
 * the tab is reloaded for the new account. MiniMax and Trae are untouched -
 * they have their own credentials and their own panels.
 */

export async function selectAccount(id) {
  if (!id || id === wbPool.accountId) return;
  if (!wbPool.accounts.some((a) => a.id === id)) return;

  wbPool.accountId = id;
  try {
    localStorage.setItem(WB_ACCOUNT_KEY, id);
  } catch {
    /* private mode: the choice simply is not remembered */
  }
  renderPool();

  try {
    await postJSON('/api/workbuddy/select', { account: id });
    wbPool.serverCurrent = id;
  } catch (err) {
    // The switch itself still works: every WorkBuddy request carries the
    // account id, so the panel already shows the right account.
    showToast(`切换账号失败：${err.message}`, 'warn');
  }

  await loadAccountScope();
}

/**
 * Reload the WorkBuddy tab for the account now being shown.
 *
 * The visible range survives the switch - it is a property of the view, not of
 * the credential - with one exception: the 全部 anchor is the oldest day with
 * usage, which IS a property of the account, so it is re-read for the new one.
 */

export async function loadAccountScope() {
  if (wbPicker.preset === 'all') {
    const earliest = await loadCoverage().catch(() => null);
    wbPicker.setEarliest(earliest);
  }
  await loadWorkbuddyTab();
}

/**
 * Claim the daily credits of the account the tab is showing.
 *
 * The per-account route answers `{ok, status, message, account}`; the shared
 * check-in card knows the older `{ok, state, message}` vocabulary, so the
 * response is translated here instead of teaching the card a second one.
 *
 * A successful claim also returns the refreshed account, which is the
 * cheapest way to keep the pool row in step with what was just claimed.
 */

export async function claimSelectedAccount() {
  const id = wbPool.accountId;
  if (!id) throw new Error('尚未选择账号');
  const res = await postJSON(`/api/workbuddy/accounts/${encodeURIComponent(id)}/checkin`);
  if (res.account) {
    const idx = wbPool.accounts.findIndex((a) => a.id === res.account.id);
    if (idx >= 0) wbPool.accounts[idx] = res.account;
    renderPool();
  }
  return {
    ok: res.ok === true,
    state: res.status,
    message: res.message,
  };
}

/**
 * Wire the flat account switcher.
 *
 * Delegated on the container because segments are re-rendered on every pool
 * refresh; binding each one would leak a listener per refresh. Like the provider
 * tabs it is hidden off the WorkBuddy tab, whose credentials are not in this pool.
 */
export function initPool() {
  const box = $('acct-switch');
  if (!box) return;
  enableDrag(box, selectAccount);

  box.addEventListener('click', (ev) => {
    const seg = ev.target.closest ? ev.target.closest('.tab[data-id]') : null;
    if (seg) selectAccount(seg.dataset.id);
  });

  box.addEventListener('keydown', (ev) => {
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    const seg = ev.target.closest ? ev.target.closest('.tab[data-id]') : null;
    if (!seg) return;
    ev.preventDefault();
    selectAccount(seg.dataset.id);
  });
}


export function wbExplicitRange() {
  if (wbPicker.preset === 'custom') return wbPicker.range;
  if (wbPicker.preset === 'all') return wbPicker.range;
  return null;
}

/**
 * Reload the WorkBuddy tab: the chart for the current range, the health line
 * and the check-in state.
 *
 * Shared by the 刷新 button and by switching accounts - both mean "show this
 * account's data for the range I am looking at". The range is read from the
 * picker rather than reset, so a switch does not silently throw away the
 * interval the user had chosen.
 */

export async function loadWorkbuddyTab({ force = false } = {}) {
  const explicit = wbExplicitRange();
  if (explicit) {
    await loadRange(explicit[0], explicit[1], { force });
  } else {
    const [s, e] = wbPicker.range;
    const span = daysBetween(s, e);
    if (span > MAX_DAYS) {
      showAlert(`该区间共 ${span} 天，超过 ${MAX_DAYS} 天上限。`);
    } else {
      await loadOverview(span, { force });
    }
  }
  await Promise.all([loadHealth(), loadCheckin()]);
}

// Guards against a second click while a refresh is still running. The button
// deliberately stays enabled so it keeps its hover state, so this has to be an
// explicit flag rather than `disabled`. Without it, two rapid clicks each fire
// `force: true`, which clears the backend cache twice and races two responses
// into the same DOM.
