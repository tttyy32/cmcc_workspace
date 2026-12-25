(() => {
  'use strict';

  const $ = id => document.getElementById(id);
  const endpoint = '/api/cloud-tasks';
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
    run_time: '08:15:00',
    enable_task_522: false,
    enable_task_620: false,
    exchange_prizes: '',
    exchange_auto: false,
  };

  let model = { accounts: [], settings: { ...DEFAULT_SETTINGS }, campaign: {}, warning: '' };
  let selected = '';
  let loading = false;
  let pendingLoad = false;
  let pendingAccountsRefresh = false;
  let accountSignature = '';
  let surveySchema = null;
  const posting = new Set();

  const node = (tag, className = '', text) => {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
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
    const el = $('cloud-feedback');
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
    const obs = account.observation;
    if (!obs) return { text: '未查询', cls: 'muted' };
    if (obs.today_signed) return { text: '今日已签到', cls: 'done' };
    return { text: '今日未签到', cls: '' };
  }

  function renderAccounts() {
    const sig = JSON.stringify(
      model.accounts.map(a => [a.id, a.name, a.phone_masked, a.status, a.running, a.pending, a.observation?.today_signed, a.device_ready, selected === a.id])
    );
    if (sig === accountSignature) return;
    accountSignature = sig;
    $('cloud-account-count').textContent = model.accounts.length;
    $('cloud-accounts').replaceChildren(
      ...model.accounts.map(account => {
        const button = node('button', 'cloud-account');
        button.type = 'button';
        button.setAttribute('aria-pressed', String(account.id === selected));
        const tagText = account.status !== 'active'
          ? '需登录'
          : account.running
            ? '执行中'
            : account.pending
              ? '待核实'
              : account.observation?.today_signed
                ? '已签到'
                : '已登录';
        const tag = node('em', account.status !== 'active' || account.pending ? 'warn' : '', tagText);
        button.append(
          node('strong', '', account.name || account.phone_masked.slice(-4)),
          tag,
          node('small', '', account.phone_masked)
        );
        button.addEventListener('click', () => select(account.id));
        return button;
      })
    );
    $('cloud-account-select').replaceChildren(
      ...model.accounts.map(account => {
        const option = node('option', '', label(account) + (account.status === 'active' ? '' : ' · 需登录'));
        option.value = account.id;
        return option;
      })
    );
    $('cloud-account-select').value = selected;
  }

  function categoryTag(task) {
    if (task.done) return { text: '已完成', cls: 'done' };
    if (task.category === 'claimable') return { text: '待领奖励', cls: 'claimable' };
    if (task.category === 'executable') return { text: '可自动执行', cls: 'executable' };
    if (task.category === 'needs_survey') return { text: '需手动填问卷', cls: 'claimable' };
    if (task.category === 'needs_device') return { text: '待采设备档案', cls: 'claimable' };
    if (task.category === 'disabled_by_setting') return { text: '设置未启用', cls: 'muted' };
    return { text: '已排除', cls: 'muted' };
  }

  function renderTasks(account, cfg) {
    const list = $('cloud-task-list');
    const tasks = account?.observation?.tasks || [];
    const doneCount = tasks.filter(t => t.done).length;
    $('cloud-task-count').textContent = `${doneCount}/${tasks.length}`;

    const t118 = tasks.find(t => t.id === 118 && !t.done);
    const t522 = tasks.find(t => t.id === 522 && !t.done);
    const active = Boolean(account && account.status === 'active');
    const busy = Boolean(!active || account.running || posting.has(selected));

    $('cloud-survey-open').hidden = !t118;
    $('cloud-survey-open').disabled = busy || !t118;
    $('cloud-522-btn').hidden = !t522 || !cfg.enable_task_522;
    $('cloud-522-btn').disabled = busy || !t522;

    if (!tasks.length) {
      list.replaceChildren(
        node('li', 'cloud-empty', active ? '刷新后显示当前账号的官方云朵任务清单。' : '请先在账号管理恢复登录。')
      );
      return;
    }

    const order = { claimable: 0, executable: 1, needs_survey: 2, needs_device: 3, disabled_by_setting: 4, done: 5, excluded: 6 };
    const sorted = [...tasks].sort((a, b) => (order[a.category] ?? 9) - (order[b.category] ?? 9) || a.id - b.id);
    list.replaceChildren(
      ...sorted.map(task => {
        const li = node('li', 'cloud-task-item');
        const main = node('div', 'cloud-task-main');
        const title = node('div', 'cloud-task-title');
        title.append(
          node('span', '', task.name || `任务 ${task.id}`),
          node('span', 'cloud-task-id', `#${task.id}${task.limit_type ? ' · ' + task.limit_type : ''}`)
        );
        const metaParts = [];
        if (task.cloud_num) metaParts.push(`奖励 ${task.cloud_num} AI 豆`);
        if (task.reason) metaParts.push(task.reason);
        else if (task.state) metaParts.push(`官方状态：${task.state}`);
        main.append(title, node('div', 'cloud-task-meta', metaParts.join(' · ')));

        const tagInfo = categoryTag(task);
        li.append(main, node('span', 'cloud-tag ' + tagInfo.cls, tagInfo.text));
        return li;
      })
    );
  }

  function render() {
    renderAccounts();
    const account = current();
    const obs = account?.observation;
    const cfg = { ...DEFAULT_SETTINGS, ...(model.settings || {}) };

    const warning = model.warning || '';
    $('cloud-warning').textContent = warning;
    $('cloud-warning').hidden = !warning;

    const extras = [];
    if (cfg.enable_task_522) extras.push('含 522 批量上传');
    if (cfg.enable_task_620) extras.push('含 620 星动日访问');
    $('cloud-subtitle').textContent = cfg.enabled
      ? `自动计划：每日 ${cfg.run_time}（北京时间）自动签到与执行任务${extras.length ? '（' + extras.join('、') + '）' : ''}，晚启动自动补做。`
      : '已暂停每日自动任务；可随时手动刷新状态、签到、执行任务或填答调查问卷。';

    $('cloud-current-account').textContent = label(account);
    $('cloud-content').setAttribute('aria-busy', String(!!(account?.refreshing || account?.running)));

    const badge = badgeMeta(account);
    const badgeEl = $('cloud-badge');
    badgeEl.textContent = badge.text;
    badgeEl.className = 'cloud-badge ' + badge.cls;

    $('cloud-hero-title').textContent = obs
      ? (obs.today_signed ? `今日已签到 · 当前余额 ${obs.total} AI 豆` : `今日尚未签到 · 当前余额 ${obs.total} AI 豆`)
      : '等待查询移动云盘状态';

    $('cloud-device-hint').textContent = account?.device_ready
      ? `已持久保存进程内 V8 数美设备档案（${account.device_summary?.prefix || 'B…'}，采集于 ${formatDate(account.device_summary?.created_at)}），自动复用。`
      : '尚未采集数美设备档案；首次执行签到或领取 AI 豆奖励时将自动通过内嵌 V8 采集并加密保存。';

    $('cloud-metric-beans').textContent = obs ? String(obs.total) : '—';
    $('cloud-metric-sign').textContent = obs ? `${obs.month_days} / ${obs.sign_count} 天` : '—';
    $('cloud-metric-pending').textContent = obs ? String((obs.pending_rewards || []).length) : '0';
    $('cloud-metric-device').textContent = account?.device_ready ? '已就绪' : '待采集';

    const active = Boolean(account && account.status === 'active');
    const busy = Boolean(!active || account.running || posting.has(selected));

    $('cloud-refresh').disabled = !active || posting.has(selected);
    $('cloud-device-btn').disabled = busy;
    $('cloud-cleanup-btn').disabled = busy;
    $('cloud-share-reset-btn').disabled = busy;
    $('cloud-sign-btn').disabled = busy || Boolean(obs?.today_signed);
    $('cloud-tasks-btn').disabled = busy;
    $('cloud-run-one').disabled = busy;
    $('cloud-exchange-btn').disabled = busy;
    $('cloud-run-one').textContent = account?.running ? '执行中…' : '一键签到+任务';
    $('cloud-all').disabled = posting.has('all') || !model.accounts.some(a => a.status === 'active');

    $('cloud-run-status').textContent = account?.running
      ? (account.records[0]?.message || '云盘任务正在后台执行并核对官方状态…')
      : account?.pending
        ? `存在待核实记录（${(account.pending_keys || []).join('、')}），请点“刷新状态”核对官方结果，不会重复提交。`
        : account?.records[0]?.message || '所有写入先落盘防重，网络异常时仅只读复查，绝不盲目重发。';

    renderTasks(account, cfg);

    const records = account?.records || [];
    $('cloud-records').replaceChildren(
      ...(records.length
        ? records.slice(0, 20).map(record => {
            const item = node('li');
            item.append(
              node('time', '', formatDate(record.at)),
              node('span', record.state === 'error' || record.state === 'uncertain' ? 'cloud-error' : '', record.message)
            );
            return item;
          })
        : [node('li', '', '暂无执行记录。')])
    );

    $('cloud-sync').textContent = obs
      ? `官方记录核对于 ${formatDate(obs.queried_at)} · 北京时间`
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

  // Fallback for <input type="checkbox" switch> when unsupported (e.g. Chrome/Edge/Firefox)
  if (!('switch' in HTMLInputElement.prototype)) {
    document.querySelectorAll('input[type="checkbox"][switch]').forEach(el => {
      el.setAttribute('role', 'switch');
    });
  }

  // Mandatory light-dismiss fallback for <dialog closedby="any"> (Safari)
  function attachLightDismissFallback(dialog) {
    if (!dialog || 'closedBy' in HTMLDialogElement.prototype) return;
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!inside) dialog.close();
    });
  }

  const settingsDialog = $('cloud-settings');
  const surveyDialog = $('cloud-survey');
  const exchangeDialog = $('cloud-exchange');
  attachLightDismissFallback(settingsDialog);
  attachLightDismissFallback(surveyDialog);
  attachLightDismissFallback(exchangeDialog);

  function renderSurveyForm(schema) {
    const q1 = schema.questions[0];
    const q2 = schema.questions[1];
    const q3 = schema.questions[2];
    const q4 = schema.questions[3];
    $('survey-q1-label').textContent = `1. ${q1.name}（1～10 分）`;
    $('survey-q2-label').textContent = `2. ${q2.name}（评分 1～6 分时必填）`;
    $('survey-q3-label').textContent = `3. ${q3.name}${q3.required ? '（必填）' : '（选填）'}`;
    $('survey-q4-label').textContent = `4. ${q4.name}`;

    const scoreRow = $('survey-score-row');
    scoreRow.replaceChildren(
      ...Array.from({ length: 10 }, (_, idx) => {
        const val = idx + 1;
        const lbl = node('label');
        const input = node('input');
        input.type = 'radio';
        input.name = 'survey-score';
        input.value = String(val);
        input.addEventListener('change', updateSurveyConditional);
        lbl.append(input, document.createTextNode(`${val} 分`));
        return lbl;
      })
    );

    const impWrap = $('survey-improvements');
    impWrap.replaceChildren(
      ...(q2.tags || []).map(tag => {
        const lbl = node('label');
        const input = node('input');
        input.type = 'checkbox';
        input.name = 'survey-imp';
        input.value = tag;
        input.addEventListener('change', updateSurveyConditional);
        lbl.append(input, document.createTextNode(tag));
        return lbl;
      })
    );

    $('survey-other').value = '';
    $('survey-suggestion').value = '';
    document.querySelectorAll('input[name="survey-followup"]').forEach(el => { el.checked = false; });
    updateSurveyConditional();
  }

  function updateSurveyConditional() {
    const checkedScore = document.querySelector('input[name="survey-score"]:checked');
    const score = checkedScore ? Number.parseInt(checkedScore.value, 10) : 0;
    const showQ2 = score >= 1 && score <= 6;
    $('survey-q2-group').hidden = !showQ2;
    if (!showQ2) {
      document.querySelectorAll('input[name="survey-imp"]').forEach(el => { el.checked = false; });
    }
    const otherChecked = showQ2 && Array.from(document.querySelectorAll('input[name="survey-imp"]:checked')).some(el => el.value === '其他');
    $('survey-other-wrap').hidden = !otherChecked;
    if (!otherChecked) $('survey-other').value = '';
  }

  $('cloud-survey-open').addEventListener('click', async () => {
    $('cloud-survey-error').textContent = '';
    $('cloud-survey-body').hidden = true;
    $('cloud-survey-loading').hidden = false;
    $('cloud-survey-submit').disabled = true;
    surveyDialog.showModal();
    try {
      surveySchema = await api('/survey');
      renderSurveyForm(surveySchema);
      $('cloud-survey-loading').hidden = true;
      $('cloud-survey-body').hidden = false;
      $('cloud-survey-submit').disabled = false;
    } catch (error) {
      $('cloud-survey-loading').hidden = true;
      $('cloud-survey-error').textContent = error.message;
    }
  });

  $('cloud-survey-form').addEventListener('submit', async event => {
    event.preventDefault();
    $('cloud-survey-error').textContent = '';
    const scoreEl = document.querySelector('input[name="survey-score"]:checked');
    const followEl = document.querySelector('input[name="survey-followup"]:checked');
    if (!scoreEl || !followEl) {
      $('cloud-survey-error').textContent = '请先选择 1–10 分评分以及是否愿意接受回访。';
      return;
    }
    const score = Number.parseInt(scoreEl.value, 10);
    const improvements = score <= 6
      ? Array.from(document.querySelectorAll('input[name="survey-imp"]:checked')).map(el => el.value)
      : [];
    const answers = {
      score,
      improvements,
      other: $('survey-other').value.trim(),
      suggestion: $('survey-suggestion').value.trim(),
      follow_up: followEl.value === 'true',
    };
    const btn = $('cloud-survey-submit');
    btn.disabled = true;
    try {
      const result = await api('/survey', { id: selected, answers });
      surveyDialog.close();
      feedback(result.message);
      await load();
    } catch (error) {
      $('cloud-survey-error').textContent = error.message;
    } finally {
      btn.disabled = false;
    }
  });

  $('cloud-account-select').addEventListener('change', event => select(event.target.value));
  $('cloud-refresh').addEventListener('click', () => void refresh(selected));
  $('cloud-device-btn').addEventListener('click', () => void run('device', false));
  $('cloud-cleanup-btn').addEventListener('click', () => void run('cleanup', false));
  $('cloud-share-reset-btn').addEventListener('click', () => void run('reset_share', false));
  $('cloud-sign-btn').addEventListener('click', () => void run('sign', false));
  $('cloud-tasks-btn').addEventListener('click', () => void run('tasks', false));
  $('cloud-run-one').addEventListener('click', () => void run('all', false));
  $('cloud-522-btn').addEventListener('click', () => void run('task_522', false));
  $('cloud-exchange-btn').addEventListener('click', () => void openExchangeDialog());
  $('cloud-all').addEventListener('click', () => void run('all', true));

  async function openExchangeDialog() {
    if (!selected) return;
    $('cloud-exchange-error').textContent = '';
    $('cloud-exchange-note').textContent = '正在拉取官方云朵兑换商品清单…';
    $('cloud-exchange-list').replaceChildren();
    $('cloud-exchange-save').disabled = true;
    exchangeDialog.showModal();
    try {
      const data = await api('/exchange-products?id=' + encodeURIComponent(selected));
      const items = data.items || [];
      const chosen = new Set((data.selected || []).map(String));
      $('cloud-exchange-note').textContent =
        `共 ${items.length} 个商品，今日有库存 ${data.in_stock} 个；勾选要抢的（最多 10 个），仅对当前账号生效。`;
      $('cloud-exchange-auto-box').checked = Boolean((model.settings || {}).exchange_auto);
      $('cloud-exchange-list').replaceChildren(
        ...items.map(item => {
          const id = String(item.prizeId);
          const label = node('label', item.remain ? 'cloud-check-item' : 'cloud-check-item cloud-muted');
          const input = document.createElement('input');
          input.type = 'checkbox';
          input.value = id;
          input.checked = chosen.has(id);
          input.dataset.exchangeItem = '1';
          const bits = [
            item.prizeName || '未命名',
            `需 ${item.cost || 0} 豆`,
            item.nextTimeStatus === 1
              ? `本场余 ${item.remain}/${item.dailyCount || 0}`
              : `今日余 ${item.remain}/${item.dailyCount || 0}`,
          ];
          if (item.nextTime) bits.push(`下一场 ${item.nextTime} 开抢`);
          if (item.limit === 1) bits.push('明日再来');
          else if (item.limit === 2 || item.limit === 3) bits.push('已兑换');
          else if (item.limit === 4) bits.push('下月再来');
          label.append(input, node('span', '', `ID ${id} · ${bits.join(' · ')}`));
          return label;
        })
      );
      $('cloud-exchange-save').disabled = !items.length;
    } catch (error) {
      $('cloud-exchange-note').textContent = '';
      $('cloud-exchange-error').textContent = error.message;
    }
  }

  $('cloud-exchange-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = $('cloud-exchange-save');
    button.disabled = true;
    try {
      const prizes = [...$('cloud-exchange-list').querySelectorAll('input[data-exchange-item]:checked')]
        .map(input => input.value);
      const auto = $('cloud-exchange-auto-box').checked;
      const saved = await api('/exchange-targets', { id: selected, prizes, auto });
      exchangeDialog.close();
      feedback(saved.message || '已保存抢兑商品。');
      await run('exchange', false);
    } catch (error) {
      $('cloud-exchange-error').textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });

  $('cloud-settings-open').addEventListener('click', () => {
    const cfg = { ...DEFAULT_SETTINGS, ...(model.settings || {}) };
    $('cloud-enabled').checked = Boolean(cfg.enabled);
    $('cloud-run-time').value = normalizeTimeHms(cfg.run_time);
    $('cloud-enable-522').checked = Boolean(cfg.enable_task_522);
    $('cloud-enable-620').checked = Boolean(cfg.enable_task_620);
    $('cloud-exchange-prizes').value = cfg.exchange_prizes || '';
    $('cloud-exchange-auto').checked = Boolean(cfg.exchange_auto);
    $('cloud-settings-error').textContent = '';
    settingsDialog.showModal();
  });

  $('cloud-settings-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter;
    if (button) button.disabled = true;
    try {
      const result = await api('/settings', {
        enabled: $('cloud-enabled').checked,
        run_time: normalizeTimeHms($('cloud-run-time').value),
        enable_task_522: $('cloud-enable-522').checked,
        enable_task_620: $('cloud-enable-620').checked,
        exchange_prizes: $('cloud-exchange-prizes').value.trim(),
        exchange_auto: $('cloud-exchange-auto').checked,
      });
      settingsDialog.close();
      feedback(result.message);
      await load();
    } catch (error) {
      $('cloud-settings-error').textContent = error.message;
    } finally {
      if (button) button.disabled = false;
    }
  });

  document.querySelectorAll('[data-cloud-close]').forEach(button => {
    button.addEventListener('click', () => {
      const target = $(button.dataset.cloudClose);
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
