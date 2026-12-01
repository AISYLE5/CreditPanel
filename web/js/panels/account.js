/**
 * MiniMax Code / Trae CN 面板（两个实例共用一套代码）。
 *
 * 两者数据被归一化成 WorkBuddy `/api/overview` 的形状，所以图表渲染里没有
 * 任何一个 `if (provider === …)`。真正的差异只有一处，写在 `ACCOUNTS` 里：
 *
 * - **图上是消耗还是入账**：MiniMax 的上游能回答"某天花了多少 token"，
 *   Trae 的不能（每个候选接口都返回空或 404），所以后者画入账并写明。
 *
 * 批次表与 WorkBuddy 共用 `web/js/packs.js`：同一套列、同一套措辞、同一套
 * 折叠规则，所以各标签页切来切去时表格不会跳。
 */

import {
  $, escapeHtml, fmtNum, fmtInt, fmtTokens, showToast, setBusy, stampNow, grainFor,
} from '../format.js';
import {
  packRow, splitPacks, packsNote, packsSummary, packsEmpty, PACKS_ALL_DEAD, PACK_COLUMNS,
} from '../packs.js';
import { createChart } from '../chart.js';
import { createRangePicker } from '../range-picker.js';
import { createCheckinCard, tipRow } from '../checkin-card.js';
import { grantsSeries, usageSeries, earliestGrantDay } from '../series.js';
import { api } from '../api.js';
import { currentTab, requestStampRefresh } from '../ui-state.js';

const { getJSON, postJSON } = api;

export const ACCOUNTS = {
  minimax: {
    label: 'MiniMax Code',
    dom: 'mm',
    chartEmpty: '该区间没有用量记录',
    thirdCardLabel: '入账合计',
    thirdCardField: 'granted',
    // 和 Trae / WorkBuddy 一样折叠已用完的批次，主表只显示还有剩余的。
    hasDetail: true,
  },
  trae: {
    label: 'Trae CN',
    dom: 'trae',
    chartEmpty: '该区间没有入账记录',
    thirdCardLabel: '总额度',
    thirdCardField: 'total',
    hasDetail: true,
  },
};

/**
 * 有免费额度的上游清单。
 *
 * 从这里导出，别处就不该再写一遍 ['minimax', 'trae']——新增一个上游时
 * 那一行会散落到好几个文件里，漏一处就少一个标签页。
 */
export const ACCOUNT_PROVIDERS = Object.keys(ACCOUNTS);

/**
 * 按 `<template id="account-panel">` 克隆一个账号面板，并把 `data-slot` 换成
 * 带前缀的 id。
 *
 * 模板只写一遍，是因为两个面板的结构逐行相同；前缀化放在这里，是因为渲染
 * 代码要按 id 直接取节点，那比每次 `querySelector` 都快也更好读。
 */
function mountPanel(provider, cfg) {
  const template = document.getElementById('account-panel');
  if (!template) throw new Error('缺少 <template id="account-panel">');
  const fragment = template.content.cloneNode(true);
  const panel = fragment.querySelector('section');
  panel.id = `panel-${provider}`;
  panel.setAttribute('role', 'tabpanel');
  panel.setAttribute('aria-labelledby', `tab-${provider}`);

  for (const node of fragment.querySelectorAll('[data-slot]')) {
    const slot = node.dataset.slot;
    node.id = `${cfg.dom}-${slot}`;
    delete node.dataset.slot;
    if (slot === 'checkin') node.setAttribute('aria-describedby', `${cfg.dom}-checkin-tip`);
  }

  // 三处文案差异，全部来自配置，渲染代码里因此没有 if。
  fragment.querySelector(`#${cfg.dom}-chart-empty`).textContent = cfg.chartEmpty;
  fragment.querySelector(`#${cfg.dom}-kpi-third-label`).textContent = cfg.thirdCardLabel;

  // 只有需要折叠已用完批次的账号才有这块；没有的整个移除，不留一个空壳。
  if (!cfg.hasDetail) fragment.querySelector(`#${cfg.dom}-detail`)?.remove();

  document.querySelector('.page').appendChild(fragment);
}

