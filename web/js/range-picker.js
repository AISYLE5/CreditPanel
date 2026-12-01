/**
 * 时间维度选择器 —— 一个工厂，三个实例。
 *
 * 左侧预设列表，选「自定义」时弹出双月日历。粒度不由用户选，而是按区间
 * 推导：单日按小时、多日按天（与 DeepSeek 用量页一致）。
 *
 * MAX_DAYS 与后端 MAX_QUERY_DAYS 对齐；「全部」的锚点由调用方提供——猜一个
 * 天数要么漏掉历史，要么画出整屏保证为空的柱子。
 */

import { $, daysBetween, startOfDay, addDays, fmtCN } from './format.js';

const MAX_DAYS = 730;
// 全部 starts at the oldest day with data. If that lookup fails we must NOT
// guess MAX_DAYS: a 730-day range is ~730 day-sized requests for WorkBuddy,
// which would stall the page for tens of seconds. Fall back to a range that is
// quick and still almost certainly covers the account.

const ALL_FALLBACK_DAYS = 90;


const PRESET_LABEL = {
  today: '今天',
  yesterday: '昨天',
  '7d': '近 7 天',
  '30d': '近 30 天',
  thisMonth: '本月',
  lastMonth: '上月',
  all: '全部',
  custom: '自定义',
};

/** Resolve a preset into a concrete [start, end] pair of local dates. */

function presetRange(name, earliest) {
  const today = startOfDay(new Date());
  switch (name) {
    case 'today':
      return [today, today];
    case 'yesterday': {
      const y = addDays(today, -1);
      return [y, y];
    }
    case '7d':
      return [addDays(today, -6), today];
    case '30d':
      return [addDays(today, -29), today];
    case 'thisMonth':
      return [new Date(today.getFullYear(), today.getMonth(), 1),
              new Date(today.getFullYear(), today.getMonth() + 1, 0)];
    case 'lastMonth':
      return [new Date(today.getFullYear(), today.getMonth() - 1, 1),
              new Date(today.getFullYear(), today.getMonth(), 0)];
    case 'all':
      // Start at the oldest day that actually has data, discovered by the
      // backend. If that lookup failed, fall back to a bounded recent range
      // rather than a speculative multi-year one (see ALL_FALLBACK_DAYS).
      return [earliest
        ? new Date(`${earliest}T00:00:00`)
        : addDays(today, -(ALL_FALLBACK_DAYS - 1)), today];
    default:
      return [today, today];
  }
}

/**
 * Build one picker inside `mount`.
 *
 * `onChange(start, end, {preset})` fires whenever the visible range changes;
 * the caller decides what to do with it (WorkBuddy re-queries, the account
 * panels re-bucket what they already have).
 *
 * `loadEarliest()` is optional and lazily awaited the first time 全部 is picked,
 * because only WorkBuddy has to walk backwards through the API for it. The
 * account panels pass a synchronous value.
 */

