(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const endpoint = '/api/lingxi-kouling';
  const clock = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });

  const DEFAULT_SETTINGS = {
    enabled: true,
    fetch_time: '09:00:00',
    submit_time: '09:59:50',
    repeat_count: 8,
    interval: 2,
  };

  let model = { accounts: [], settings: { ...DEFAULT_SETTINGS }, campaign: {}, warning: '' };
  let selected = '';
  let loading = false;
  let pendingLoad = false;
  let pendingAccountsRefresh = false;
  let accountSignature = '';
  const posting = new Set();

  const node = (tag, className = '', text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  };

  const current = () => model.accounts.find(a => a.id === selected);
  const label = a => a
    ? (a.name && !a.phone_masked.endsWith(a.name) ? `${a.name} · ${a.phone_masked}` : a.phone_masked)
    : '请选择账号';

  const formatDate = value => {
    if (value === null || value === undefined || value === '') return '—';
    const stamp = new Date(value).getTime();
    return Number.isFinite(stamp) ? clock.format(stamp) : String(value);
  };

  const normalizeTimeHms = value => {
    const text = String(value || '').trim();
    if (/^\d{2}:\d{2}$/.test(text)) return text + ':00';
    return text;
  };

  function feedback(message, error = false) {
    const el = $('kouling-feedback');
    el.textContent = message;
    el.hidden = !message;
    el.classList.toggle('error', error);
  }

  async function api(path, payload) {
    const response = await fetch(
      endpoint + path,
      payload === undefined
        ? {}
        : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) }
    );
    const text = await response.text();
    let value;
    try {
      value = JSON.parse(text);
    } catch {
      throw new Error(
        response.ok
          ? '服务返回了异常页面，请刷新后重试。'
          : `本地服务暂未完成请求（HTTP ${response.status}），请稍后再试。`
      );
    }
    if (!response.ok) throw new Error(value?.error || '操作未完成，请稍后再试。');
    return value;
  }

  function badgeMeta(account) {
    if (!account) return { text: '未选择', cls: 'muted' };
    if (account.status !== 'active') return { text: '需登录', cls: 'warn' };
    if (account.pending) return { text: '结果待核实', cls: 'warn' };
    const code = account.observation?.code;
    if (!code) return { text: '未查询', cls: 'muted' };
    if (code === 'WON') return { text: '本期已中奖', cls: 'done' };
    if (code === 'SUCCESS') return { text: '可参与', cls: '' };
    if (account.saved_word?.word) return { text: '已保存待抢', cls: '' };
    if (code === 'HAVE_NEW' || code === 'NOT_HAVE_NEW') return { text: '暂未发布', cls: 'muted' };
    return { text: account.observation.state_label || code, cls: 'muted' };
  }

  function renderAccounts() {
    const sig = JSON.stringify(
      model.accounts.map(a => [a.id, a.name, a.phone_masked, a.status, a.running, a.pending, Boolean(a.saved_word?.word), selected === a.id])
    );
    if (sig === accountSignature) return;
    accountSignature = sig;
    $('kouling-account-count').textContent = model.accounts.length;
    $('kouling-accounts').replaceChildren(
      ...model.accounts.map(account => {
        const button = node('button', 'kouling-account');
        button.type = 'button';
        button.setAttribute('aria-pressed', String(account.id === selected));
        const tag = node(
          'em',
          account.status !== 'active' || account.pending ? 'warn' : '',
          account.status !== 'active'
            ? '需登录'
            : account.running
              ? '执行中'
              : account.pending
                ? '待核实'
                : account.saved_word?.word
                  ? '已存口令'
                  : '已登录'
        );
        button.append(
          node('strong', '', account.name || account.phone_masked.slice(-4)),
          tag,
          node('small', '', account.phone_masked)
        );
        button.addEventListener('click', () => select(account.id));
        return button;
      })
    );
    $('kouling-account-select').replaceChildren(
      ...model.accounts.map(account => {
        const option = node('option', '', label(account) + (account.status === 'active' ? '' : ' · 需登录'));
        option.value = account.id;
        return option;
      })
    );
    $('kouling-account-select').value = selected;
  }

  function renderPrizeList(container, items, emptyText) {
    if (!items || !items.length) {
      container.replaceChildren(node('li', 'kouling-empty', emptyText));
      return;
    }
    container.replaceChildren(
      ...items.map(item => {
        const row = node('li', 'kouling-prize', item.prizeName || '官方未提供奖品名称');
        const parts = [];
        if (item.winTime) parts.push(formatDate(item.winTime));
        if (item.lxWord) parts.push(`口令：${item.lxWord}`);
        if (item.useStatus) parts.push(item.useStatus);
        if (parts.length) row.append(node('small', '', parts.join(' · ')));
        return row;
      })
    );
  }

  function render() {
    renderAccounts();
    const account = current();
    const observation = account?.observation;
    const savedWord = account?.saved_word;
    const cfg = { ...DEFAULT_SETTINGS, ...(model.settings || {}) };

    const warning = model.warning || '';
    $('kouling-warning').textContent = warning;
    $('kouling-warning').hidden = !warning;

    $('kouling-subtitle').textContent = cfg.enabled
      ? `自动计划：${cfg.fetch_time} 提前取词保存 → ${cfg.submit_time} 自动发送 ${cfg.repeat_count} 次（间隔 ${cfg.interval} 秒），活动时段 10:00—23:00。`
      : '已暂停自动参与；可随时手动刷新取词、单次发送或按配置多次参与。';

    $('kouling-current-account').textContent = label(account);
    $('kouling-content').setAttribute('aria-busy', String(!!(account?.refreshing || account?.running)));

    const badge = badgeMeta(account);
    const badgeEl = $('kouling-badge');
    badgeEl.textContent = badge.text;
    badgeEl.className = 'kouling-badge' + (badge.cls ? ' ' + badge.cls : '');

    const displayWord = observation?.word || savedWord?.word || observation?.preview_word || '';
    $('kouling-word').textContent = displayWord || (observation ? observation.state_label : '等待查询当期口令');
    $('kouling-copy').hidden = !displayWord;

    if (account?.pending) {
      const pendingWord = account.pending_detail?.word || '';
      $('kouling-state-hint').textContent = pendingWord
        ? `上次已提交口令「${pendingWord}」，正在等待官方获奖记录确认；请点“仅复查状态”或在 APP 核对，不会自动重发。`
        : '上次提交结果待核实，请点“仅复查状态”核对官方记录。';
    } else if (savedWord?.word && observation?.code !== 'WON') {
      const readyText = savedWord.token_ready ? '灵犀凭据已就绪' : '到达发送时间自动校验凭据';
      $('kouling-state-hint').textContent = cfg.enabled
        ? `已保存今日口令「${savedWord.word}」（${readyText}），将于 ${cfg.submit_time} 自动发送 ${cfg.repeat_count} 次（间隔 ${cfg.interval} 秒）。`
        : `已保存今日口令「${savedWord.word}」（${readyText}）。`;
    } else if (observation?.next_hint) {
      $('kouling-state-hint').textContent = `${observation.state_label} · ${observation.next_hint}`;
    } else if (observation) {
      $('kouling-state-hint').textContent = `当前官方状态：${observation.state_label}（仅以独立活动记录确认奖品）。`;
    } else {
      $('kouling-state-hint').textContent = '先查询官方当期口令状态，提前保存口令供定时或手动参与。';
    }

    const currentPrizes = observation?.win_records || [];
    const historyPrizes = observation?.history_records || [];
    $('kouling-metric-state').textContent = observation ? observation.state_label : '—';
    $('kouling-metric-current').textContent = String(currentPrizes.length);
    $('kouling-metric-history').textContent = String(historyPrizes.length);
    $('kouling-current-count').textContent = String(currentPrizes.length);

    renderPrizeList(
      $('kouling-current-prizes'),
      currentPrizes,
      account?.status === 'active' ? '本期暂无官方获奖记录。' : '请先在账号管理恢复登录。'
    );
    renderPrizeList(
      $('kouling-history-prizes'),
      historyPrizes,
      account?.status === 'active' ? '暂无历史获奖记录。' : '请先在账号管理恢复登录。'
    );

    const activeAccount = Boolean(account && account.status === 'active');
    const busy = Boolean(!activeAccount || account.running || posting.has(selected));
    const canClaim = !busy && !account?.pending && (!observation || observation.code === 'SUCCESS');
    const canBurst = !busy && !account?.pending && (
      Boolean(savedWord?.word) || !observation || observation.code === 'SUCCESS' || (observation.code === 'HAVE_NEW' && Boolean(observation.preview_word))
    );

    $('kouling-refresh').disabled = !activeAccount || posting.has(selected);
    $('kouling-recheck').disabled = !activeAccount || posting.has(selected);
    $('kouling-claim').disabled = !canClaim;
    $('kouling-claim').textContent = account?.running
      ? '执行中…'
      : account?.pending
        ? '结果待核实（已防重发）'
        : '单次发送并复查';
    $('kouling-burst').disabled = !canBurst;
    $('kouling-burst').textContent = account?.running
      ? '发送与复查中…'
      : `多次参与（${cfg.repeat_count}次）`;
    $('kouling-all').disabled = posting.has('all') || !model.accounts.some(a => a.status === 'active');
    $('kouling-manual-toggle').disabled = busy;
    if (!activeAccount) $('kouling-manual-form').hidden = true;

    $('kouling-run-status').textContent = account?.running
      ? (account.records[0]?.state === 'running' ? account.records[0].message : '任务已排队或正在执行，结果将自动两次复查。')
      : account?.pending
        ? '上次提交结果待核实，请点击“仅复查状态”核对官方记录。'
        : account?.records[0]?.message || '仅按官方独立活动记录确认奖品，结果不确定时只做只读复查，绝不重发。';

    const records = account?.records || [];
    $('kouling-records').replaceChildren(
      ...(records.length
        ? records.slice(0, 20).map(record => {
            const item = node('li');
            item.append(
              node('time', '', formatDate(record.at)),
              node('span', record.state === 'error' || record.state === 'uncertain' ? 'kouling-error' : '', record.message)
            );
            return item;
          })
        : [node('li', '', '暂无执行记录。')])
    );

    const rules = model.campaign?.rules || '';
    $('kouling-rules').textContent = rules;
    $('kouling-rules-box').hidden = !rules;

    $('kouling-sync').textContent = observation
      ? `官方记录核对于 ${formatDate(observation.queried_at)} · 北京时间`
      : '北京时间 · 页面定时刷新本地记录';
  }

  function select(id) {
    if (selected !== id) {
      selected = id;
      feedback('');
    }
    render();
    void refresh(id);
  }

  async function load() {
    if (loading) {
      pendingLoad = true;
      return;
    }
    loading = true;
    try {
      model = await api('/status');
      const changed = !model.accounts.some(a => a.id === selected);
      if (changed) {
        selected = (model.accounts.find(a => a.status === 'active') || model.accounts[0])?.id || '';
      }
      render();
      if (changed && current()?.status === 'active') void refresh(selected);
    } catch (error) {
      feedback(error.message, true);
    } finally {
      loading = false;
      if (pendingLoad) {
        pendingLoad = false;
        void load();
      } else if (pendingAccountsRefresh) {
        pendingAccountsRefresh = false;
        if (current()?.status === 'active') void refresh(selected);
      }
    }
  }

  async function refresh(id) {
    if (model.accounts.find(a => a.id === id)?.status !== 'active') return;
    try {
      await api('/run', { id, kind: 'refresh' });
      await load();
    } catch (error) {
      if (id === selected) feedback(error.message, true);
    }
  }

  async function run(kind, all = false) {
    const id = all ? null : selected;
    const key = id || 'all';
    if (posting.has(key)) return;
    posting.add(key);
    render();
    try {
      const result = await api('/run', { id, kind });
      feedback(result.message);
      await load();
    } catch (error) {
      feedback(error.message, true);
    } finally {
      posting.delete(key);
      render();
    }
  }

  // Progressive enhancement fallback for native <input type="checkbox" switch> semantics
  const enabledSwitch = $('kouling-enabled');
  if (enabledSwitch && !('switch' in HTMLInputElement.prototype)) {
    enabledSwitch.setAttribute('role', 'switch');
  }

  // Safari fallback for <dialog closedby="any"> light-dismiss
  const settingsDialog = $('kouling-settings');
  if (settingsDialog && !('closedBy' in HTMLDialogElement.prototype)) {
    settingsDialog.addEventListener('click', event => {
      if (event.target !== settingsDialog) return;
      const rect = settingsDialog.getBoundingClientRect();
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!inside) settingsDialog.close();
    });
  }

  $('kouling-account-select').addEventListener('change', event => select(event.target.value));
  $('kouling-refresh').addEventListener('click', () => void refresh(selected));
  $('kouling-recheck').addEventListener('click', () => void refresh(selected));
  $('kouling-claim').addEventListener('click', () => void run('claim', false));
  $('kouling-burst').addEventListener('click', () => void run('burst', false));
  $('kouling-all').addEventListener('click', () => void run('burst', true));
  $('kouling-manual-toggle').addEventListener('click', () => {
    const form = $('kouling-manual-form');
    form.hidden = !form.hidden;
    if (!form.hidden) $('kouling-manual-word').focus();
  });
  $('kouling-manual-form').addEventListener('submit', async event => {
    event.preventDefault();
    const word = String($('kouling-manual-word').value || '').trim();
    if (!word) { feedback('请填写官方口令文字。', true); return; }
    try {
      const result = await api('/manual', { id: selected, word });
      feedback(result.message);
      $('kouling-manual-word').value = '';
      $('kouling-manual-form').hidden = true;
      await load();
    } catch (error) {
      feedback(error.message, true);
    }
  });

  $('kouling-copy').addEventListener('click', async () => {
    const account = current();
    const word = account?.observation?.word || account?.saved_word?.word || account?.observation?.preview_word || '';
    if (!word) return;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(word);
      } else {
        throw new Error('当前浏览器不支持自动复制，请手动复制口令。');
      }
      feedback(`已复制口令「${word}」。`);
    } catch (error) {
      feedback(error.message || '复制失败，请手动复制。', true);
    }
  });

  $('kouling-settings-open').addEventListener('click', () => {
    const cfg = { ...DEFAULT_SETTINGS, ...(model.settings || {}) };
    $('kouling-enabled').checked = Boolean(cfg.enabled);
    $('kouling-fetch-time').value = normalizeTimeHms(cfg.fetch_time);
    $('kouling-submit-time').value = normalizeTimeHms(cfg.submit_time);
    $('kouling-repeat-count').value = String(cfg.repeat_count);
    $('kouling-interval').value = String(cfg.interval);
    $('kouling-settings-error').textContent = '';
    settingsDialog.showModal();
  });

  $('kouling-settings-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    if (button) button.disabled = true;
    try {
      const result = await api('/settings', {
        enabled: $('kouling-enabled').checked,
        fetch_time: normalizeTimeHms($('kouling-fetch-time').value),
        submit_time: normalizeTimeHms($('kouling-submit-time').value),
        repeat_count: Number.parseInt($('kouling-repeat-count').value, 10),
        interval: Number.parseFloat($('kouling-interval').value),
      });
      settingsDialog.close();
      feedback(result.message);
      await load();
    } catch (error) {
      $('kouling-settings-error').textContent = error.message;
    } finally {
      if (button) button.disabled = false;
    }
  });

  document.querySelectorAll('[data-kouling-close]').forEach(button => {
    button.addEventListener('click', () => {
      const target = $(button.dataset.koulingClose);
      if (target) target.close();
    });
  });

  window.addEventListener('accounts-changed', async () => {
    pendingAccountsRefresh = true;
    await load();
    if (!loading && pendingAccountsRefresh) {
      pendingAccountsRefresh = false;
      if (current()?.status === 'active') void refresh(selected);
    }
  });

  void load();
  setInterval(() => {
    if (!document.hidden) void load();
  }, 2500);
})();