/** 面板挂载完成后，ACCOUNTS 里按 id 取节点的映射。 */
export function initAccountPanels() {
  for (const [provider, cfg] of Object.entries(ACCOUNTS)) {
    mountPanel(provider, cfg);
    cfg.cards = {
      remain: `${cfg.dom}-kpi-remain`,
      used: `${cfg.dom}-kpi-used`,
      total: `${cfg.dom}-kpi-third`,
    };
    cfg.table = `${cfg.dom}-packs`;
    cfg.note = `${cfg.dom}-packs-note`;
    cfg.detail = cfg.hasDetail
      ? { box: `${cfg.dom}-detail`, summary: `${cfg.dom}-detail-summary`, body: `${cfg.dom}-detail-body` }
      : null;
  }
}

// The account snapshots, keyed by provider. Filled by loadAccounts(); read by
// the render and picker paths. `loaded` means "both providers have been asked",
// not "both succeeded": `failed` carries a transport-level failure, while a
// per-provider credential problem arrives as that provider's own state.

export const accountState = {
  providers: {},
  loaded: false,
  failed: null,
  stamps: {},
};

/**
 * Bucket a grant list into the chart's {days, modelOrder} payload.
 *
 * Deliberately the same shape the backend's `daily()` produces for WorkBuddy, so
 * `createChart` draws both without a branch. `model` carries the grant's group
 * name ("赠送积分" / "每日签到" / "用户福利"), which is what the bars stack by and
 * what the tooltip lists.
 *
 * `requests` is the number of grants in the bucket - the honest count for this
 * series, and what the tooltip's second row shows.
 */

/** 行渲染在 `web/js/packs.js`：三个面板共用同一套表格。 */
export const acctPackRow = packRow;


export function renderAcctCards(provider, balance) {
  const cfg = ACCOUNTS[provider].cards;
  const set = (id, text) => {
    const el = $(id);
    if (el) el.textContent = text;
  };
  if (!balance) {
    set(cfg.remain, '–');
    set(cfg.used, '–');
    set(cfg.total, '–');
    return;
  }
  set(cfg.remain, fmtNum(balance.remain));
  set(cfg.used, fmtNum(balance.used));
  // MiniMax counts what it handed out, Trae counts the whole allowance: each
  // card says the thing that account's own books make meaningful.
  // 每张卡说该账号自己的账目里最有意义的那个数：MiniMax 算发放了多少，
  // Trae 算总额度是多少。
  set(cfg.total, fmtNum(balance[ACCOUNTS[provider].thirdCardField]));
}


export function renderAcctTable(provider, balance) {
  const cfg = ACCOUNTS[provider];
  const tbody = $(cfg.table);
  const note = $(cfg.note);
  if (!tbody) return;

  if (!balance || !balance.items || !balance.items.length) {
    tbody.innerHTML = `<tr><td colspan="${PACK_COLUMNS}" class="empty">${packsEmpty(Boolean(balance))}</td></tr>`;
    if (note) note.textContent = '';
    if (cfg.detail) $(cfg.detail.box).hidden = true;
    return;
  }

  // One row per grant, because each grant expires on its own date. The table
  // used to merge same-name grants into 「每日签到 ×31」, which summed 31
  // check-ins into 2,857 credits and then had to show one expiry date for all
  // of them - the soonest, 11-30, where only 57 credits were actually at risk.
  // 分割与排序在 packs.js 里，与 WorkBuddy 那张表是同一份实现。
  const { all, live, dead } = splitPacks(balance.items);
  const canFold = Boolean(cfg.detail);

  tbody.innerHTML = live.length
    ? live.map(packRow).join('')
    : `<tr><td colspan="${PACK_COLUMNS}" class="empty">${PACKS_ALL_DEAD}</td></tr>`;

  if (note) note.textContent = packsNote({ all, live });

  // Spent grants keep their place in the ledger but carry no credits to lose,
  // so they fold away - the same split WorkBuddy's own pack table uses.
  if (cfg.detail) {
    const box = $(cfg.detail.box);
    if (canFold && dead.length) {
      box.hidden = false;
      $(cfg.detail.summary).textContent = packsSummary(dead.length);
      $(cfg.detail.body).innerHTML = dead.map(packRow).join('');
    } else {
      box.hidden = true;
      $(cfg.detail.body).innerHTML = '';
    }
  }
}

/** Per-provider rendering, driven by one snapshot entry. */

export function renderAccount(provider, providerState) {
  const balance = providerState ? providerState.balance : null;
  renderAcctCards(provider, balance);

  renderAcctTable(provider, balance);

  // The chart draws grants, so it depends on the balance half only.
  const chart = accountCharts[provider];
  if (chart) {
    chart.setData(providerState ? providerState.series : emptySeries());
  }

  const checkinCard = accountCheckins[provider];
  if (checkinCard) {
    // `active` is not a field these snapshots carry: the account panels show
    // the button whenever the provider answered at all, because the claim route
    // reports `already` / `unavailable` as ordinary outcomes rather than hiding.
    checkinCard.render(providerState ? {
      active: providerState.state !== 'unavailable',
      claimable: providerState.claimable === true,
      message: providerState.message,
      ...providerState,
    } : null);
  }
}


