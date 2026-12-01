/**
 * 后端请求层。
 *
 * 账号选择是通过 `getAccount()` 注入的，而不是读一个全局变量：WorkBuddy 的
 * 每条路由都接受可选的 `account` 参数，省略就是"服务端的当前账号"。注入让
 * "这次请求算在哪个账号头上"在调用点就能看见。
 */

/**
 * 建一组请求函数。
 *
 * @param {{ getAccount: () => string | null }} options
 *   `getAccount` 返回当前选中的 WorkBuddy 账号 id；返回 null 表示不带参数。
 */
let currentAccount = null;

/** 由 main.js 在启动时绑定：账号池变化后，每条 WorkBuddy 路由都要带上它。 */
export function bindAccount(getAccount) {
  currentAccount = getAccount;
}

export function createApi() {
  function getAccount() {
    return currentAccount ? currentAccount() : null;
  }

  /** 给 WorkBuddy 的 URL 补上当前账号。 */
  function withAccount(url) {
    const id = getAccount();
    if (!id) return url;
    const sep = url.includes('?') ? '&' : '?';
    return `${url}${sep}account=${encodeURIComponent(id)}`;
  }

  async function getJSON(url) {
    const res = await fetch(url);
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || `请求失败 (HTTP ${res.status})`);
    return body;
  }

  async function postJSON(url, payload) {
    const init = { method: 'POST' };
    if (payload !== undefined) {
      init.headers = { 'Content-Type': 'application/json' };
      init.body = JSON.stringify(payload);
    }
    const res = await fetch(url, init);
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || `请求失败 (HTTP ${res.status})`);
    return body;
  }

  return { getJSON, postJSON, withAccount };
}

/** 面板模块共用的那一份。 */
export const api = createApi();
