/**
 * 积分包表格 —— 各上游共用的一套渲染。
 *
 * 三个面板（WorkBuddy / Trae CN / MiniMax Code）画的都是同一件事：一堆各自
 * 到期、各自扣减的积分批次。它们原先各写一份行渲染，于是慢慢漂移成三种表格：
 * 列数不同（7 / 8 / 8）、表头叫法不同（积分包 / 批次）、时间精度不同（日期 /
 * 日期+时间）、折叠区的说法也不同（已用完 / 已过期 vs 已用完）。
 *
 * 这里只留一份，两个面板都调它。差异如果哪天真需要，应该加参数，而不是再抄
 * 一份回去。
 */

import { escapeHtml, fmtNum, daysUntil } from './format.js';

/** 列数：积分包 / 剩余 / 总量 / 占比 / 已用 / 入账时间 / 到期时间 / 剩余天数。 */
export const PACK_COLUMNS = 8;

/** 上游名字带一个冗余的产品前缀，表里不需要。 */
export function shortName(name) {
  return String(name || '').replace(/^CodeBuddy\s*/, '') || name;
}

/**
 * 一行一个批次。
 *
 * 不做同名合并：每个批次有自己的到期日，合并之后只能显示最早的那个，把
 * "马上要过期的 57 分" 说成 "马上要过期的 2857 分"。
 */
export function packRow(p) {
  const total = p.total == null ? 0 : Number(p.total);
  const remain = p.remain == null ? 0 : Number(p.remain);
  const used = p.used == null ? Math.max(0, total - remain) : Number(p.used);
  const pct = total > 0 ? Math.min(100, (remain / total) * 100) : 0;
  const cls = remain <= 0 && total > 0 ? 'out' : pct < 20 ? 'low' : '';
  const days = p.days == null ? daysUntil(p.expireAt) : p.days;
  const daysCls = days == null ? '' : days < 0 ? 'out' : days <= 7 ? 'low' : '';

  return `
    <tr>
      <td class="pack-name" title="${escapeHtml(p.name || '')}">${escapeHtml(shortName(p.name))}</td>
      <td class="num strong">${p.remain == null ? '—' : fmtNum(remain)}</td>
      <td class="num muted">${p.total == null ? '—' : fmtNum(total)}</td>
      <td class="share">
        <div class="mini-track"><div class="mini-fill ${cls}" style="width:${pct}%"></div></div><span class="mini-pct">${pct.toFixed(0)}%</span>
      </td>
      <td class="num muted">${fmtNum(used)}</td>
      <td class="muted nowrap">${p.grantedAt ? p.grantedAt.slice(0, 16) : '—'}</td>
      <td class="muted nowrap">${p.expireAt ? p.expireAt.slice(0, 16) : '长期有效'}</td>
      <td class="num days ${daysCls}">${days == null ? '—' : days < 0 ? '已过期' : days}</td>
    </tr>`;
}

/**
 * 把批次分成"还能用的"和"已经用完的"。
 *
 * 主表只列还有剩余的；用完的那些留在折叠区里，因为它们的到期日仍然是账本
 * 的一部分，只是没有积分会再丢。
 */
export function splitPacks(items) {
  const all = Array.isArray(items) ? items : [];
  const byExpiry = (a, b) => (a.expireAt || '9999').localeCompare(b.expireAt || '9999');
  const sorted = [...all].sort(byExpiry);
  return {
    all: sorted,
    live: sorted.filter((p) => p.remain == null || Number(p.remain) > 0),
    dead: sorted.filter((p) => p.remain != null && Number(p.remain) <= 0),
  };
}

/** 表头右侧那句话：多少个可用、多少天内到期多少。各上游同一套措辞。 */
export function packsNote({ all, live }) {
  const alive = live.filter((p) => p.expireAt);
  const soonest = alive
    .map((p) => p.expireAt)
    .sort((a, b) => a.localeCompare(b))[0];
  const soon = (() => {
    const within7 = live.reduce((sum, p) => {
      const days = p.days == null ? daysUntil(p.expireAt) : p.days;
      return days != null && days >= 0 && days <= 7 ? sum + Number(p.remain || 0) : sum;
    }, 0);
    if (within7 > 0) return ` · 7 天内到期 ${fmtNum(within7)}`;
    return soonest ? ` · 最近到期 ${soonest.slice(0, 10)}` : '';
  })();
  return `${live.length} 个可用 / 共 ${all.length} 个${soon}`;
}

/** 折叠区的标题。 */
export function packsSummary(count) {
  return `已用完 / 已过期（${count} 个）`;
}

/** 主表为空时的说明，两种空因分开说。 */
export function packsEmpty(hasBalance) {
  return hasBalance ? '没有可用的积分包' : '余额不可用';
}

export const PACKS_ALL_DEAD = '所有积分包均已用完';
