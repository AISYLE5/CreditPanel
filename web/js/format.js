/**
 * 格式化与页面级反馈：数字、日期、颜色、转义、toast、alert、忙碌态。
 *
 * 这里几乎没有状态，除了"当前是不是在忙"的引用计数——刷新按钮只有一个，
 * 而几个加载可能重叠，布尔量会让先完成的那次把状态清掉。
 */

export const $ = (id) => document.getElementById(id);

/** Inclusive day count between two YYYY-MM-DD strings. */

export function daysBetween(a, b) {
  return Math.round((new Date(b) - new Date(a)) / 86400000) + 1;
}


export function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])
  );
}

/**
 * The page-level alert, used for WorkBuddy's transport problems.
 *
 * The account panels have their own alert slots (mm-alert / trae-alert) so a
 * broken MiniMax token cannot paint over a healthy WorkBuddy dashboard.
 */

export function showAlert(msg) {
  const el = $('alert');
  if (!el) return;
  if (!msg) {
    el.hidden = true;
    return;
  }
  el.textContent = msg;
  el.hidden = false;
}


export function fmtNum(v, digits = 2) {
  const n = Number(v) || 0;
  return n.toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}


export function fmtInt(v) {
  return (Number(v) || 0).toLocaleString('zh-CN');
}


let toastTimer;

export function showToast(msg, kind = '') {
  const el = $('toast');
  if (!msg) {
    el.hidden = true;
    return;
  }
  el.textContent = msg;
  el.className = `toast show ${kind}`.trim();
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.classList.remove('show');
    // Wait out the fade before removing it from the a11y tree.
    setTimeout(() => {
      if (!el.classList.contains('show')) el.hidden = true;
    }, 250);
  }, 4200);
}

/**
 * Loading feedback for the 刷新 button: a label swap.
 *
 * Reference-counted, because several loads can overlap. A plain boolean would
 * let whichever finishes first clear the state while the others are still in
 * flight, which is exactly the "no feedback" this is meant to fix.
 *
 * The visual state is DELAYED by BUSY_DELAY_MS. A cached range switch answers
 * in 6-13ms (measured), so without the delay the label would flip to 刷新中…
 * and back inside a single frame - a flicker rather than feedback. With it,
 * anything faster than the delay shows nothing at all, and only genuinely slow
 * work (a forced refresh takes ~1s) puts the busy label on screen.
 *
 * The button stays ENABLED on purpose. Disabling it made the click feel dead:
 * a disabled button also stops firing hover, so the whole control went inert
 * for the duration with nothing on screen to explain why.
 */

const BUSY_DELAY_MS = 150;

let busyCount = 0;

let busyTimer;


function paintBusy(on) {
  const b = $('refresh');
  if (!b) return;
  b.classList.toggle('busy', on);
  b.setAttribute('aria-busy', String(on));
  $('refresh-label').textContent = on ? '刷新中…' : '刷新';
}


export function setBusy(busy) {
  busyCount = Math.max(0, busyCount + (busy ? 1 : -1));
  clearTimeout(busyTimer);
  if (busyCount > 0) {
    // Already showing? Keep showing; otherwise wait out the delay.
    if (!$('refresh').classList.contains('busy')) {
      busyTimer = setTimeout(() => {
        if (busyCount > 0) paintBusy(true);
      }, BUSY_DELAY_MS);
    }
  } else {
    paintBusy(false);
  }
}


export function stampNow() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `更新于 ${p(d.getMonth() + 1)}/${p(d.getDate())}_` +
    `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/* ---------------- dates ---------------- */


export function startOfDay(d) {
  const x = new Date(d);
  x.setHours(0, 0, 0, 0);
  return x;
}


export function addDays(d, n) {
  const x = new Date(d);
  x.setDate(x.getDate() + n);
  return x;
}


export function fmtCN(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}


export function daysUntil(ts) {
  if (!ts) return null;
  const t = new Date(String(ts).replace(' ', 'T'));
  if (isNaN(t)) return null;
  return Math.ceil((t - new Date()) / 86400000);
}

/**
 * Granularity is derived, never chosen.
 *
 * DeepSeek's usage page charts a single day by the hour and anything longer by
 * the day; it has no manual grain switch. We follow the same rule: one calendar
 * day -> hourly buckets, otherwise daily. (A 32-day hourly chart would be 768
 * bars, which is why the rule exists.)
 */

export function grainFor(startStr, endStr) {
  return startStr === endStr ? 'hour' : 'day';
}

/* ---------------- model palette ---------------- */

// Assigned by model rank so a model keeps the same colour across range
// changes, and the bar segments stay in sync with the tooltip swatches.

export const PALETTE = [
  '#4d6bfe', '#8b5cf6', '#06b6d4', '#f59e0b', '#10b981',
  '#ef4444', '#ec4899', '#84cc16', '#6366f1', '#14b8a6',
  '#f97316', '#a855f7',
];


export function colorFor(rank) {
  if (rank < 0) return '#9aa1ad';
  return PALETTE[rank % PALETTE.length];
}

/**
 * Compact token counts: 20,995,855 reads as "21.0M".
 *
 * Token series are three orders of magnitude larger than credit series, so the
 * shared axis formatter would either overflow the gutter or print noise.
 */

export function fmtTokens(v) {
  const n = Number(v) || 0;
  const trim = (x) => x.replace(/\.0+$/, '').replace(/(\.\d*[1-9])0+$/, '$1');
  if (n >= 1e9) return `${trim((n / 1e9).toFixed(2))}B`;
  if (n >= 1e6) return `${trim((n / 1e6).toFixed(2))}M`;
  if (n >= 1e3) return `${trim((n / 1e3).toFixed(1))}K`;
  return String(Math.round(n));
}


export function niceCeil(v) {
  const exp = Math.floor(Math.log10(v));
  const base = Math.pow(10, exp);
  const frac = v / base;
  const nice = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 5 ? 5 : 10;
  return nice * base;
}