export function emptySeries() {
  return { days: [], modelOrder: [], totalCredit: 0, totalRequests: 0 };
}

/* ---------------- the two account instances ---------------- */


export const accountCharts = {};

export const accountCheckins = {};

export const accountPickers = {};

/**
 * The grant list a provider is currently charting.
 *
 * `itemDetail` is the flat list; it is preferred where it exists so the
 * timeline never depends on how the table happens to group rows. Trae used to
 * fold same-name grants into one row (`每日签到 ×9`), which put nine days of
 * check-ins on a single bar - the fold is gone, but reading the flat list keeps
 * the chart correct no matter what the table does.
 */

export function currentGrants(provider) {
  const entry = accountState.providers[provider];
  if (!entry || !entry.balance) return [];
  return entry.balance.itemDetail || entry.balance.items || [];
}

/** Re-bucket the grants we already hold. No request, so this is instant. */

export function rechartAccount(provider, startStr, endStr) {
  const entry = accountState.providers[provider];
  const balance = entry && entry.balance;
  // MiniMax reports real per-day consumption, so its chart draws that. Trae's
  // upstream has no equivalent route (see the note above `grantsSeries`), so it
  // keeps the credit series rather than showing a fabricated consumption curve.
  const series = provider === 'minimax' && balance && balance.usage
    ? usageSeries(balance.usage, startStr, endStr)
    : grantsSeries(currentGrants(provider), startStr, endStr, grainFor(startStr, endStr));
  if (entry) entry.series = series;
  const chart = accountCharts[provider];
  if (chart) chart.setData(series);
}

/** What the 全部 preset anchors on: the oldest day the chart can show. */

export function earliestChartDay(provider) {
  const entry = accountState.providers[provider];
  const usage = entry && entry.balance && entry.balance.usage;
  if (provider === 'minimax' && usage && usage.length) return usage[0].date;
  return earliestGrantDay(currentGrants(provider));
}


export function buildAccountInstances(provider) {
  const dom = ACCOUNTS[provider].dom;

  // MiniMax charts tokens it actually spent, so its axis and tooltip read in
  // tokens; Trae charts credits, so it keeps the credit wording.
  const consumption = provider === 'minimax';
  accountCharts[provider] = createChart({
    svgId: `${dom}-chart`,
    wrapId: `${dom}-chart-wrap`,
    emptyId: `${dom}-chart-empty`,
    tipId: `${dom}-tip`,
    countLabel: consumption ? '有用量模型数' : '入账笔数',
    formatValue: consumption ? fmtTokens : undefined,
  });

  accountPickers[provider] = createRangePicker({
    mount: $(`${dom}-range`),
    initialPreset: '30d',
    onChange: (start, end) => rechartAccount(provider, start, end),
    // Everything is in memory, so the anchor is synchronous and cannot fail.
    loadEarliest: () => earliestChartDay(provider),
  });

  accountCheckins[provider] = createCheckinCard({
    prefix: dom,
    tipHtml: (state) => accountTipHtml(provider, state),
    claim: () => postJSON(`/api/${provider}/checkin`),
    // The claim route answers with a fresh snapshot of THIS provider; the other
    // one's cache is dropped server-side, so drop ours too rather than keeping a
    // stale copy that only a 刷新 would refresh.
    afterClaim: () => loadAccounts({ force: true }),
  });
}

/** Hover panel for an account's check-in button. */

export function accountTipHtml(provider, state) {
  const rows = [];
  const perDay = state.todayPoints > 0 ? `${fmtInt(state.todayPoints)} 积分` : '积分';

  if (state.claimable) {
    rows.push(tipRow('今日可领', perDay));
  } else if (state.state === 'already') {
    rows.push(tipRow('今日已领', state.todayPoints > 0 ? `${fmtInt(state.todayPoints)} 积分` : '—'));
  }

  if (state.claimedDays > 0) rows.push(tipRow('本轮已领', `${state.claimedDays} 天`));
  if (state.cyclePoints > 0) rows.push(tipRow('本轮总额', `${fmtInt(state.cyclePoints)} 积分`));
  if (state.account) rows.push(tipRow('账号', state.account));
  if (state.source && state.source !== 'plugin') rows.push(tipRow('登录态', '桌面端'));
  if (state.expiry) {
    rows.push(tipRow('凭证到期', String(state.expiry).slice(0, 16).replace('T', ' ')));
  }

  const parts = [
    `<div class="tip-title">${escapeHtml(state.label || ACCOUNTS[provider].label)}</div>`,
    `<div class="tip-sep"></div>`,
    rows.join(''),
  ];
  if (state.message) {
    parts.push(`<div class="tip-note">${escapeHtml(state.message)}</div>`);
  }
  return parts.join('');
}

