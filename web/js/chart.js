/**
 * 堆叠柱状图 —— 一个工厂，三个实例。
 *
 * 三个面板共用同一套绘制代码，所以 MiniMax 与 Trae 的图与 WorkBuddy 逐像素
 * 一致，而不是三个各写一遍的近似品。
 *
 * 数据形状就是契约：`{days: [{ts, credit, requests, breakdown}], modelOrder}`。
 * 账号面板把各自的批次/用量归一化成这个形状，所以这里不需要知道画的是哪个上游。
 */

import { $, fmtNum, niceCeil, colorFor, escapeHtml, fmtInt } from './format.js';

export function createChart({ svgId, wrapId, emptyId, tipId, countLabel, formatValue }) {
  const svg = $(svgId);
  const wrapEl = $(wrapId);
  const empty = $(emptyId);
  const tip = $(tipId);
  // One number formatter for the axis, the tooltip total and its rows: a chart
  // whose axis says "2.00M" while its tooltip says "2,099,855.00" is telling
  // two stories about the same bar.
  const fmtValue = formatValue || ((v) => fmtNum(v));

  const state = { days: [], order: [] };
  // Delegated listeners attach once; the DOM is only rebuilt when the hovered
  // bucket actually changes, and positioning uses a transform (no layout
  // thrash). Rewriting innerHTML on every mousemove made the tooltip visibly
  // rebuild while the cursor moved within a single bar.
  const tooltip = { key: null };

  const hide = () => {
    if (tooltip.key === null) return;
    tooltip.key = null;
    tip.classList.remove('show');
  };

  function render() {
    const days = state.days;
    const order = state.order;
    const hasData = days.some((d) => d.credit > 0);

    empty.hidden = hasData;
    empty.style.display = hasData ? 'none' : 'grid';
    if (!hasData) {
      svg.innerHTML = '';
      hide();
      return;
    }

    // Measure from the wrapping element: the SVG itself is sized by the viewBox
    // we are about to set, so clientWidth can lag a layout pass behind (which
    // squashed the chart into a corner right after a grain switch).
    const W = Math.max(320, Math.round(wrapEl.clientWidth || svg.clientWidth || 900));
    const H = 300;
    const pad = { top: 16, right: 14, bottom: 34, left: 56 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const max = Math.max(...days.map((d) => d.credit), 0.0001);
    const niceMax = niceCeil(max);
    const n = days.length;
    const slot = plotW / n;
    const barW = Math.max(3, Math.min(46, slot * 0.68));

    const parts = [];

    for (let i = 0; i <= 4; i++) {
      const val = (niceMax / 4) * i;
      const y = pad.top + plotH - (val / niceMax) * plotH;
      parts.push(`<line class="gridline" x1="${pad.left}" y1="${y}" x2="${W - pad.right}" y2="${y}"/>`);
      parts.push(
        `<text class="axis-text" x="${pad.left - 9}" y="${y + 3.5}" text-anchor="end">${fmtValue(val, val < 10 ? 1 : 0)}</text>`
      );
    }

    // Each bar is one bucket's credits, split into segments by model.
    days.forEach((d, i) => {
      const key = d.ts;
      const x = pad.left + i * slot + (slot - barW) / 2;
      const breakdown = d.breakdown || [];
      let cursor = pad.top + plotH;
      const segs = [];

      // Empty buckets still need a hover target, hence a full-height
      // transparent hit area behind the visible segments.
      segs.push(
        `<rect class="bar-hit" x="${x}" y="${pad.top}" width="${barW}" ` +
          `height="${plotH}" fill="transparent" data-ts="${escapeHtml(key)}" />`
      );

      for (const seg of breakdown) {
        if (!seg.credit || seg.credit <= 0) continue;
        const h = (seg.credit / niceMax) * plotH;
        cursor -= h;
        segs.push(
          `<rect x="${x}" y="${cursor}" width="${barW}" height="${Math.max(h, 0.6)}" ` +
            `fill="${colorFor(order.indexOf(seg.model))}" ` +
            `data-model="${escapeHtml(seg.model)}" data-ts="${escapeHtml(key)}" />`
        );
      }

      parts.push(`<g class="bar-shape">${segs.join('')}</g>`);
    });

    // Axis labels: thin them so they never collide at either grain. Hourly
    // buckets are far denser, so we label only a handful of them.
    const hourly = (days[0].ts || '').length > 10;
    const maxLabels = hourly ? 8 : 10;
    const labelStep = Math.max(1, Math.ceil(n / maxLabels));
    days.forEach((d, i) => {
      const key = d.ts;
      const isLast = i === n - 1;
      if (i % labelStep !== 0 && !isLast) return;
      // Drop a label that would sit too close to the final one.
      if (!isLast && n - 1 - i < labelStep * 0.7) return;
      const x = pad.left + i * slot + slot / 2;
      const text = hourly ? key.slice(5, 16).replace(' ', '\n') : key.slice(5);
      parts.push(
        `<text class="axis-text" x="${x}" y="${H - 12}" text-anchor="middle">${text}</text>`
      );
    });

    parts.push(
      `<line class="gridline" x1="${pad.left}" y1="${pad.top + plotH}" x2="${W - pad.right}" y2="${pad.top + plotH}"/>`
    );

    svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
    svg.innerHTML = parts.join('');
    // A re-render invalidates any open tooltip.
    hide();
  }

  /**
   * Map a pointer position to the nearest bucket key.
   *
   * Bars occupy only part of each slot, so pointing between two bars still
   * resolves to a bucket - which is what keeps the tooltip steady instead of
   * flashing on and off as the cursor crosses the gaps.
   */
  function nearestBucketKey(ev) {
    const series = state.days;
    if (!series || !series.length) return null;

    const rect = svg.getBoundingClientRect();
    const padLeft = 56;
    const padRight = 14;
    const plotW = rect.width - padLeft - padRight;
    if (plotW <= 0) return null;

    const x = ev.clientX - rect.left - padLeft;
    if (x < -padLeft * 0.5 || x > plotW + padRight) return null;

    const slot = plotW / series.length;
    let i = Math.floor(x / slot);
    i = Math.max(0, Math.min(series.length - 1, i));
    return series[i].ts;
  }

  function tooltipHtml(bucket) {
    const rows = (bucket.breakdown || []).filter((s) => s.credit > 0);
    const rankOf = (m) => state.order.indexOf(m);
    const total = bucket.credit > 0 ? bucket.credit : rows.reduce((s, r) => s + r.credit, 0);
    // Hourly keys are "YYYY-MM-DD HH:00"; daily keys are "YYYY-MM-DD".
    const label = bucket.ts.length > 10
      ? `${bucket.ts.slice(5, 10)} ${bucket.ts.slice(11, 16)}`
      : bucket.ts;

    const body = rows.length
      ? rows
          .map((s) => {
            const pct = total > 0 ? (s.credit / total) * 100 : 0;
            return `<div class="tip-row">
              <span class="tip-dot" style="background:${colorFor(rankOf(s.model))}"></span>
              <span class="tip-name">${escapeHtml(s.model)}</span>
              <span class="tip-val">${fmtValue(s.credit)}</span>
              <span class="tip-pct">${pct.toFixed(1)}%</span>
            </div>`;
          })
          .join('')
      : '<div class="tip-none">该时段无用量</div>';

    // Label left / value right, matching DeepSeek's tooltip row layout.
    return `
      <div class="tip-date">${escapeHtml(label)}</div>
      <div class="tip-meta">
        <span>合计</span><b>${fmtValue(bucket.credit)}</b>
      </div>
      <div class="tip-meta">
        <span>${escapeHtml(countLabel)}</span><b>${fmtInt(bucket.requests)}</b>
      </div>
      <div class="tip-rows">${body}</div>`;
  }

  svg.addEventListener('mousemove', (ev) => {
    const el = ev.target;
    const key = el && el.getAttribute ? el.getAttribute('data-ts') : null;

    // The <svg> itself (and the axis text) carry no data-ts. Rather than
    // hiding — which made the tooltip blink as the cursor crossed the 1px
    // seams between bars — resolve the nearest bar from the pointer's x.
    const resolved = key || nearestBucketKey(ev);
    if (!resolved) return hide();

    const bucket = state.days.find((d) => d.ts === resolved);
    if (!bucket) return hide();

    // Only touch the DOM when the hovered bucket actually changes.
    if (tooltip.key !== resolved) {
      tooltip.key = resolved;
      tip.innerHTML = tooltipHtml(bucket);
      tip.hidden = false;
      void tip.offsetWidth;
      tip.classList.add('show');
    }

    const wrapRect = wrapEl.getBoundingClientRect();
    const x = ev.clientX - wrapRect.left;
    const y = ev.clientY - wrapRect.top;
    const tw = tip.offsetWidth;
    const th = tip.offsetHeight;

    const GAP = 14;
    let left = x + GAP;
    if (left + tw > wrapRect.width) left = x - tw - GAP;
    left = Math.max(4, Math.min(left, wrapRect.width - tw - 4));

    let top = y + GAP;
    if (top + th > wrapRect.height) top = y - th - GAP;
    top = Math.max(4, top);

    tip.style.transform = `translate(${left}px, ${top}px)`;
  });

  svg.addEventListener('mouseleave', hide);

  return {
    /** Swap in a new series. `payload` is {days, modelOrder}. */
    setData(payload) {
      state.days = payload.days || [];
      state.order = payload.modelOrder || [];
      render();
    },
    /** Redraw at the current width (used by the window resize handler). */
    redraw() {
      if (state.days.length) render();
    },
  };
}

