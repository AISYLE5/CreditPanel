/**
 * 启动与全局交互：刷新按钮、窗口缩放、首屏编排。
 *
 * 这里是唯一知道"谁依赖谁"的地方：面板模块只导出函数，由这里按顺序调用。
 * 这样模块之间没有循环 import，也没有隐式的初始化顺序。
 */

import { $, setBusy, showAlert } from './format.js';
import { bindAccount } from './api.js';
import {
  wbPool, wbPicker, wbChart, loadPool, loadOverview, loadHealth, loadCheckin,
  loadWorkbuddyTab, initPool, MAX_DAYS,
} from './panels/workbuddy.js';
import { buildAccountInstances, loadAccounts, accountCharts, initAccountPanels, ACCOUNT_PROVIDERS } from './panels/account.js';
import { initTabs, paintStamp } from './tabs.js';
import { currentTab, onStampRefresh } from './ui-state.js';

// 请求层拿到的是"当前账号"这个函数，而不是一个可变全局量：每条 WorkBuddy
// 路由都要带 `account`，而账号会在用户点账号池时变。
bindAccount(() => wbPool.accountId);

/**
 * 自定义与「全部」解析成显式的 [start, end]，所以它们走不了 loadOverview(days)。
 */
function wbExplicitRange() {
  if (wbPicker.preset === 'custom') return wbPicker.range;
  if (wbPicker.preset === 'all') return wbPicker.range;
  return null;
}

// 刷新还在跑时挡住第二次点击。按钮故意保持可用（禁用会让 hover 一起消失），
// 所以这里必须是一个显式标志：否则连点两次会各清一次后端缓存，并让两个响应
// 竞态写进同一份 DOM。
let refreshing = false;

$('refresh').addEventListener('click', async () => {
  if (refreshing) return;
  refreshing = true;
  setBusy(true);
  try {
    if (currentTab() === 'wb') {
      // 账号池属于 WorkBuddy 标签页，所以跟着一起刷新：期间出现（或消失）的
      // 凭证也要在这里反映出来。
      await loadPool();
      await loadWorkbuddyTab({ force: true });
    } else {
      // 账号面板一次请求就拿到整份快照，没有需要串行的步骤。
      await loadAccounts({ force: true });
    }
  } finally {
    setBusy(false);
    refreshing = false;
  }
});

let resizeTimer;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    wbChart.redraw();
    for (const provider of ACCOUNT_PROVIDERS) {
      const chart = accountCharts[provider];
      if (chart) chart.redraw();
    }
  }, 150);
});

(async function boot() {
  try {
    // 两个账号面板的 DOM 由模板克隆出来，必须排在一切取节点之前。
    initAccountPanels();
    // 账号面板的图表/选择器/签到卡先建好：DOM 容器是静态的，没有理由让
    // 第一次切换标签页来付构造的代价。
    for (const provider of ACCOUNT_PROVIDERS) buildAccountInstances(provider);

    // 面板刷新完自己的数据后要重画页头时间戳，而它不该直接依赖 tabs 模块。
    onStampRefresh(paintStamp);
    initTabs();
    initPool();
    wbPicker.init('30d');
    // 账号池决定这一页在看谁，所以它必须落在任何 WorkBuddy 请求之前——
    // 否则首屏会先显示服务端的默认账号，然后当着用户的面换掉。
    await loadPool();
    loadHealth();
    loadCheckin();
    loadOverview(30);
    // 预热其他账号：首屏停在 WorkBuddy 时就把它们的快照取回来，
    // 等用户切过去时数据已在内存里，面板瞬间呈现，不再等 ~1s 的上游往返。
    // 与上面的 WorkBuddy 请求并行，不阻塞首屏。
    loadAccounts();
  } catch (err) {
    // 模块加载或首屏初始化失败时，说清楚原因，而不是留一张白页。
    showAlert(`面板初始化失败：${err.message}`);
    console.error(err);
  }
})();


