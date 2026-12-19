import assert from 'node:assert/strict';
import { setImmediate } from 'node:timers/promises';
import test from 'node:test';
import {
  ACCOUNTS, accountCharts, accountPickers, accountState, loadAccounts,
} from '../web/js/panels/account.js';

test('账号独立显示，刷新后忽略上一轮迟到的响应', async (t) => {
  const elements = new Map();
  globalThis.document = {
    getElementById(id) {
      if (!id) return null;
      if (!elements.has(id)) {
        elements.set(id, { classList: { toggle() {}, contains: () => false }, setAttribute() {} });
      }
      return elements.get(id);
    },
  };
  const draws = {};
  for (const [key, cfg] of Object.entries(ACCOUNTS)) {
    cfg.cards = { remain: key + '-balance' };
    accountPickers[key] = { range: ['2026-12-01', '2026-12-02'] };
    draws[key] = 0;
    accountCharts[key] = { setData() { draws[key]++; } };
  }

  const requests = new Map();
  const fetch = t.mock.method(globalThis, 'fetch', url => new Promise((resolve, reject) => {
    requests.set(url, {
      reject,
      send: remain => resolve({ ok: true, json: async () => ({ ok: true, balance: { remain } }) }),
    });
  }));
  const first = loadAccounts();
  assert.equal(loadAccounts(), first);
  assert.equal(fetch.mock.callCount(), 2);
  requests.get('/api/minimax').send(1);
  await setImmediate();
  assert.equal(accountState.providers.minimax.balance.remain, 1);
  assert.equal(accountState.loaded, false);
  assert.deepEqual(draws, { minimax: 1, trae: 0 });

  const refresh = loadAccounts({ force: true });
  assert.equal(loadAccounts(), refresh);
  requests.get('/api/minimax?refresh=true').send(2);
  requests.get('/api/trae?refresh=true').send(3);
  await refresh;
  requests.get('/api/trae').send(0);
  await first;
  assert.equal(accountState.loaded, true);
  assert.equal(accountState.providers.trae.balance.remain, 3);
  assert.deepEqual(draws, { minimax: 2, trae: 1 });

  const retry = loadAccounts({ force: true });
  requests.get('/api/minimax?refresh=true').reject(new Error('offline'));
  requests.get('/api/trae?refresh=true').send(4);
  await retry;
  assert.equal(accountState.providers.minimax, null);
  assert.equal(accountState.providers.trae.balance.remain, 4);
  assert.deepEqual(draws, { minimax: 3, trae: 2 });
});
