/** 平台和账号共用同一个可拖动的选中胶囊。 */
function segments(container) {
  return Array.from(container.querySelectorAll('.tab[data-tab], .tab[data-id]'));
}

function place(thumb, left, width) {
  thumb.style.width = width + 'px';
  thumb.style.transform = 'translateX(' + left + 'px)';
}

export function positionThumb(container, animate = true) {
  if (!container || container.classList.contains('dragging')) return;
  const active = container.querySelector('.tab[aria-selected="true"]');
  if (!active || !active.offsetWidth) return;
  let thumb = container.querySelector('.tab-thumb');
  if (!thumb) {
    thumb = document.createElement('span');
    thumb.className = 'tab-thumb';
    thumb.setAttribute('aria-hidden', 'true');
    container.appendChild(thumb);
  }
  thumb.style.transition = animate ? '' : 'none';
  place(thumb, active.offsetLeft, active.offsetWidth);
}

// 在两个按钮中心之间插值，拖过长短不同的标签时保持两端连续。
function follow(thumb, items, x) {
  const center = (b) => b.offsetLeft + b.offsetWidth / 2;
  let prev = items[0];
  for (const next of items.slice(1)) {
    if (x <= center(next)) {
      const t = Math.max(0, (x - center(prev)) / (center(next) - center(prev)));
      place(thumb, prev.offsetLeft + t * (next.offsetLeft - prev.offsetLeft),
        prev.offsetWidth + t * (next.offsetWidth - prev.offsetWidth));
      return t < 0.5 ? prev : next;
    }
    prev = next;
  }
  place(thumb, prev.offsetLeft, prev.offsetWidth);
  return prev;
}

export function enableDrag(container, onSelect) {
  if (!container || container.dataset.dragBound) return;
  container.dataset.dragBound = '1';
  let drag = null;

  container.addEventListener('pointerdown', (ev) => {
    if (drag || !ev.isPrimary || ev.button !== 0) return;
    if (!ev.target.closest('.tab[aria-selected="true"]')) return;
    const thumb = container.querySelector('.tab-thumb');
    if (!thumb) return;
    const rect = thumb.getBoundingClientRect();
    drag = {
      id: ev.pointerId, start: ev.clientX, thumb,
      offset: ev.clientX - rect.left - rect.width / 2,
    };
    container.setPointerCapture(ev.pointerId);
    container.classList.add('pressed');
  });

  container.addEventListener('pointermove', (ev) => {
    if (!drag || drag.id !== ev.pointerId) return;
    if (!drag.target && Math.abs(ev.clientX - drag.start) <= 3) return;
    const items = segments(container);
    if (!items.length || !drag.thumb.isConnected) return;
    container.classList.add('dragging');
    const x = ev.clientX - container.getBoundingClientRect().left - drag.offset;
    const target = follow(drag.thumb, items, x);
    if (target !== drag.target) {
      drag.target?.classList.remove('preview');
      target.classList.add('preview');
      drag.target = target;
    }
  });

  function finish(ev) {
    if (!drag || drag.id !== ev.pointerId) return;
    const { target } = drag;
    drag = null;
    container.classList.remove('pressed', 'dragging');
    target?.classList.remove('preview');
    if (ev.type === 'pointerup' && target && container.contains(target)) {
      onSelect(target.dataset.id || target.dataset.tab);
    }
    positionThumb(container);
  }
  container.addEventListener('pointerup', finish);
  container.addEventListener('pointercancel', finish);
  container.addEventListener('lostpointercapture', finish);

  if (typeof ResizeObserver !== 'undefined') {
    new ResizeObserver(() => positionThumb(container, false)).observe(container);
  }
}
