/**
 * 把两种来源的数据归一化成图表契约 `{days, modelOrder}`。
 *
 * - `grantsSeries`：把**批次台账**按入账日期分桶（Trae 走这条，它没有按天消耗接口）
 * - `usageSeries`：把**按天用量**分桶（MiniMax 走这条，它是唯一能画出真实消耗的）
 *
 * 两者都按区间走一遍，把没有数据的桶补成真实的 0：图表需要连续轴，而
 * "没有这一行"和"这天是 0"在图上必须长得一样。
 */

import { grainFor } from './format.js';

export function grantsSeries(items, startStr, endStr, grain) {
  const hourly = grain === 'hour';
  const byKey = new Map();
  const byModel = new Map();

  for (const lot of items) {
    // Grants without a date cannot be placed on a timeline; they are still in
    // the table, which does not depend on `grantedAt`.
    if (!lot.grantedAt) continue;
    const ts = lot.grantedAt;               // "YYYY-MM-DD HH:MM"
    const day = ts.slice(0, 10);
    if (day < startStr || day > endStr) continue;

    const key = hourly ? `${day} ${ts.slice(11, 13)}:00` : day;
    const credit = Number(lot.total) || 0;
    const model = lot.name || '其他';

    const bucket = byKey.get(key) || { ts: key, credit: 0, requests: 0, models: new Map() };
    bucket.credit += credit;
    bucket.requests += 1;
    bucket.models.set(model, (bucket.models.get(model) || 0) + credit);
    byKey.set(key, bucket);

    byModel.set(model, (byModel.get(model) || 0) + credit);
  }

  // Rank groups by total so the biggest contributor sits at the bottom of every
  // bar and keeps a stable colour, exactly as the model ranking does.
  const order = [...byModel.entries()].sort((a, b) => b[1] - a[1]).map(([m]) => m);

  // Walk the range so empty buckets are present as real zeros - the chart needs
  // a continuous axis.
  const days = [];
  const start = new Date(`${startStr}T00:00:00`);
  const end = new Date(`${endStr}T00:00:00`);
  const stepMs = hourly ? 3600000 : 86400000;
  const fmt = (d) => {
    const p = (n) => String(n).padStart(2, '0');
    const base = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
    return hourly ? `${base} ${p(d.getHours())}:00` : base;
  };
  // `end` is midnight, so an hourly walk has to reach the last hour of the day.
  const stop = hourly ? new Date(end.getTime() + 23 * 3600000) : end;

  for (let t = start.getTime(); t <= stop.getTime(); t += stepMs) {
    const key = fmt(new Date(t));
    const bucket = byKey.get(key);
    days.push({
      ts: key,
      credit: bucket ? Number(bucket.credit.toFixed(4)) : 0,
      requests: bucket ? bucket.requests : 0,
      breakdown: order.map((model) => ({
        model,
        credit: bucket ? Number((bucket.models.get(model) || 0).toFixed(4)) : 0,
      })),
    });
  }

  const totalCredit = [...byKey.values()].reduce((sum, b) => sum + b.credit, 0);
  const totalRequests = [...byKey.values()].reduce((sum, b) => sum + b.requests, 0);
  return {
    start: startStr,
    end: endStr,
    grain,
    days,
    modelOrder: order,
    totalCredit: Number(totalCredit.toFixed(4)),
    totalRequests,
  };
}

/**
 * Bucket MiniMax's per-day token usage into the chart's {days, modelOrder}.
 *
 * This is the consumption series - the counterpart to `grantsSeries`, which
 * charts what was CREDITED. MiniMax is the one account whose upstream answers
 * "what did I spend on day X" (see `_daily_usage`); Trae has no such route, so
 * its panel keeps the credit series and says so.
 *
 * The upstream only reports days that saw usage, so the range is walked here to
 * produce real zeros - the chart needs a continuous axis, and "no row" and
 * "zero tokens" must look the same on it.
 *
 * There is no hourly grain: the upstream aggregates by day and cannot be
 * narrowed further, so a single-day range still draws that one day.
 */

export function usageSeries(usage, startStr, endStr) {
  const order = [];
  const totals = new Map();
  const byDay = new Map();

  for (const day of usage || []) {
    if (!day || !day.date || day.date < startStr || day.date > endStr) continue;
    const bucket = byDay.get(day.date) || { tokens: 0, models: new Map(), count: 0 };
    for (const m of day.models || []) {
      const tokens = Number(m.tokens) || 0;
      if (tokens <= 0) continue;
      bucket.tokens += tokens;
      bucket.models.set(m.model, (bucket.models.get(m.model) || 0) + tokens);
      // The tooltip's second row is "how many models ran that day", which is
      // what the stacked segments below it are.
      bucket.count += 1;
      totals.set(m.model, (totals.get(m.model) || 0) + tokens);
    }
    byDay.set(day.date, bucket);
  }

  // Biggest contributor at the bottom of every bar, with a stable colour - the
  // same ranking rule the grant series and WorkBuddy's model order use.
  const ranked = [...totals.entries()].sort((a, b) => b[1] - a[1]).map(([m]) => m);

  const days = [];
  const start = new Date(`${startStr}T00:00:00`);
  const end = new Date(`${endStr}T00:00:00`);
  const pad = (n) => String(n).padStart(2, '0');
  for (let t = start.getTime(); t <= end.getTime(); t += 86400000) {
    const d = new Date(t);
    const key = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const bucket = byDay.get(key);
    days.push({
      ts: key,
      credit: bucket ? Number(bucket.tokens.toFixed(4)) : 0,
      requests: bucket ? bucket.count : 0,
      breakdown: ranked.map((model) => ({
        model,
        credit: bucket ? Number((bucket.models.get(model) || 0).toFixed(4)) : 0,
      })),
    });
  }

  const totalCredit = [...byDay.values()].reduce((sum, b) => sum + b.tokens, 0);
  return {
    start: startStr,
    end: endStr,
    grain: 'day',
    days,
    modelOrder: ranked,
    totalCredit: Number(totalCredit.toFixed(4)),
    totalRequests: [...byDay.values()].reduce((sum, b) => sum + b.count, 0),
  };
}

/** The oldest day any grant was issued - the 全部 preset's anchor. */

export function earliestGrantDay(items) {
  let best = null;
  for (const lot of items) {
    if (!lot.grantedAt) continue;
    const day = lot.grantedAt.slice(0, 10);
    if (!best || day < best) best = day;
  }
  return best;
}

