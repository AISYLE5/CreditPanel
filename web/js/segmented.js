/**
 * 可拖动的分段控件滑块 —— 两组胶囊（provider tab / WorkBuddy 账号）共用。
 *
 * 滑块是实色的 --panel（没有毛玻璃、没有 backdrop-filter），只做两件事：
 *   1. 选中项变化时平滑滑过去；
 *   2. 按住滑块拖到另一段，松手即切换（指针/触摸都支持）。
 * 点击某一段切换仍由各自的 click 处理，本模块只接管"拖"这一段手势。
 */

const THUMB = 'tab-thumb';

/** 容器里的分段按钮，按 DOM 顺序。 */
function segs(c) {
  return Array.from(c.querySelectorAll('.tab[data-tab], .tab[data-id]'));
}

/**
 * 把滑块移到当前选中段的位置。
 * animate=false 用于拖动/尺寸变化时即时跟手，不走过渡。
 */
export function positionThumb(c, animate = true) {
  if (!c) return;
  const items = segs(c);
  const active = items.find((b) => b.getAttribute('aria-selected') === 'true');
  let thumb = c.querySelector('.' + THUMB);
  if (!items.length || !active) {
    if (thumb) thumb.style.opacity = '0';
    return;
  }
  if (!thumb) {
    thumb = document.createElement('span');
    thumb.className = THUMB;
    thumb.setAttribute('aria-hidden', 'true');
    c.appendChild(thumb);
  }
  thumb.style.opacity = '1';
  thumb.style.transition = animate
    ? 'transform var(--ds-dur) var(--ds-ease), width var(--ds-dur) var(--ds-ease)'
    : 'none';
  thumb.style.width = active.offsetWidth + 'px';
  thumb.style.transform = 'translateX(' + active.offsetLeft + 'px)';
}

/** 把 x 限制在首尾两段的范围内（x 是滑块左边缘）。 */
function clampX(c, thumb, x) {
  const items = segs(c);
  if (!items.length) return x;
  const first = items[0];
  const last = items[items.length - 1];
  const min = first.offsetLeft;
  const max = last.offsetLeft + last.offsetWidth - (thumb ? thumb.offsetWidth : 0);
  return Math.max(min, Math.min(max, x));
}

/**
 * 绑定拖动。只在指针按在滑块上时才起拖，点别的段仍是普通 click。
 * 监听委托在容器上，所以账号胶囊 renderPool() 重建按钮后依然有效。
 */
export function enableDrag(c, onSelect) {
  if (!c || c.dataset.dragBound) return;
  c.dataset.dragBound = '1';
  let dragging = false;
  let moved = false;
  let thumb = null;
  let originX = 0;
  let grabOffset = 0; // 抓取点相对滑块左边缘的距离，拖动时保持不变

  const xOf = (ev) => ev.clientX - c.getBoundingClientRect().left;

  c.addEventListener('pointerdown', (ev) => {
    if (ev.pointerType === 'mouse' && ev.button !== 0) return;
    thumb = c.querySelector('.' + THUMB);
    if (!thumb) return;
    // 滑块在文字下面，指针按不到它本身；改为从当前选中段起拖。
    const active = segs(c).find((b) => b.getAttribute('aria-selected') === 'true');
    if (!active || !ev.target.closest('.tab') || ev.target !== active) return;
    dragging = true;
    moved = false;
    originX = xOf(ev);
    // 抓取点与滑块左边缘的相对偏移，拖动时保持不变，避免跳半格。
    // 滑块是用 transform 定位的，offsetLeft 恒为 0，必须读 transform 里
    // 的 translateX；否则从右往左拖时偏移会变成一整个容器的宽度，滑块被
    // 钳死在最左边（曾导致 MiniMax→Trae 错跳到 WorkBuddy）。
    const m = thumb.style.transform.match(/translateX\(([-\d.]+)px\)/);
    const thumbLeft = m ? parseFloat(m[1]) : 0;
    grabOffset = originX - thumbLeft;
    // 捕获到容器上（滑块在文字下面，无法捕获指针）。
    try { c.setPointerCapture(ev.pointerId); } catch { /* not capturable */ }
  });

  c.addEventListener('pointermove', (ev) => {
    if (!dragging || !thumb) return;
    const x = xOf(ev);
    if (Math.abs(x - originX) > 3) moved = true;
    thumb.style.transition = 'none';
    thumb.style.transform = 'translateX(' + clampX(c, thumb, x - grabOffset) + 'px)';
  });

  const end = (ev) => {
    if (!dragging) return;
    dragging = false;
    try { c.releasePointerCapture(ev.pointerId); } catch { /* pointer gone */ }
    if (moved && thumb) {
      const m = thumb.style.transform.match(/translateX\(([-\d.]+)px\)/);
      const center = (m ? parseFloat(m[1]) : 0) + thumb.offsetWidth / 2;
      let best = null;
      let bestD = Infinity;
      for (const b of segs(c)) {
        const d = Math.abs(b.offsetLeft + b.offsetWidth / 2 - center);
        if (d < bestD) { bestD = d; best = b; }
      }
      const id = best && (best.dataset.id || best.dataset.tab);
      if (id) onSelect(id);
    }
    positionThumb(c, true);
  };
  c.addEventListener('pointerup', end);
  c.addEventListener('pointercancel', end);

  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(() => positionThumb(c, false)).observe(c);
  }
}