export function createRangePicker({ mount, initialPreset = '30d', onChange, loadEarliest }) {
  mount.innerHTML = `
    <button class="range-trigger" aria-haspopup="listbox" aria-expanded="false">
      <span class="range-label">时间维度</span>
      <span class="range-value"></span>
      <svg class="range-caret" viewBox="0 0 12 12" aria-hidden="true">
        <path d="M2.5 4.5 6 8l3.5-3.5" fill="none" stroke="currentColor"
              stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
    </button>

    <div class="range-pop" hidden>
      <ul class="range-menu" role="listbox">
        <li role="option" data-preset="today">今天</li>
        <li role="option" data-preset="yesterday">昨天</li>
        <li role="option" data-preset="7d">近 7 天</li>
        <li role="option" data-preset="30d">近 30 天</li>
        <li role="option" data-preset="thisMonth">本月</li>
        <li role="option" data-preset="lastMonth">上月</li>
        <li role="option" data-preset="all">全部</li>
        <li role="option" data-preset="custom">自定义</li>
      </ul>

      <div class="range-cal" hidden>
        <div class="cal-head">
          <button class="cal-nav" data-nav="-1" aria-label="上个月">
            <svg viewBox="0 0 12 12"><path d="M7.5 2.5 4 6l3.5 3.5" fill="none"
              stroke="currentColor" stroke-width="1.6" stroke-linecap="round"
              stroke-linejoin="round"/></svg>
          </button>
          <div class="cal-months"></div>
          <button class="cal-nav" data-nav="1" aria-label="下个月">
            <svg viewBox="0 0 12 12"><path d="M4.5 2.5 8 6l-3.5 3.5" fill="none"
              stroke="currentColor" stroke-width="1.6" stroke-linecap="round"
              stroke-linejoin="round"/></svg>
          </button>
        </div>
        <div class="cal-grids"></div>
        <div class="cal-foot">
          <span class="cal-picked"></span>
          <button class="btn primary cal-ok" disabled>确定</button>
        </div>
      </div>
    </div>`;

  const trigger = mount.querySelector('.range-trigger');
  const valueEl = mount.querySelector('.range-value');
  const pop = mount.querySelector('.range-pop');
  const menu = mount.querySelector('.range-menu');
  const cal = mount.querySelector('.range-cal');
  const monthsEl = mount.querySelector('.cal-months');
  const gridsEl = mount.querySelector('.cal-grids');
  const pickedEl = mount.querySelector('.cal-picked');
  const okEl = mount.querySelector('.cal-ok');

  const picker = {
    preset: initialPreset,
    open: false,
    // Calendar state
    viewYear: 0,      // left-hand month
    viewMonth: 0,     // 0-11
    from: null,       // Date or null
    to: null,
    earliest: null,   // oldest day with data, from loadEarliest()
    earliestLoaded: false,
  };

  function rangeText() {
    if (picker.preset === 'custom' && picker.from && picker.to) {
      return `${fmtCN(picker.from).slice(5)} ~ ${fmtCN(picker.to).slice(5)}`;
    }
    return PRESET_LABEL[picker.preset] || picker.preset;
  }

  function syncValue() {
    valueEl.textContent = rangeText();
  }

  function renderCalendar() {
    const weekdays = ['日', '一', '二', '三', '四', '五', '六'];
    const today = startOfDay(new Date());

    const months = [
      new Date(picker.viewYear, picker.viewMonth, 1),
      new Date(picker.viewYear, picker.viewMonth + 1, 1),
    ];

    monthsEl.innerHTML = months
      .map((m) => `<span>${m.getFullYear()}年${m.getMonth() + 1}月</span>`)
      .join('');

    const selStart = picker.from ? startOfDay(picker.from) : null;
    const selEnd = picker.to ? startOfDay(picker.to) : null;

    gridsEl.innerHTML = months
      .map((first) => {
        const firstWeekday = first.getDay();
        const daysInMonth = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();

        const cells = [];
        for (let i = 0; i < firstWeekday; i++) {
          cells.push('<span class="cal-day pad"></span>');
        }
        for (let day = 1; day <= daysInMonth; day++) {
          const cur = new Date(first.getFullYear(), first.getMonth(), day);
          const key = fmtCN(cur);
          const classes = ['cal-day'];

          const isStart = selStart && cur.getTime() === selStart.getTime();
          const isEnd = selEnd && cur.getTime() === selEnd.getTime();
          const within = selStart && selEnd && cur > selStart && cur < selEnd;
          if (isStart || isEnd) classes.push('endpoint');
          if (within) classes.push('in-range');
          if (isStart && !isEnd) classes.push('edge-start');
          if (isEnd && !isStart) classes.push('edge-end');
          if (isStart && isEnd) classes.push('solo');
          if (cur.getTime() > today.getTime()) classes.push('disabled');

          cells.push(
            `<span class="${classes.join(' ')}" data-date="${key}"><span class="num">${day}</span></span>`
          );
        }

        return `<div class="cal-month">
          <div class="cal-week">${weekdays.map((w) => `<span>${w}</span>`).join('')}</div>
          <div class="cal-days">${cells.join('')}</div>
        </div>`;
      })
      .join('');

    // Footer summary + validity of the current selection.
    if (picker.from && picker.to) {
      const span = daysBetween(fmtCN(picker.from), fmtCN(picker.to));
      pickedEl.textContent = `${fmtCN(picker.from)} ~ ${fmtCN(picker.to)}（${span} 天）`;
      okEl.disabled = span > MAX_DAYS;
      okEl.title = span > MAX_DAYS ? `超过 ${MAX_DAYS} 天上限` : '';
    } else if (picker.from) {
      pickedEl.textContent = `已选开始 ${fmtCN(picker.from)}，请再点结束日期`;
      okEl.disabled = true;
    } else {
      pickedEl.textContent = '请选择开始日期';
      okEl.disabled = true;
    }

    // Keep the trigger in step with the pending selection, so it never shows a
    // different interval than the calendar the user is looking at.
    if (picker.from && picker.to) {
      valueEl.textContent =
        `${fmtCN(picker.from).slice(5)} ~ ${fmtCN(picker.to).slice(5)}`;
    }
  }

  function openPicker(open) {
    picker.open = open;
    pop.hidden = !open;
    trigger.setAttribute('aria-expanded', String(open));
    if (open) {
      menu.querySelectorAll('li').forEach((li) => {
        li.classList.toggle('active', li.dataset.preset === picker.preset);
      });
      if (picker.preset === 'custom') renderCalendar();
    }
  }

  /** Resolve the preset to dates, fetching the 全部 anchor if needed. */
  async function resolve(name) {
    if (name === 'all' && !picker.earliestLoaded) {
      valueEl.textContent = '全部…';
      await ensureEarliest();
    }
    return presetRange(name, picker.earliest);
  }

  async function ensureEarliest() {
    picker.earliestLoaded = true;
    if (!loadEarliest) return;
    try {
      picker.earliest = (await loadEarliest()) || null;
    } catch {
      picker.earliest = null;
    }
  }

  // 每次 apply 领一个序号。`全部` 要先向上游问「最早有数据的那天」，
  // 于是它的 onChange 会晚于后点的那次触发；没有这道闸，先点「全部」再点
  // 「上月」，最终画出来的是「全部」的数据配「上月」的标签。
  let applySeq = 0;

  async function apply(name, { notify = true } = {}) {
    const seq = ++applySeq;
    picker.preset = name;
    menu.querySelectorAll('li').forEach((li) => {
      li.classList.toggle('active', li.dataset.preset === name);
    });

    if (name === 'custom') {
      cal.hidden = false;
      if (!picker.from || !picker.to) {
        const [s, e] = presetRange('30d', picker.earliest);
        picker.from = s;
        picker.to = e;
      }
      // Show the pending range rather than the bare word "自定义", so the
      // trigger always states which interval is (or will be) charted.
      picker.viewYear = picker.from.getFullYear();
      picker.viewMonth = picker.from.getMonth();
      renderCalendar();
      return;
    }

    cal.hidden = true;
    const [s, e] = await resolve(name);
    // 等待期间用户已经选了别的区间：这次的结果作废，连标签都不要改。
    if (seq !== applySeq) return;
    syncValue();
    if (!notify) return;

    const span = daysBetween(fmtCN(s), fmtCN(e));
    if (span > MAX_DAYS) {
      showToast(`该区间共 ${span} 天，超过 ${MAX_DAYS} 天上限。`, 'warn');
      return;
    }
    onChange(fmtCN(s), fmtCN(e), { preset: name });
  }

  trigger.addEventListener('click', (e) => {
    e.stopPropagation();
    openPicker(!picker.open);
  });

  menu.addEventListener('click', (e) => {
    const li = e.target.closest('li');
    if (!li) return;
    const name = li.dataset.preset;
    apply(name);
    // Presets apply immediately and close; 自定义 keeps the panel open.
    if (name !== 'custom') openPicker(false);
  });

  mount.querySelectorAll('.cal-nav').forEach((btn) => {
    btn.addEventListener('click', () => {
      const m = picker.viewMonth + Number(btn.dataset.nav);
      picker.viewYear += Math.floor(m / 12);
      picker.viewMonth = ((m % 12) + 12) % 12;
      renderCalendar();
    });
  });

  gridsEl.addEventListener('click', (ev) => {
    const cell = ev.target.closest && ev.target.closest('.cal-day');
    if (!cell || cell.classList.contains('pad') || cell.classList.contains('disabled')) return;

    const d = new Date(`${cell.dataset.date}T00:00:00`);
    if (!picker.from || (picker.from && picker.to)) {
      // Start a fresh selection.
      picker.from = d;
      picker.to = null;
    } else if (d < picker.from) {
      picker.to = picker.from;
      picker.from = d;
    } else {
      picker.to = d;
    }

    // renderCalendar() replaces the grid's innerHTML, which detaches the node we
    // just clicked. If the event kept bubbling, the document-level "clicked
    // outside" handler would test a detached node, `mount.contains()` would
    // return false, and the popover would close mid-selection.
    ev.stopPropagation();
    renderCalendar();
  });

  okEl.addEventListener('click', () => {
    if (!picker.from || !picker.to) return;
    const span = daysBetween(fmtCN(picker.from), fmtCN(picker.to));
    if (span > MAX_DAYS) return;
    syncValue();
    openPicker(false);
    onChange(fmtCN(picker.from), fmtCN(picker.to), { preset: 'custom' });
  });

  // Click outside / Esc closes the popover. `composedPath()` is captured at
  // dispatch time, so it still contains the real ancestors even if a handler
  // re-rendered (and detached) the clicked node along the way.
  document.addEventListener('click', (e) => {
    if (!picker.open) return;
    const path = typeof e.composedPath === 'function' ? e.composedPath() : [];
    const inside = path.length ? path.includes(mount) : mount.contains(e.target);
    if (!inside) openPicker(false);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && picker.open) openPicker(false);
  });

  syncValue();

  return {
    /** Programmatic initialisation: sets the label without firing onChange. */
    init: (name) => apply(name, { notify: false }),
    /** Apply a preset and notify, used when re-reading after a claim. */
    select: (name) => apply(name),
    get preset() {
      return picker.preset;
    },
    get range() {
      const [s, e] = presetRange(picker.preset, picker.earliest);
      return [fmtCN(s), fmtCN(e)];
    },
    /** Give the 全部 preset a real anchor (WorkBuddy learns it from /api/coverage). */
    setEarliest(days) {
      picker.earliest = days || null;
      picker.earliestLoaded = Boolean(days);
    },
  };
}

