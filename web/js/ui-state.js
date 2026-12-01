/**
 * 跨面板共享的两件小事：当前标签页、以及"时间戳该刷新了"的通知。
 *
 * 单独成文件是为了打断循环依赖：WorkBuddy 面板要问"我现在是可见标签吗"，
 * 标签页又要问"WorkBuddy 的时间戳是什么"。两个模块互相 import 会让其中
 * 一方在初始化时拿到 undefined——浏览器不会报错，只会在某次点击后突然失效。
 */

let active = 'wb';
const stampListeners = new Set();

/** 当前可见的标签页 id。 */
export function currentTab() {
  return active;
}

/** 由 tabs.js 在切换时调用。 */
export function setCurrentTab(tab) {
  active = tab;
}

/** 订阅"重新渲染页头时间戳"。 */
export function onStampRefresh(fn) {
  stampListeners.add(fn);
  return () => stampListeners.delete(fn);
}

/** 通知所有订阅者：时间戳变了。 */
export function requestStampRefresh() {
  for (const fn of stampListeners) fn();
}
