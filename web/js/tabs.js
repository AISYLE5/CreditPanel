/**
 * 标签页：整块面板切换，而不是同一页的过滤。
 *
 * 各上游各有自己的凭证、刷新节奏与失败方式，而 WorkBuddy 的用量区间对 MiniMax
 * 的余额没有任何意义。选中的标签记在 localStorage，也镜像到地址栏 hash，
 * 所以 `#trae` 这样的链接能直接定位到某个面板。
 */

import { $ } from './format.js';
import { currentTab, setCurrentTab, onStampRefresh } from './ui-state.js';
import { wbStamp, wbChart } from './panels/workbuddy.js';
import { accountState, accountCharts, loadAccounts } from './panels/account.js';
import { positionThumb, enableDrag } from './segmented.js';

export const TAB_STORAGE_KEY = 'wbp.tab';

export const TABS = ['wb', 'trae', 'minimax'];

// 当前标签页放在 ui-state 里，而不是这个模块的局部变量：WorkBuddy 面板也要
// 知道"我现在是不是可见的那个"，而它不能反过来 import 这个模块。

/** Which timestamp belongs to the tab being shown. */

export function tabStamp(tab) {
  return tab === 'wb' ? wbStamp : (accountState.stamps[tab] || '');
}

/**
 * Render the stamp for the active tab.
 *
 * An account tab has no timestamp until its first snapshot lands, and an empty
 * slot there reads as "nothing to report" rather than "not loaded" — so it says
 * 加载中… instead. Once the snapshot arrives, `applyAccount` fills it in.
 */

export function paintStamp() {
  const el = $('stamp');
  if (!el) return;
  const stamp = tabStamp(currentTab());
  el.textContent = stamp || (currentTab() === 'wb' ? '' : '加载中…');
}


export function showTab(tab, { remember = true } = {}) {
  if (!TABS.includes(tab)) tab = 'wb';
  setCurrentTab(tab);

  for (const name of TABS) {
    const panel = $(`panel-${name}`);
    const button = $(`tab-${name}`);
    const on = name === tab;
    if (panel) panel.hidden = !on;
    if (button) {
      button.setAttribute('aria-selected', String(on));
      button.tabIndex = on ? 0 : -1;
      button.classList.toggle('active', on);
    }
  }

  paintStamp();
  positionThumb($('provider-tabs'));
  // The WorkBuddy account switcher only makes sense on its own tab.
  const switcher = $('acct-switch');
  if (switcher) switcher.hidden = tab !== 'wb';
  // The charts measure their wrapper, and a hidden wrapper has no width. A tab
  // that was rendered while hidden therefore has to be redrawn on first show.
  if (tab !== 'wb') {
    const chart = accountCharts[tab];
    if (chart) requestAnimationFrame(() => chart.redraw());
  } else {
    wbChart.redraw();
  }

  if (remember) {
    try {
      localStorage.setItem(TAB_STORAGE_KEY, tab);
    } catch {
      /* private mode: the tab simply is not remembered */
    }
  }
  // The hash mirrors the visible tab, so an address can name a panel directly
  // (`#trae`) and a reload lands where the last one did.
  try {
    const hash = tab === 'wb' ? '' : `#${tab}`;
    if (window.location.hash !== hash) {
      history.replaceState(null, '', `${window.location.pathname}${window.location.search}${hash}`);
    }
  } catch {
    /* history is unavailable in a sandboxed frame; the tabs still work */
  }

  // First visit pays for the snapshots; later visits reuse them.
  if (tab !== 'wb' && !accountState.loaded && !accountState.failed) {
    loadAccounts();
  }
}


export function initTabs() {
  enableDrag($('provider-tabs'), showTab);
  for (const name of TABS) {
    const button = $(`tab-${name}`);
    if (!button) continue;
    button.addEventListener('click', () => showTab(name));
    // Arrow keys / Home / End move between tabs, per the ARIA tabs pattern.
    button.addEventListener('keydown', (e) => {
      const index = TABS.indexOf(name);
      let next = null;
      if (e.key === 'ArrowRight') next = TABS[(index + 1) % TABS.length];
      else if (e.key === 'ArrowLeft') next = TABS[(index - 1 + TABS.length) % TABS.length];
      else if (e.key === 'Home') next = TABS[0];
      else if (e.key === 'End') next = TABS[TABS.length - 1];
      if (!next) return;
      e.preventDefault();
      showTab(next);
      $(`tab-${next}`).focus();
    });
  }

  let stored = null;
  try {
    // The hash wins when present: a link to `#trae` means that panel, whatever
    // the last session happened to be looking at.
    const hash = window.location.hash.replace(/^#/, '');
    stored = TABS.includes(hash) ? hash : localStorage.getItem(TAB_STORAGE_KEY);
  } catch {
    /* private mode */
  }
  showTab(stored || 'wb', { remember: false });
}

