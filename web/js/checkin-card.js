/**
 * 每日签到按钮 —— 一个工厂，三个实例。
 *
 * 按钮只在活动进行中显示，所以用户只会看到「签到」与「已签到」两种状态；
 * 活动未开启时整个隐藏，而不是给一个点了也没用的控件。
 */

import { $, escapeHtml } from './format.js';

export function tipRow(k, v) {
  return `<div class="tip-row"><span class="tip-k">${escapeHtml(k)}</span>` +
         `<span class="tip-v">${escapeHtml(v)}</span></div>`;
}


export function createCheckinCard({ prefix, tipHtml, claim, afterClaim }) {
  const btn = $(`${prefix}-checkin`);
  const label = $(`${prefix}-checkin-label`);
  const wrap = $(`${prefix}-checkin-wrap`);
  const tip = $(`${prefix}-checkin-tip`);

  // Mirrors the button's state so a re-render cannot clobber an in-flight claim.
  let busy = false;
  // The check-in state the tooltip is currently describing. Kept outside the
  // render function so the hover handlers can re-read it without re-rendering.
  let current = null;

  function showTip(on) {
    if (!tip) return;
    if (on) {
      tip.hidden = false;
      // Force a frame so the transition runs instead of snapping open.
      requestAnimationFrame(() => tip.classList.add('show'));
    } else {
      tip.classList.remove('show');
      tip.hidden = true;
    }
  }

  function render(state) {
    if (!btn || !label || !wrap) return;

    if (!state || !state.active) {
      // No campaign, or the status call failed - either way there is nothing to
      // offer, and a dead button would be worse than no button.
      current = null;
      wrap.hidden = true;
      btn.hidden = true;
      showTip(false);
      return;
    }

    current = state;
    wrap.hidden = false;
    btn.hidden = false;
    btn.classList.toggle('claimable', !!state.claimable);
    btn.classList.toggle('done', !state.claimable);
    btn.classList.toggle('busy', busy);
    btn.disabled = busy || !state.claimable;

    // Days claimed this season - NOT a streak. Kept in the tooltip, where there
    // is room to label it precisely; the button itself stays a short verb.
    label.textContent = state.claimable ? '签到' : '已签到';

    // No `title` attribute: the styled panel replaces it. A native tooltip would
    // otherwise double up with ours on hover.
    btn.removeAttribute('title');
    tip.innerHTML = tipHtml(state);
    // A re-render while hovered must not leave a stale panel showing.
    if (wrap.matches(':hover')) showTip(true);
  }

  async function claimNow() {
    if (busy || !current || !current.claimable) return;
    busy = true;
    btn.disabled = true;
    btn.classList.add('busy');
    label.textContent = '签到中';

    try {
      const res = await claim();
      const ok = res.ok === true;
      if (ok) {
        showToast(res.message || '签到成功', 'ok');
      } else if (res.state === 'already' || res.state === 'already_claimed') {
        // Ordinary states, not faults: already taken today, or the campaign is
        // not running.
        showToast(res.message || '今天已签到，请明天再来', 'warn');
      } else {
        showToast(res.message || '签到失败', res.state === 'error' ? 'err' : 'warn');
      }
    } catch (err) {
      showToast(err.message, 'err');
    } finally {
      busy = false;
      // Re-read state and balances: the claim moved both, and the backend
      // dropped its caches on success so these are genuine refetches. Doing it
      // here (not in `try`) means a network failure still lands the button on
      // its true state instead of leaving it stuck mid-claim.
      await afterClaim();
    }
  }

  if (btn) btn.addEventListener('click', claimNow);

  // Wire the hover. Bound to the WRAPPER, not the button: the claimed state is
  // `disabled`, and a disabled button dispatches no mouse events at all, so
  // listening on the button would make the tooltip unreachable exactly when it
  // has the most to say.
  if (wrap) {
    wrap.addEventListener('mouseenter', () => {
      if (current) showTip(true);
    });
    wrap.addEventListener('mouseleave', () => showTip(false));
    // Keyboard/touch parity: focus shows it, Escape and outside taps dismiss it.
    wrap.addEventListener('focusin', () => {
      if (current) showTip(true);
    });
    wrap.addEventListener('focusout', () => showTip(false));
  }

  return { render };
}