/* ---------------- accounts loading ---------------- */

/** Render everything for one provider from its snapshot entry. */

export function applyAccount(provider, providerState) {
  accountState.providers[provider] = providerState;

  // The provider's own reason for failing is more useful than a generic one, so
  // it goes in that panel's alert slot with the account's name in front of it.
  const alertEl = $(`${ACCOUNTS[provider].dom}-alert`);
  const reason = providerState
    ? (providerState.ok ? providerState.balanceError : providerState.message)
    : '尚未读取到该账号的数据';

  if (reason && alertEl) {
    alertEl.textContent = `${ACCOUNTS[provider].label}：${reason}`
      + (providerState && providerState.state === 'unavailable'
        ? (provider === 'minimax'
          ? '（可在终端执行 python -m creditpanel.domain.providers --login 重新授权）'
          : '（打开一次 Trae 桌面端后会自动恢复）')
        : '');
    alertEl.hidden = false;
  } else if (alertEl) {
    alertEl.hidden = true;
  }

  // The 全部 preset needs an anchor; now that the grants are in hand it can
  // point at the oldest one instead of a guessed 90 days.
  const picker = accountPickers[provider];
  const earliest = earliestChartDay(provider);
  if (picker && earliest) picker.setEarliest(earliest);

  // Keep whatever range the user picked; re-bucket it against the new data.
  if (picker) {
    const [start, end] = picker.range;
    rechartAccount(provider, start, end);
  }

  renderAccount(provider, providerState);
  accountState.loaded = true;
  accountState.stamps[provider] = stampNow();
  if (currentTab() === provider) requestStampRefresh();
}


// 在途的普通加载。预热与首次切换可能同时触发，复用同一个请求而不是打两次
// 上游——各账号的往返要 ~1s，重复请求只会让面板两次重绘互相打架。
let inFlight = null;

export function loadAccounts({ force = false } = {}) {
  if (!force && inFlight) return inFlight;
  const job = loadAccountsNow({ force });
  if (!force) {
    inFlight = job;
    job.finally(() => { if (inFlight === job) inFlight = null; });
  }
  return job;
}

async function loadAccountsNow({ force = false } = {}) {
  const targets = ACCOUNT_PROVIDERS;
  setBusy(true);
  for (const provider of targets) {
    // Skeleton: say what is happening rather than leaving the last numbers up
    // as if they were current.
    if (!accountState.loaded) {
      for (const id of Object.values(ACCOUNTS[provider].cards)) $(id).textContent = '…';
    }
  }
  try {
    // 每个上游有自己的路由，所以逐个取；它们互不依赖，并行发。
    // 一个挂了只影响它自己那一份：其他上游照样出数。
    const results = await Promise.all(targets.map(async (provider) => {
      try {
        const data = await getJSON(`/api/${provider}${force ? '?refresh=true' : ''}`);
        return [provider, data];
      } catch (err) {
        return [provider, null];
      }
    }));
    const byName = new Map(results);
    for (const provider of targets) applyAccount(provider, byName.get(provider) || null);
  } catch (err) {
    // A third-party failure must not paint an error over the WorkBuddy tab.
    // `failed` is only a transport-level marker: it stops the lazy loader from
    // retrying on every tab switch (which would hammer a dead port), while the
    // 刷新 button still retries deliberately.
    accountState.failed = err.message;
    for (const provider of targets) {
      applyAccount(provider, {
        provider,
        label: ACCOUNTS[provider].label,
        state: 'error',
        ok: false,
        message: `读取失败：${err.message}`,
        claimable: false,
        balance: null,
        balanceError: err.message,
      });
    }
  } finally {
    // A deliberate load (the 刷新 button passes force) clears the marker, so the
    // automatic first-visit load can try again once the service is back.
    if (force) accountState.failed = null;
    setBusy(false);
  }
}

