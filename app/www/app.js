'use strict';

/*
 * HM-SMR助手 · 前端
 *
 * 页面分三个标签页：概览 / 硬盘 / 设置。
 * - 所有数据来自 GET api/state，操作通过 api/action 等既有端点提交，不新增后端接口。
 * - 每个区块独立渲染：某一块抛错时只在顶部问题条里报告，不会让整页空白。
 * - 所有进入 DOM 的后端/用户数据都经过 esc() 转义。
 * - 执行任务时每 1.2 秒轮询一次 api/state，最多 5 分钟，并显示已用时间。
 */
(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  /* 包里这一版的版本号。页面显示它而不是后端的 self-report：装的是哪个
     包，用户就看到哪个号，两者不一致时以包为准。 */
  const PACKAGE_VERSION = '0.2.0';

  const base = location.pathname.replace(/\/?$/, '/');
  const POLL_INTERVAL = 1200;
  const POLL_LIMIT = 5 * 60 * 1000;
  const IDLE_REFRESH = 4000;
  const TABS = ['overview', 'disks', 'settings'];

  const ZONED_MODES = ['btrfs-zoned', 'btrfs-dmz', 'zonefs', 'xfs-zoned', 'f2fs-zoned'];

  const FORMAT_MODE_ORDER = ['xfs-zoned', 'f2fs-zoned', 'btrfs-zoned', 'btrfs-dmz', 'zonefs'];
  const DEFAULT_FORMAT_MODE = 'xfs-zoned';

  // 提交按钮上的短名字，完整 label 会把按钮撑太宽。
  const FORMAT_MODE_SHORT = {
    'btrfs-dmz': 'Btrfs（dm-zoned）',
    'btrfs-zoned': 'Btrfs',
    zonefs: 'zonefs',
    'xfs-zoned': 'XFS',
    'f2fs-zoned': 'F2FS',
  };

  const MODE_LABELS = {
    'btrfs-dmz': 'Btrfs（dm-zoned）',
    'btrfs-zoned': 'Btrfs（zoned）',
    zonefs: 'zonefs',
    'xfs-zoned': 'XFS（zoned）',
    'f2fs-zoned': 'F2FS（zoned）',
  };

  const FILESYSTEM_LABELS = {
    'btrfs-dmz': 'Btrfs（dm-zoned）', 'btrfs-zoned': 'Btrfs（zoned）',
    zonefs: 'zonefs', 'xfs-zoned': 'XFS（zoned）',
    'f2fs-zoned': 'F2FS（zoned）',
  };

  /* 唯一的主操作/操作集合定义。family 只描述能力，不再依赖后端 managed 标志。 */
  const DISK_STATE_TABLE = {
    unmapped: {
      label: '未格式化', tone: 'warn',
      primary: { any: { type: 'format', label: '格式化' } },
      actions: { any: ['format'] }
    },
    ready: {
      label: '已格式化 · 未挂载', tone: 'info',
      primary: {
        zoned: { type: 'mount', label: '挂载使用' },
        any: { type: 'format', label: '格式化' }
      },
      actions: {
        zoned: ['mount', 'format'],
        any: ['format']
      }
    },
    mounted: {
      label: '已挂载', tone: 'ok',
      primary: {
        zoned: { type: 'unmount', label: '解除链接' },
        any: { type: 'unmount', label: '解除链接' }
      },
      actions: {
        zoned: ['unmount', 'remount', 'format'],
        any: ['adopt', 'unmount', 'format']
      }
    },
    broken: {
      label: '映射或设备异常', tone: 'warn',
      primary: {
        zoned: { type: 'identify', label: '重新识别' },
      },
      actions: {
        zoned: ['identify', 'format'],
      }
    },
    error: {
      label: '异常', tone: 'bad',
      primary: { any: { type: 'detail', label: '查看异常' } },
      actions: { any: ['format'] }
    },
    busy: {
      label: '使用中', tone: 'muted',
      primary: { any: { type: 'detail', label: '查看详情' } }, actions: { any: [] }
    },
    unknown: {
      label: '用途未知', tone: 'muted',
      primary: { any: { type: 'detail', label: '查看详情' } },
      actions: { any: ['adopt', 'identify', 'format'] }
    }
  };

  const DISK_ACTION_LABELS = {
    mount: '挂载使用', unmount: '解除链接', release: '解除映射',
    identify: '重新识别', format: '格式化…',
    adopt: '登记此挂载',
    remount: '修改挂载点',
  };

  // 兜底文案：只在 api/format-options 读不到时使用。这时五种模式全部置灰并写明
  // 原因，弹窗仍然能解释清楚，而不是空白一片。
  const FALLBACK_FORMAT_MODES = [
    {
      id: 'xfs-zoned', label: 'XFS（zoned）',
      desc: '裸盘 XFS，挂到 /vol00。',
      perf: '适合影视库、备份等大文件存储。',
      warning: '需要内核支持 XFS Zoned。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'btrfs-zoned', label: 'Btrfs（zoned）',
      desc: '裸盘 btrfs，挂到 /vol00。',
      perf: '只写不删的长期归档，比如监控录像、素材入库。',
      warning: '空间紧张时可能出现回收困难。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'btrfs-dmz', label: 'Btrfs（dm-zoned）',
      desc: '在 dm-zoned 映射上创建普通 Btrfs，挂到 /vol00。',
      available: false, reason: '未读取到格式化能力，请刷新重试。'
    },
    {
      id: 'zonefs', label: 'zonefs',
      desc: '每个区带是一个只能追加写的文件。',
      perf: '写一次、读很多的固定归档。',
      warning: '文件与区带一一对应。不适合日常使用。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'f2fs-zoned', label: 'F2FS（zoned）',
      desc: '裸盘 F2FS，LFS 模式，挂到 /vol00。',
      perf: '照片、文档、代码这类大量小文件。',
      warning: 'F2FS 会预留部分空间用于垃圾回收。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
  ];

  const ACTION_LABELS = {
    identify: '手动识别',
    initialize: '格式化',
    mount: '挂载',
    unmount: '解除链接',
    release: '解除映射',
  };

  const USB_STATUS = {
    'host-managed': '已识别为主机管理型 SMR',
    'block-device-present': '已生成磁盘设备',
    'storage-driver-without-block-device': '存储驱动已加载，尚无磁盘设备',
    'usb-device-present': 'USB 设备已枚举'
  };

  const state = {
    data: null,
    automount: null,
    automountError: '',
    expanded: {},
    loading: true,
    busy: false,
    busyLabel: '',
    busyStart: 0,
    notice: null,
    zone: {},
    zoneError: '',
    usbLoaded: false,
    usbBusy: false,
    usbError: '',
    tab: 'overview',
    disk: null,
    ask: null,
    link: null,
    linkError: '',
    diskKind: 'hm',
    ordinaryOptions: [],
    formatOptions: null,
    formatError: '',
    formatMode: '',
    formatRecommended: DEFAULT_FORMAT_MODE,
  };

  let ticker = null;

  /* ------------------------------------------------------------------ */
  /* 工具                                                                */
  /* ------------------------------------------------------------------ */

  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, character => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;'
    })[character]);
  }

  function sizeText(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value <= 0) return '—';
    if (value >= 1099511627776) {
      return (value / 1099511627776).toFixed(2).replace(/\.00$/, '') + ' TB';
    }
    return (value / 1073741824).toFixed(1).replace(/\.0$/, '') + ' GB';
  }

  function sleep(milliseconds) {
    return new Promise(resolve => setTimeout(resolve, milliseconds));
  }

  function on(selector, eventName, handler) {
    const element = $(selector);
    if (element) element.addEventListener(eventName, handler);
  }

  /* ------------------------------------------------------------------ */
  /* 网络：只使用已有的后端端点                                           */
  /* ------------------------------------------------------------------ */

  async function fetchState() {
    const response = await fetch(base + 'api/state', { cache: 'no-store' });
    if (!response.ok) throw new Error('读取状态失败（HTTP ' + response.status + '）');
    return response.json();
  }

  async function apiFetch(path, options) {
    let response;
    try {
      response = await fetch(base + path, Object.assign({ cache: 'no-store' }, options));
    } catch (error) {
      throw new Error('无法连接后端：' + error.message);
    }
    let data = null;
    try {
      data = await response.json();
    } catch (_) {
      data = null;
    }
    /* ok:false 有两种完全不同的含义，不能一律当成请求失败：
       —— 带 error 的是真失败（后端拒绝了请求）；
       —— 不带 error 的是业务状态，例如 deps-status 的 ok 表示「工具是否
          全部就绪」，缺一个工具就是 false，但响应本身完全正常。原来一律抛
          错，界面就显示成「请求失败（HTTP 200）」，把可用的报告丢掉了。 */
    if (!response.ok || (data && data.ok === false && data.error)) {
      throw new Error((data && data.error) || '请求失败（HTTP ' + response.status + '）');
    }
    return data;
  }

  function csrfToken() {
    const token = state.data && state.data.csrf;
    if (!token) throw new Error('页面还没有拿到安全令牌，请刷新后重试。');
    return token;
  }

  function postJSON(path, payload) {
    const token = csrfToken();
    return apiFetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': token },
      body: JSON.stringify(payload)
    });
  }

  /* ------------------------------------------------------------------ */
  /* 状态刷新与提示                                                       */
  /* ------------------------------------------------------------------ */

  async function refresh(force) {
    const results = await Promise.allSettled([
      fetchState(), apiFetch('api/automount-status', { cache: 'no-store' }),
    ]);
    state.loading = false;
    if (results[0].status === 'rejected') {
      throw new Error('无法读取状态：' + results[0].reason.message);
    }
    const next = results[0].value;
    const auto = results[1].status === 'fulfilled' ? results[1].value : null;
    const autoError = results[1].status === 'rejected'
      ? results[1].reason.message
      : (auto && Array.isArray(auto.warnings) && auto.ok === false ? auto.warnings.join('；') : '');
    const previous = JSON.stringify({ data: state.data, auto: state.automount, error: state.automountError });
    const current = JSON.stringify({ data: next, auto: auto || state.automount, error: autoError });
    state.data = next;
    if (auto) state.automount = auto;
    state.automountError = autoError;
    if (force || current !== previous) render();
    else renderNotice();
    return next;
  }

  function isBusy() {
    const job = state.data && state.data.job;
    return state.busy || !!(job && job.status === 'running');
  }

  function setNotice(message, tone, sub) {
    state.notice = message ? { message: String(message), tone: tone || 'info', sub: String(sub || '') } : null;
    renderNotice();
  }

  function busySubText(seconds) {
    if (seconds >= 120) return '仍在执行（已超过 2 分钟），请勿关闭页面；如果确实卡住，可以刷新页面查看结果。';
    return '';
  }

  /* 后端把 journal 目录里所有 *.json 都当记录反序列化，其中包括它自己写的
     identify-attempts.json（内容只有 boot_id 和 counts，没有 id 字段），于是
     每次读未完成操作都会报一条 missing field id。
     这不是磁盘或卷的问题，用户也没有任何可执行的动作，属于后端内部误报；
     在这里隐去，避免每次打开页面都弹一条吓人的黄条。
     如果以后换了修好的后端，这条过滤自然失效（后端不再产生该警告）。 */
  function backendNoise(text) {
    const value = String(text || '');
    return value.indexOf('identify-attempts.json') >= 0 &&
      (value.indexOf('missing field') >= 0 || value.indexOf('读取未完成 journal 失败') >= 0);
  }

  function renderNotice() {
    const box = $('#notice');
    if (!box) return;
    const text = $('#notice-text');
    const sub = $('#notice-sub');
    const close = $('#notice-close');
    const show = (main, extra) => {
      if (text) text.textContent = main;
      if (sub) sub.textContent = extra || '';
    };
    if (state.loading && !state.data) {
      box.hidden = false;
      box.className = 'notice busy';
      show('正在读取状态…', '');
      if (close) close.hidden = true;
      return;
    }
    if (state.busy) {
      box.hidden = false;
      box.className = 'notice busy';
      const seconds = elapsedSeconds();
      show(state.busyLabel + ' · 已用 ' + seconds + ' 秒', busySubText(seconds));
      if (close) close.hidden = true;
      return;
    }
    if (state.notice) {
      box.hidden = false;
      box.className = 'notice ' + (state.notice.tone || 'info');
      show(state.notice.message, state.notice.sub);
      if (close) close.hidden = false;
      return;
    }
    box.hidden = true;
    box.className = 'notice';
    show('', '');
  }

  function elapsedSeconds() {
    if (!state.busyStart) return 0;
    return Math.max(0, Math.round((Date.now() - state.busyStart) / 1000));
  }

  function beginBusy(label) {
    state.busy = true;
    state.busyLabel = label || '正在执行';
    state.busyStart = Date.now();
    if (ticker) clearInterval(ticker);
    ticker = setInterval(renderNotice, 1000);
    render();
  }

  function endBusy() {
    state.busy = false;
    state.busyLabel = '';
    state.busyStart = 0;
    if (ticker) {
      clearInterval(ticker);
      ticker = null;
    }
    render();
  }

  /* ------------------------------------------------------------------ */
  /* 数据推导：每块盘的状态、主操作                                       */
  /* ------------------------------------------------------------------ */

  function volumeRecords() {
    return state.automount && Array.isArray(state.automount.records) ? state.automount.records : [];
  }

  function volumeRecordOf(disk) {
    return volumeRecords().find(record => record && record.serial === disk.serial) || null;
  }

  const PLAIN_LABELS = { ext4: 'EXT4', xfs: 'XFS', btrfs: 'Btrfs', f2fs: 'F2FS' };

  function ordinaryDisks() {
    return state.automount?.ordinary || [];
  }

  function physicalDisks(data) {
    return (data?.disks || []).filter(d => !/^dm-\d+$/.test(d.name));
  }

  function mountedUsage(mounts) {
    const spaces = mounts.filter(m => /^\/vol[1-9]\d*$/.test(m));
    const purposes = spaces.map(m => '存储空间 ' + m.slice(4));
    if (mounts.includes('/')) purposes.unshift('系统盘');
    if (mounts.some(m => m.startsWith('/vol00/'))) purposes.push('外置卷');
    return { purpose: purposes.join(' / '), location: spaces.join('、') };
  }

  function ordinaryView(disk) {
    const volume = disk.rowKey ? null : volumeRecordOf(disk);
    const mode = Object.hasOwn(PLAIN_LABELS, volume?.mode) ? volume.mode : '';
    const mounts = disk.mounts || [];
    const usage = mountedUsage(mounts);
    const fs = mounts.length ? mounts.map(m => {
      const type = disk.filesystems?.[m];
      const label = PLAIN_LABELS[type] || type || '未检测到';
      return mounts.length > 1 ? m + ' · ' + label : label;
    }).join('、') : PLAIN_LABELS[disk.fstype] || disk.fstype || PLAIN_LABELS[mode] || '未检测到';
    const managed = !!mode && (!mounts.length || (mounts.length === 1 && mounts[0] === volume.mountpoint));
    const view = {
      mode, mounts, fileSystem: fs, location: usage.location,
      purpose: usage.purpose || (managed ? '外置卷' : mounts.length ? '数据盘' : disk.pttype ? '已分区' : '普通盘'), managed, volumeRecord: volume,
      mountOwner: managed ? '本应用（/vol00 外置卷）' : '未登记',
      label: mounts.length ? '已挂载' : '使用中', key: 'busy', tone: 'muted',
      hint: disk.blocked || '', actions: [], primary: { type: 'detail', label: '查看详情' }
    };
    if (disk.blocked) {
      if (disk.serial && !disk.rowKey) {
        view.actions = ['format'];
        view.hint = '整盘格式化会清空该盘，可能导致系统无法启动或整个存储空间丢失。';
      }
      return view;
    }
    if (mounts.length) {
      const canUnmount = managed && volume.state === 'mounted';
      return Object.assign(view, {label: '已挂载', key: 'mounted', tone: 'ok',
        hint: '整盘格式化会先卸载 ' + mounts.join('、') + '，再清空全部分区和数据。',
        actions: canUnmount ? ['unmount', 'remount', 'format'] : ['format'],
        primary: canUnmount ? {type:'unmount', label:'解除链接'} : view.primary});
    }
    if (managed && volume.state === 'ready') {
      return Object.assign(view, {label:'待挂载', key:'ready', tone:'info', hint:volume.message,
        actions:['mount','format'], primary:{type:'mount',label:'挂载使用'}});
    }
    return Object.assign(view, {key:'idle', label:'未挂载', tone:'info', actions:['format'],
      hint:'整盘格式化会清空已有分区和数据。', primary:{type:'format',label:'格式化'}});
  }

  function mappingButtons(disk, status) {
    if (status.fnos || status.dmMode || disk.rowKey) return '';
    return (state.automount?.mappings?.[disk.name] || []).map(m =>
      '<button type="button" class="btn danger" data-remove-map="' + esc(m.kernel) +
      '" data-device="' + esc(disk.name) + '"' + (m.mounted || isBusy() ? ' disabled' : '') +
      '>删除映射 ' + esc(m.kernel) + '</button>' +
      (m.mounted ? '<span class="hint">请先卸载并解除占用。</span>' : '')
    ).join('');
  }

  async function removeMap(button) {
    const name = button.dataset.device;
    const disk = physicalDisks(state.data).concat(ordinaryDisks()).find(d => d.name === name);
    const mapping = state.automount?.mappings?.[name]?.find(m => m.kernel === button.dataset.removeMap);
    if (!disk || !mapping || mapping.mounted || isBusy()) return;
    if (!await askConfirm({title:'删除映射 ' + mapping.kernel,
      body: '将解除 ' + disk.serial + ' 上的 ' + mapping.name +
        ' 映射，映射设备将停止提供访问。保留盘上数据及卷记录，其他服务仍可能重新创建映射。',
      danger:true, okLabel:'删除映射'})) return;
    beginBusy('正在删除映射');
    try {
      const result = await postJSON('api/format-mount', {action:'remove-mapping',
        serial:disk.serial, device:name, kernel:mapping.kernel, mapping:mapping.name});
      await refresh(true);
      setNotice(result.message, 'ok');
    } catch (error) { setNotice(error.message, 'bad'); }
    finally { endBusy(); }
  }

  function isZonedMode(mode) {
    if (Object.hasOwn(PLAIN_LABELS, mode)) return true;
    return ZONED_MODES.indexOf(mode) >= 0;
  }

  function modeLabel(mode) {
    if (Object.hasOwn(PLAIN_LABELS, mode)) return PLAIN_LABELS[mode];
    return MODE_LABELS[mode] || (mode ? String(mode) : '未确定');
  }

  function fileSystemLabel(mode) {
    // 表里没有就把模式名原样显示出来。宁可看到一个陌生的模式名，也不要
    // 显示"未确定"——那会让人以为盘的状态没读到，实际只是标签没登记。
    return FILESYSTEM_LABELS[mode] || (mode ? String(mode) : '未确定');
  }

  function mountsOf(disk, volume) {
    if (volume && (isZonedMode(volume.mode))) {
      const mounted = volume.mounted === true || volume.state === 'mounted';
      return mounted && volume.mountpoint ? [String(volume.mountpoint)] : [];
    }
    return Array.isArray(disk.mounts) ? disk.mounts.filter(Boolean).map(String) : [];
  }

  function statusFamily(status) {
    if (isZonedMode(status.mode)) return 'zoned';
    return 'any';
  }

  function stateDefinition(key) {
    return DISK_STATE_TABLE[key] || DISK_STATE_TABLE.unknown;
  }

  function statusHint(status) {
    if (status.reason) return status.reason;
    if (status.mounts.length && !status.mode && !status.dmMode) {
      return '这块盘已挂载。点击「登记此挂载」后，应用会在下次启动时尝试挂载该卷。';
    }
    const hints = {
      unmapped: '未找到外置卷记录。格式化会清空整块盘，需要输入完整序列号。',
      ready: status.dmMode && !status.mapped ? '挂载时自动恢复 dm-zoned 映射。' : '文件系统已就绪，点击「挂载使用」即可访问。',
      mounted: '解除链接前请关闭正在访问挂载目录的程序。',
      broken: '记录中的设备未出现，请检查连接并重新识别。',
      busy: '请先关闭使用该盘的程序。共享卷请先释放，系统盘需离线处理。',
      unknown: '未找到格式记录，请先核对硬盘用途。',
      error: '状态不完整或后端报告异常；在原因明确前不会提供挂载操作。'
    };
    return hints[status.key] || '';
  }

  /* 统一盘视图：状态只在这里判定，列表、概览、详情和按钮不再各算一套。 */
  function buildDiskView(disk) {
    if (disk.ordinary) return ordinaryView(disk);
    const record = volumeRecordOf(disk);
    const volume = isZonedMode(record?.mode) ? record : null;
    const mode = volume?.mode || '';
    const bare = isZonedMode(mode);
    const actual = disk.mounts || [];
    const systemMount = actual.some(path => !path.startsWith('/vol00/'));
    const mappedElsewhere = disk.upper?.length && mode !== 'btrfs-dmz';
    const externalOwner = systemMount || mappedElsewhere;
    const mounts = externalOwner ? actual : mountsOf(disk, volume);
    const observed = ({xfs: 'XFS', btrfs: 'Btrfs', f2fs: 'F2FS', zonefs: 'zonefs'})[disk.fstype] || disk.fstype;
    const base = {
      volumeRecord: volume, mode, mounts,
      mapped: !!volume?.mapping_active, mapping: volume?.dm, managed: !!volume,
      dmMode: mode === 'btrfs-dmz',
      bare: bare,
      mountOwner: externalOwner ? '系统或其他应用' : volume ? '本应用（/vol00 外置卷）' : '未登记',
      fileSystem: mode && !externalOwner ? fileSystemLabel(mode) : observed || '未识别',
      purpose: mountedUsage(mounts).purpose || (mounts.length ? '数据盘' : externalOwner ? '设备映射' : mode ? '外置卷' : '未登记'),
      reason: ''
    };
    const finish = (key, reason) => {
      const definition = stateDefinition(key);
      const result = Object.assign(base, {
        key: key, tone: definition.tone, label: definition.label,
        reason: reason || ''
      });
      if (key === 'broken') {
        result.label = bare ? '设备未找到'
            : '映射已失效';
      }
      result.hint = statusHint(result);
      return result;
    };

    if (externalOwner) {
      const view = finish('busy', '格式化会卸载独立数据盘并清空整盘。共享卷请先释放，系统盘需离线处理。');
      if (mounts.length) view.label = '已挂载';
      return view;
    }
    if (volume && ['invalid', 'type-mismatch', 'mismatch', 'unknown'].includes(volume.state)) {
      return finish('error', volume.message || '外置卷记录或文件系统状态异常。');
    }
    if (volume && volume.state === 'mounted' && /不是记录里的设备|来源是/.test(volume.message || '')) {
      return finish('error', volume.message);
    }
    if (disk.error) return finish('error', '后端报告：' + disk.error);
    if ((bare) && state.automountError) {
      return finish('error', '无法核对卷状态：' + state.automountError + '。请刷新后再操作。');
    }
    if (volume && volume.state === 'missing' && !mounts.length) {
      return finish('broken', volume.message || '设备未找到，请检查连接后重新识别。');
    }
    if (volume && volume.device_exists === false && !mounts.length) {
      return finish('broken', volume.message || '设备未找到，请检查连接后重新识别。');
    }
    if (mounts.length) return finish('mounted');
    if (!mode) {
      if (disk.busy) return finish('busy');
      if (disk.format === 'unmapped' || disk.state === 'unmapped') return finish('unmapped');
      return finish('unknown');
    }
    if (volume && volume.state && !['ready', 'ignored'].includes(volume.state)) {
      return finish('error', volume.message || '无法确认外置卷是否可挂载。');
    }
    return finish('ready', volume && volume.state === 'ready' ? volume.message : '');
  }

  function statusOf(disk) {
    return buildDiskView(disk);
  }

  function primaryOf(disk, status) {
    if (status.primary) return status.primary;
    const definition = stateDefinition(status.key);
    const family = statusFamily(status);
    const primary = definition.primary[family] || definition.primary.any || { type: 'detail', label: '查看详情' };
    return Object.assign({}, primary);
  }

  function actionsOf(status) {
    if (status.actions) return status.actions;
    const definition = stateDefinition(status.key);
    const family = statusFamily(status);
    const actions = (definition.actions[family] || definition.actions.any || []).slice();
    if (status.dmMode && status.mapped && status.key === 'ready') actions.unshift('release');
    return actions;
  }

  /* ------------------------------------------------------------------ */
  /* 渲染：入口                                                          */
  /* ------------------------------------------------------------------ */

  function render() {
    renderNotice();
    const data = state.data;
    if (!data) return;
    const problems = [];
    const run = (name, fn) => {
      try {
        fn(data);
      } catch (error) {
        problems.push(name + '：' + ((error && error.message) || String(error)));
        console.error('[' + name + ']', error);
      }
    };
    run('状态卡片', renderStats);
    run('概览硬盘', renderOverview);
    run('硬盘列表', renderDiskTable);
    run('环境自检', renderDeps);
    run('登记列表', renderManaged);
    run('版本', renderVersion);
    run('任务输出', renderJobLog);
    run('区带提示', renderZoneNote);
    run('问题提示', () => renderAlerts(problems));
  }

  function renderAlerts(problems) {
    const box = $('#alerts');
    if (!box) return;
    const data = state.data || {};
    const items = [];
    // 错误与任务失败优先展示，保证即使提示很多也一定在首屏。
    if (data.error) items.push({ tone: 'bad', title: '后端错误', text: data.error });
    const job = data.job;
    if (job && job.status === 'failed') {
      items.push({ tone: 'bad', title: '上次任务失败', text: job.output || '任务失败，但没有返回原因。' });
    }
    const warnings = (Array.isArray(data.warnings) ? data.warnings : []).filter(item => !backendNoise(item));
    warnings.forEach(warning => items.push({ tone: 'warn', title: '注意', text: warning }));
    (problems || []).forEach(problem => items.push({ tone: 'bad', title: '界面渲染异常', text: problem }));
    const alertHtml = item => '<div class="alert ' + esc(item.tone) + '">' +
      '<div class="alert-title">' + esc(item.title) + '</div>' +
      '<div class="alert-text">' + esc(item.text) + '</div>' +
      '</div>';
    // 提示很多时（例如链路连续告警）只直显前 6 条，其余折叠，避免把硬盘卡片挤到屏幕外。
    const shown = items.slice(0, 6);
    const rest = items.slice(6);
    box.innerHTML = shown.map(alertHtml).join('') +
      (rest.length
        ? '<details class="alert-more"><summary>还有 ' + rest.length + ' 条提示</summary>' + rest.map(alertHtml).join('') + '</details>'
        : '');
    box.hidden = items.length === 0;
  }

  /* ------------------------------------------------------------------ */
  /* 渲染：概览                                                          */
  /* ------------------------------------------------------------------ */

  function isActionable(status) {
    return ['ready', 'unmapped', 'broken', 'error', 'unknown'].includes(status.key);
  }

  function primaryClass(type) {
    if (type === 'format') return 'danger';
    if (type === 'detail') return 'secondary';
    return 'primary';
  }

  function pendingZac() {
    const entries = state.automount?.pending_zac;
    return Array.isArray(entries) ? entries : [];
  }

  function pendingZacHtml(item) {
    return '<article class="task-row"><span class="status-dot warn"></span>' +
      '<div class="task-copy"><div class="task-title">ZAC 硬盘 · 尚无块设备 ' +
      '<span class="mono">' + esc(item.port) + ' / ' + esc(item.device) + '</span></div>' +
      '<p>系统已识别 ZAC 类型，但尚未生成 /dev/sdX，暂时无法格式化或挂载。' +
      '请检查连接后点击「识别新硬盘」。</p></div></article>';
  }

  function renderStats(data) {
    const box = $('#stat-grid');
    if (!box) return;
    const disks = physicalDisks(data).concat(ordinaryDisks());
    const views = disks.map(disk => ({ disk: disk, status: statusOf(disk) }));
    const tasks = views.filter(view => isActionable(view.status));
    const mounted = views.filter(view => view.status.key === 'mounted').length;
    const errors = views.filter(view => ['broken', 'error'].includes(view.status.key)).length;
    const pending = pendingZac().length;
    const total = disks.length + pending;
    const todo = tasks.length + pending;
    const first = tasks[0];
    const title = !total ? '先识别一块硬盘' : todo ? todo + ' 项需要处理' : '暂无待处理事项';
    const subtitle = pending
      ? pending + ' 块 ZAC 硬盘尚无块设备，暂时无法挂载。'
      : !total
      ? '接入 Host-SMR 硬盘后，先做一次识别。'
      : tasks.length
        ? '下面已经按下一步操作整理好，不需要逐项翻详情。'
        : '所有硬盘都已就绪，没有待处理事项。';
    box.innerHTML = '<section class="health-card ' + (errors || pending ? 'warn' : todo ? 'info' : 'ok') + '">' +
      '<div class="health-copy"><span class="health-kicker">外置卷状态</span><h2>' + esc(title) + '</h2>' +
      '<p>' + esc(subtitle) + '</p></div>' +
      '<div class="health-side"><div class="health-metrics">' +
      '<span><strong>' + mounted + '</strong> 已挂载</span>' +
      '<span><strong>' + todo + '</strong> 待处理</span>' +
      '<span><strong>' + total + '</strong> 块硬盘</span></div>' +
      (first
        ? '<button type="button" class="btn primary" data-primary="' + esc(first.disk.serial) + '">处理第一项</button>'
        : '<button type="button" class="btn ' + (total ? 'secondary' : 'primary') + '" ' + (total ? 'data-goto="disks"' : 'data-identify') + '>' + (total ? '查看硬盘' : '识别硬盘') + '</button>') +
      '</div></section>';
  }

  function emptyStateHtml() {
    return '<div class="empty-state-inner"><span class="empty-icon" aria-hidden="true">H</span>' +
      '<h3>还没有识别到 SMR 硬盘</h3><p>接好硬盘后先识别一次，再选择格式并挂载。</p>' +
      '<div class="btn-row"><button type="button" class="btn primary" data-identify>识别新硬盘</button></div></div>';
  }

  function shortText(value, max) {
    const text = String(value || '');
    const limit = max || 18;
    return text.length <= limit ? text : text.slice(0, limit - 1) + '…';
  }

  function taskRowHtml(view) {
    const disk = view.disk;
    const status = view.status;
    const primary = primaryOf(disk, status);
    return '<article class="task-row" data-disk-row="' + esc(disk.serial) + '" data-status="' + esc(status.key) + '">' +
      '<span class="status-dot ' + esc(status.tone) + '" aria-hidden="true"></span>' +
      '<div class="task-copy"><div class="task-title">' + esc(disk.model || disk.name || '未知型号') +
      '<span class="mono">' + esc(disk.serial || '') + '</span></div>' +
      '<p>' + esc(status.label + ' · ' + status.hint) + '</p></div>' +
      '<button type="button" class="btn small ' + primaryClass(primary.type) + '" data-primary="' + esc(disk.serial) + '"' + (isBusy() ? ' disabled' : '') + '>' + esc(primary.label) + '</button></article>';
  }

  function compactDiskRowHtml(view) {
    const disk = view.disk;
    const status = view.status;
    return '<div class="compact-disk-row"><span class="status-dot ' + esc(status.tone) + '"></span>' +
      '<div><strong>' + esc(disk.model || disk.name || '未知型号') + '</strong>' +
      '<small><span class="mono">' + esc(disk.serial || '') + '</span> · ' + esc(status.purpose) + '</small></div>' +
      '<span class="badge ' + esc(status.tone) + '">' + esc(status.label) + '</span>' +
      '<button type="button" class="btn small quiet" data-detail="' + esc(disk.rowKey || disk.serial) + '">管理</button></div>';
  }

  function renderOverview(data) {
    const grid = $('#overview-disks');
    const empty = $('#overview-empty');
    if (!grid || !empty) return;
    const disks = physicalDisks(data).concat(ordinaryDisks());
    const views = disks.map(disk => ({ disk: disk, status: statusOf(disk) }));
    const tasks = views.filter(view => isActionable(view.status));
    const pending = pendingZac().map(pendingZacHtml);
    const todo = tasks.length + pending.length;
    const count = $('#task-count');
    if (count) {
      count.textContent = todo + ' 项';
      count.className = 'badge ' + (todo ? 'warn' : 'ok');
    }
    grid.innerHTML = disks.length || pending.length ? tasks.map(taskRowHtml).concat(pending).join('') : emptyStateHtml();
    empty.hidden = !disks.length || todo > 0;
    const all = $('#overview-all-disks');
    if (all) all.innerHTML = views.map(compactDiskRowHtml).concat(pending).join('') || '<p class="hint">还没有硬盘。</p>';
  }

  function diskItemHtml(disk) {
    const status = statusOf(disk);
    const primary = primaryOf(disk, status);
    const serial = disk.rowKey || disk.serial || '';
    const expanded = !!state.expanded[serial];
    const location = status.location || (status.mounts.length ? status.mounts.join('、') : status.mountOwner);
    return '<article class="disk-item ' + esc(status.tone) + '" data-disk-row="' + esc(serial) + '" data-mode="' + esc(status.mode) + '" data-status="' + esc(status.key) + '">' +
      '<div class="disk-line">' +
      '<button type="button" class="disk-identity" data-expand="' + esc(serial) + '" aria-expanded="' + (expanded ? 'true' : 'false') + '" aria-controls="disk-detail-' + esc(serial) + '">' +
      '<span class="expand-chevron" aria-hidden="true">›</span><span><strong>' + esc(disk.model || disk.name || '未知型号') + '</strong>' +
      '<small class="mono">' + esc(disk.serial || disk.name || '序列号未知') + '</small></span></button>' +
      '<span class="disk-state"><span class="status-dot ' + esc(status.tone) + '"></span><span class="badge ' + esc(status.tone) + '">' + esc(status.label) + '</span></span>' +
      '<span class="disk-capacity">' + esc(sizeText(disk.size)) + '</span>' +
      '<span class="disk-purpose"><strong>' + esc(status.purpose) + '</strong><small title="' + esc(location) + '">' + esc(location) + '</small></span>' +
      '<span class="disk-row-actions"><button type="button" class="btn small ' + primaryClass(primary.type) + '" data-primary="' + esc(serial) + '"' + (isBusy() ? ' disabled' : '') + '>' + esc(primary.label) + '</button></span>' +
      '</div>' + (expanded ? diskDetailHtml(disk, status) : '') + '</article>';
  }

  function renderDiskTable(data) {
    const box = $('#disk-table');
    if (!box) return;
    const ordinary = state.diskKind === 'ordinary';
    const disks = ordinary ? ordinaryDisks() : physicalDisks(data);
    $$('[data-kind]').forEach(button => {
      const selected = button.dataset.kind === state.diskKind;
      button.setAttribute('aria-selected', String(selected));
      button.classList.toggle('active', selected);
      const count = button.dataset.kind === 'hm' ? physicalDisks(data).length : ordinaryDisks().length;
      button.textContent = (button.dataset.kind === 'hm' ? 'HM-SMR' : '普通盘') + ' · ' + count;
    });
    $('#port-fold').hidden = ordinary;
    $('#identify-btn').hidden = ordinary;
    if (ordinary && !disks.length) {
      box.innerHTML = '<div class="empty-state compact"><p>' + esc(state.automount?.ordinary_error || '未发现普通硬盘。') + '</p></div>';
      return;
    }
    const pending = ordinary ? [] : pendingZac().map(pendingZacHtml);
    if (!disks.length && !pending.length) {
      box.innerHTML = '<div class="empty-state compact"><p>还没有识别到硬盘。点「识别新硬盘」开始扫描。</p></div>';
      return;
    }
    const rank = { error: 0, broken: 1, unmapped: 2, unknown: 4, ready: 5, busy: 6, mounted: 7 };
    const sorted = disks.slice().sort((a, b) => (rank[statusOf(a).key] || 9) - (rank[statusOf(b).key] || 9));
    box.innerHTML = sorted.map(diskItemHtml).concat(pending).join('');
  }


  function renderZoneNote() {
    const note = $('#zone-note');
    if (!note) return;
    note.hidden = !state.zoneError;
    note.textContent = state.zoneError ? '暂时读不到区带状态：' + state.zoneError : '';
  }

  /* ------------------------------------------------------------------ */
  /* 渲染：设置                                                          */
  /* ------------------------------------------------------------------ */

  function renderDeps(data) {
    const box = $('#deps-list');
    if (!box) return;
    const deps = data.dependencies;
    if (!deps || !Array.isArray(deps.items)) {
      box.innerHTML = '<p class="hint">后端没有返回依赖检查结果。</p>';
      return;
    }
    const items = deps.items;
    const missing = items.filter(item => !item.ok);
    if (!missing.length) {
      box.innerHTML = '<p class="ok-line">系统命令和 BTF 检查通过。</p>';
      return;
    }
    const missingHtml = missing.map(item => {
      const hard = item.category === 'hard';
      return '<div class="dep ' + (hard ? 'bad' : 'warn') + '">' +
        '<div class="dep-head"><span class="badge ' + (hard ? 'bad' : 'warn') + '">' + (hard ? '必须' : '兼容') + '</span>' +
        '<span class="dep-name mono">' + esc(item.name) + '</span></div>' +
        (item.suggestion ? '<div class="dep-hint">建议：' + esc(item.suggestion) + '</div>' : '') +
        '</div>';
    }).join('');
    const allHtml = items.map(item => {
      const hard = item.category === 'hard';
      return '<div class="dep-row ' + (item.ok ? 'ok' : 'bad') + '">' +
        '<span class="badge ' + (hard ? 'bad' : 'warn') + '">' + (hard ? '必须' : '兼容') + '</span>' +
        '<span class="dep-name mono">' + esc(item.name) + '</span>' +
        '<span class="dep-state">' + (item.ok ? '正常' : '缺失') + '</span>' +
        '</div>';
    }).join('');
    box.innerHTML = missingHtml +
      '<details class="fold tight"><summary>查看全部检查项（' + items.length + ' 项）</summary><div class="fold-body dep-all">' + allHtml + '</div></details>';
  }

  async function loadToolDeps() {
    const button = $('#deps-install-btn');
    const summary = $('#deps-tool-summary');
    const list = $('#deps-tools');
    button.disabled = true;
    try {
      const data = await apiFetch('api/deps-status', { cache: 'no-store' });
      state.toolDeps = data;
      button.disabled = !data.installable.length || !!depsLogTimer;
      summary.textContent = data.ok ? '环境依赖已齐全。' :
        '待补齐 ' + data.missing.join('、') + (data.installable.length ? '' : '。系统未提供 apt-get。');
      list.innerHTML = data.tools.filter(t => !t.ok || t.version || t.name.startsWith('内核头文件')).map(t =>
        '<div class="dep-row"><span class="dep-name mono">' + esc(t.name) + '</span>' +
        '<span class="badge ' + (t.ok ? 'ok' : 'warn') + '">' +
        esc(t.ok ? t.version || '已安装' : '需要 ' + t.package) + '</span></div>').join('');
    } catch (error) {
      summary.textContent = '环境检查失败：' + error.message;
    }
  }

  async function checkToolDeps() {
    await Promise.all([loadToolDeps(), refresh(true), loadFormatOptions()]);
  }

  let depsLogOffset = 0;
  let depsLogTimer = null;

  function depsConsoleParts() {
    return {
      dialog: $('#deps-console'),
      log: $('#deps-console-log'),
      state: $('#deps-console-state'),
      close: $('#deps-console-close')
    };
  }

  async function pollDepsLog() {
    const parts = depsConsoleParts();
    if (!parts.log) return;
    try {
      const data = await apiFetch('api/deps-log?offset=' + depsLogOffset, { cache: 'no-store' });
      if (data && typeof data.offset === 'number') depsLogOffset = data.offset;
      if (data && data.text) {
        /* 只有本来就停在底部时才跟着滚，避免用户往上翻时被拽回去。 */
        const stick = parts.log.scrollTop + parts.log.clientHeight >= parts.log.scrollHeight - 30;
        parts.log.textContent += data.text;
        if (stick) parts.log.scrollTop = parts.log.scrollHeight;
      }
    } catch (_) {
      /* 读不到就等下一轮，不影响主请求 */
    }
  }

  function startDepsConsole() {
    const parts = depsConsoleParts();
    depsLogOffset = 0;
    if (parts.log) parts.log.textContent = '';
    if (parts.state) parts.state.textContent = '开始执行：命令会在执行前出现，输出实时追加。';
    if (parts.close) parts.close.disabled = true;
    if (parts.dialog && !parts.dialog.open) parts.dialog.showModal();
    if (depsLogTimer) clearInterval(depsLogTimer);
    depsLogTimer = setInterval(pollDepsLog, 700);
  }

  async function stopDepsConsole(summary) {
    if (depsLogTimer) {
      clearInterval(depsLogTimer);
      depsLogTimer = null;
    }
    await pollDepsLog();
    const parts = depsConsoleParts();
    if (parts.state) parts.state.textContent = summary || '完成。';
    if (parts.close) parts.close.disabled = false;
  }


  async function installToolDeps() {
    const packages = state.toolDeps?.installable || [];
    if (isBusy() || !packages.length || depsLogTimer) return;
    if (!await askConfirm({
      title: '补齐环境依赖',
      body: '将使用系统软件源安装 ' + packages.join('、') +
        '。必要时会更新软件包索引。请保持网络连接，安装期间不要关机。',
      okLabel: '开始安装'
    })) return;
    $('#deps-install-btn').disabled = true;
    startDepsConsole();
    try {
      const result = await postJSON('api/deps-install', {});
      const summary = result.ok ? '依赖已补齐。' : '仍缺少 ' + result.missing.join('、') + '，请查看安装日志。';
      await stopDepsConsole(summary);
      setNotice(summary, result.ok ? 'ok' : 'warn');
    } catch (error) {
      await stopDepsConsole('安装失败：' + error.message);
      setNotice(error.message, 'bad');
    }
    await checkToolDeps();
  }

  function renderManaged(data) {
    const box = $('#managed-list');
    const counter = $('#managed-count');
    if (!box) return;
    const list = volumeRecords().filter(v => v && isZonedMode(v.mode));
    if (counter) counter.textContent = list.length + ' 块';
    if (!list.length) {
      box.innerHTML = '<p class="empty-state compact"><p>还没有登记硬盘。在「硬盘」页格式化或登记挂载后会出现在这里。</p></p>';
      return;
    }
    const disks = physicalDisks(data).concat(ordinaryDisks());
    box.innerHTML = list.map(record => {
      const disk = disks.find(item => item.serial === record.serial);
      const volume = record;
      const mode = modeLabel(record.mode);
      const mounts = mountsOf(disk || { serial: record.serial }, volume);
      const detail = mounts.length ? '已挂载 ' + mounts.join('、') : (disk ? '已连接' : '未连接');
      return '<div class="row compact">' +
        '<div class="row-info">' +
          '<div class="row-title mono">' + esc(record.serial || '未知序列号') + '</div>' +
          '<div class="row-desc">' + esc(mode) + ' · ' + esc(detail) + '</div>' +
        '</div>' +
        '<span class="badge ' + (disk ? 'ok' : 'muted') + '">' + (disk ? '在线' : '不在线') + '</span>' +
      '</div>';
    }).join('');
  }

  function renderVersion(data) {
    const backendVersion = data.version ? String(data.version) : '';
    const version = PACKAGE_VERSION || backendVersion;
    const label = version ? '版本 ' + version : '版本未知';
    const chip = $('#version-chip');
    const footer = $('#version');
    const about = $('#about-version');
    if (chip) chip.textContent = version ? 'v' + version : '版本未知';
    if (footer) footer.textContent = label;
    if (about) about.textContent = version || '未知';
  }

  function renderJobLog(data) {
    const box = $('#job-log');
    if (!box) return;
    const job = data.job;
    if (!job) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const text = String(job.output || '').trim();
    const brief = text.split('\n')[0];
    const shortBrief = brief.length > 48 ? brief.slice(0, 47) + '…' : brief;
    const summary = $('#job-log-summary');
    if (summary) {
      if (job.status === 'failed') summary.textContent = '上次任务失败：' + (shortBrief || '没有返回原因');
      else if (job.status === 'running') summary.textContent = '任务执行中：' + (shortBrief || '请稍候');
      else summary.textContent = '上次任务完成' + (shortBrief ? '：' + shortBrief : '');
    }
    const output = $('#job-output');
    if (output) output.textContent = text || '（没有输出）';
  }

  /* ------------------------------------------------------------------ */
  /* 渲染：硬盘详情弹窗                                                  */
  /* ------------------------------------------------------------------ */

  function detailFieldHtml(label, value, mono) {
    return '<div class="detail-field"><span>' + esc(label) + '</span><strong' + (mono ? ' class="mono"' : '') + '>' + esc(value || '—') + '</strong></div>';
  }

  function diskZoneHtml(disk) {
    const zone = state.zone[disk.serial];
    if (!zone) return '';
    const values = [['区带总数', zone.zones], ['随机区（空闲/总）', zone.random], ['顺序区（空闲/总）', zone.sequential]];
    if (zone.cache) values.push(['缓存区（空闲/总）', zone.cache]);
    return '<div class="zone-inline"><div class="detail-subhead"><strong>区带状态</strong><span class="mono">' + esc(zone.name || '') + '</span></div>' +
      '<div class="detail-grid">' + values.map(row => detailFieldHtml(row[0], row[1], true)).join('') + '</div>' +
      '<div class="btn-row"><button type="button" class="btn small" data-reclaim="' + esc(disk.serial) + '"' + (isBusy() ? ' disabled' : '') + '>清理空闲区带</button><span class="hint">增加磁盘读写，不删除文件。</span></div></div>';
  }

  function diskActionsHtml(disk, status) {
    const primary = primaryOf(disk, status);
    const actions = actionsOf(status).slice();
    if (!disk.ordinary && disk.serial && disk.name && !actions.includes('format')) actions.push('format');
    return mappingButtons(disk, status) + actions.map(type => {
      let disabled = isBusy();
      let reason = '';
      if (type === 'release' && (status.mounts.length || !status.mapped)) {
        disabled = true;
        reason = status.mounts.length ? '请先解除链接，再解除映射。' : '当前没有可解除的活动映射。';
      }
      const style = type === 'format' ? 'danger' : type === primary.type ? primaryClass(type) : 'secondary';
      return '<button type="button" class="btn ' + style + '" data-act="' + esc(type) + '" data-serial="' + esc(disk.serial) + '"' +
        (disabled ? ' disabled' : '') + (reason ? ' title="' + esc(reason) + '"' : '') + '>' + esc(DISK_ACTION_LABELS[type] || type) + '</button>';
    }).join('');
  }

  function diskDetailHtml(disk, status) {
    const serial = disk.rowKey || disk.serial || '';
    const rows = [
      ['型号', disk.model || '未知', false], ['序列号', disk.serial || '未知', true],
      ['容量', sizeText(disk.size), false], ['设备', disk.name ? '/dev/' + disk.name : '—', true]
    ];
    if (status.dmMode) {
      rows.push(['映射', status.mapping ? status.mapping + '（dm-zoned）' : '未映射', true]);
    }
    if (disk.upper?.length) rows.push(['上层设备', disk.upper.join('、'), true]);
    if (disk.ordinary && disk.pttype) rows.push(['分区表', disk.pttype === 'dos' ? 'MBR' : disk.pttype.toUpperCase(), false]);
    rows.push(['文件系统', status.fileSystem, false]);
    rows.push(['挂载点', status.mounts.length ? status.mounts.join('、') : '未挂载', true]);
    const volumeOptions = status.volumeRecord && status.volumeRecord.mounted
      ? (status.volumeRecord.options || '') : '';
    if (volumeOptions) rows.push(['挂载参数', volumeOptions, true]);
    rows.push(['管理方式', status.mountOwner, false]);
    rows.push(['当前状态', status.label, false]);
    const volume = status.volumeRecord;
    const source = volume ? 'volumes.json' : '无格式记录';
    const raw = [
      ['记录来源', source], ['后端状态', disk.state || '—'],
      ['外置卷检测', volume ? (volume.state || '—') : '不适用'],
      ['实际设备', volume?.device || disk.id || '/dev/' + disk.name],
      ['挂载参数', volume && volume.options ? volume.options : '—'],
      ['检测说明', volume && volume.message ? volume.message : status.hint]
    ];
    return '<div class="disk-expand" id="detail-' + esc(serial) + '" data-detail-panel="' + esc(serial) + '">' +
      '<div class="detail-status ' + esc(status.tone) + '"><strong>' + esc(status.label) + '</strong><p>' + esc(status.hint) + '</p></div>' +
      '<div class="detail-grid">' + rows.map(row => detailFieldHtml(row[0], row[1], row[2])).join('') + '</div>' +
      diskZoneHtml(disk) +
      '<details class="raw-details"><summary>原始状态与排障信息</summary><div class="raw-grid">' +
      raw.map(row => '<div><span>' + esc(row[0]) + '</span><span>' + esc(row[1]) + '</span></div>').join('') +
      '</div></details>' +
      '<div class="detail-actions"><span>可用操作</span><div class="btn-row">' + diskActionsHtml(disk, status) + '</div></div>' +
      '</div>';
  }


  async function waitForJob(label) {
    const started = state.busyStart || Date.now();
    const deadline = started + POLL_LIMIT;
    let idle = 0;
    while (Date.now() < deadline) {
      await sleep(POLL_INTERVAL);
      let next = null;
      try {
        next = await fetchState();
      } catch (_) {
        next = null;
      }
      if (!next) continue;
      state.data = next;
      state.loading = false;
      render();
      const job = next.job;
      if (job && job.status === 'running') {
        idle = 0;
        continue;
      }
      if (job && job.status !== 'running') return job;
      idle += 1;
      if (idle >= 2) return null;
    }
    throw new Error(label + '超过 5 分钟仍未结束，请刷新页面查看结果。');
  }

  async function act(payload) {
    if (isBusy()) return;
    const label = ACTION_LABELS[payload.action] || '操作';
    beginBusy(label + '：正在执行');
    try {
      await postJSON('api/action', payload);
      const job = await waitForJob(label);
      await refresh(true);
      if (job && job.status === 'failed') {
        setNotice(job.output || label + '失败。', 'bad');
      } else if (payload.action === 'identify' && pendingZac().length) {
        setNotice('发现 ' + pendingZac().length + ' 块尚无块设备的 ZAC 硬盘，请查看硬盘页。', 'warn');
      } else if (job && job.status === 'done') {
        setNotice(label + '完成' + (job.output ? '：' + job.output : '。'), 'ok');
      } else {
        setNotice(label + '已提交，界面已刷新。', 'ok');
      }
    } catch (error) {
      setNotice(error.message, 'bad');
      try {
        await refresh(true);
      } catch (_) {
        /* 刷新失败时保留上面的错误提示 */
      }
    } finally {
      endBusy();
    }
  }

  function findDisk(serial) {
    const disks = physicalDisks(state.data).concat(ordinaryDisks());
    return disks.find(item => (item.rowKey || item.serial) === serial) || null;
  }

  async function runDiskAction(type, serial) {
    const disk = findDisk(serial || (state.disk && state.disk.serial));
    if (!disk || isBusy()) return;
    if (type === 'format') return openFormat(disk);
    if (type === 'adopt') return adoptVolume(disk);
    if (type === 'remount') return remountVolume(disk);
    if (type === 'release') return releaseMapping(disk);
    if (type === 'identify') return act({ action: 'identify' });
    if (type === 'unmount') return unlinkDisk(disk);
    if (type === 'mount') return mountZonedVolume(disk, 'mount');
  }

  function unmountFailure(raw, mountpoint) {
    const reason = String(raw || '后端没有返回原因。');
    if (/busy|ebusy|占用|仍在使用|resource busy/i.test(reason)) {
      return {
        message: '解除链接失败：仍有进程占用 ' + mountpoint + '。请关闭访问该目录的应用、终端和文件共享后重试。',
        sub: '后端原始原因：' + reason
      };
    }
    return {
      message: '解除链接失败：' + reason,
      sub: '目标：' + mountpoint + '。空间仍按已挂载处理，请根据上面的原始原因排障后重试。'
    };
  }

  async function verifyUnlinked(serial) {
    for (let attempt = 0; attempt < 6; attempt += 1) {
      if (attempt) await sleep(POLL_INTERVAL);
      await refresh(true);
      const disk = findDisk(serial);
      if (!disk) return { verified: false, reason: '硬盘已经不在设备列表中，无法核实挂载状态。' };
      const status = statusOf(disk);
      if (isZonedMode(status.mode)) {
        const volume = status.volumeRecord;
        if (!state.automountError && volume && volume.mounted === false && volume.state !== 'mounted' && !status.mounts.length) {
          return { verified: true, status: status };
        }
      } else if (!status.mounts.length) {
        return { verified: true, status: status };
      }
    }
    return { verified: false, reason: '多次刷新后目标仍在挂载。' };
  }

  async function unlinkDisk(disk) {
    if (isBusy()) return;
    let status = statusOf(disk);
    if (!status.mounts.length) {
      setNotice('这块盘当前没有挂载，无需解除链接。', 'info');
      return;
    }
    const mountpoint = status.mounts[0];
    /* 操作前先重读，避免拿着几秒前的状态卸载错误目标。 */
    beginBusy('正在核对 ' + disk.serial + ' 的挂载状态');
    try {
      await refresh(true);
    } catch (error) {
      endBusy();
      setNotice('解除链接前无法核对状态：' + error.message, 'bad');
      return;
    }
    endBusy();
    disk = findDisk(disk.serial);
    if (!disk) {
      setNotice('硬盘已经不在列表中，未执行解除链接。', 'bad');
      return;
    }
    status = statusOf(disk);
    if (!status.mounts.length) {
      setNotice('挂载状态已变化：这块盘现在已经解除链接。', 'ok');
      return;
    }
    const confirmed = await askConfirm({
      title: '解除链接',
      body: '目标：' + status.mounts.join('、') + '。请先关闭正在访问该目录的应用、终端和文件共享，并暂停文件操作。继续后系统会执行卸载；界面会再次核对挂载状态，占用或卸载错误会原样显示。',
      okLabel: '确认已停止访问，解除链接',
      danger: true
    });
    if (!confirmed) return;
    beginBusy('正在解除链接 ' + disk.serial);
    let result = null;
    let requestError = null;
    try {
      result = await postJSON('api/format-mount', { serial: disk.serial, action: 'unmount' });
    } catch (error) {
      requestError = error;
    }
    let verification;
    try {
      /* 即使请求超时/报错也复查，不能把“已卸载但响应丢失”误报成仍挂载。 */
      verification = await verifyUnlinked(disk.serial);
    } catch (error) {
      verification = { verified: false, reason: '卸载后无法读取状态：' + error.message };
    }
    if (verification.verified) {
      if (requestError) {
        setNotice('已核实解除链接，但后端请求返回了错误。', 'warn', '原始原因：' + requestError.message + '；复查确认 ' + mountpoint + ' 已不在挂载表中。');
      } else {
        setNotice((result && result.message) || '已解除链接。', 'ok', '已重新核对：' + mountpoint + ' 不再挂载。');
      }
    } else {
      const raw = requestError ? requestError.message : verification.reason;
      const failure = unmountFailure(raw, mountpoint);
      setNotice(failure.message, 'bad', failure.sub);
    }
    endBusy();
  }

  /* 把已挂载的外置卷挪到 /vol00 下另一个目录名，数据不动，只换挂载点。 */
  async function remountVolume(disk) {
    const status = statusOf(disk);
    const current = (status.mounts && status.mounts[0]) || '';
    const suggestion = current.split('/').pop() || '';
    const answer = window.prompt(
      '新的挂载目录名（会挂到 /vol00/<名字>，只改目录名，不动数据）：',
      suggestion);
    if (answer === null) return;
    const name = String(answer).trim();
    if (!name) {
      setNotice('挂载目录名不能为空。', 'bad');
      return;
    }
    if (name === suggestion) return;
    beginBusy('正在修改挂载点');
    try {
      const result = await postJSON('api/format-mount', {
        action: 'remount', serial: disk.serial, mount_name: name
      });
      await refresh(true);
      setNotice((result && result.message) || '挂载点已更新。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
      try { await refresh(true); } catch (_) { /* 保留错误 */ }
    } finally {
      endBusy();
    }
  }

  async function adoptVolume(disk) {
    if (isBusy()) return;
    const status = statusOf(disk);
    const where = status.mounts[0] || '';
    const confirmed = await askConfirm({
      title: '登记此挂载',
      body: '把 ' + (disk.serial || '这块盘') + ' 当前的挂载（' + where + '）登记为外置卷，' +
        '之后就能在这里挂载、解除链接和格式化。只读取实际的文件系统和挂载点，' +
        '不会挂载、卸载或格式化任何东西。',
      okLabel: '登记',
      danger: false
    });
    if (!confirmed) return;
    beginBusy('正在登记 ' + (disk.serial || '硬盘'));
    try {
      const result = await postJSON('api/format-mount',
        { serial: disk.serial, action: 'adopt' });
      endBusy();
      await refresh(true);
      setNotice((result && result.message) || '已登记。', 'ok',
        '现在可以对该卷挂载、解除链接或格式化了。');
    } catch (error) {
      endBusy();
      setNotice('登记失败：' + error.message, 'bad');
    }
  }

  async function mountZonedVolume(disk, action) {
    beginBusy('正在挂载 ' + (disk.serial || '硬盘'));
    let result;
    try {
      result = await postJSON('api/format-mount', { serial: disk.serial, action: action });
      await refresh(true);
      const fresh = findDisk(disk.serial);
      const status = fresh ? statusOf(fresh) : null;
      if (!status || !status.mounts.length) {
        throw new Error('挂载命令已返回，但复查时仍未看到挂载点。');
      }
      setNotice((result && result.message) || '挂载完成。', 'ok', '已核实挂载点：' + status.mounts.join('、'));
    } catch (error) {
      setNotice('挂载失败：' + error.message, 'bad', '后端原始原因已保留；未把未核实的操作显示为成功。');
      try { await refresh(true); } catch (_) { /* 保留原始错误 */ }
    } finally {
      endBusy();
    }
  }


  async function releaseMapping(disk) {
    const confirmed = await askConfirm({
      title: '解除映射',
      body: '解除映射后盘上的数据还在，下次挂载时会自动恢复映射。确定解除？',
      okLabel: '解除映射',
      danger: true
    });
    if (!confirmed) return;
    const dialog = $('#disk-dialog');
    if (dialog && dialog.open) dialog.close();
    beginBusy('正在解除映射');
    try {
      await postJSON('api/format-mount', { serial: disk.serial, action: 'release' });
      await refresh(true);
      await refreshZoned();
      setNotice('映射已解除，下次挂载时会自动恢复。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
      endBusy();
      return;
    }
    endBusy();
  }

  async function reclaimZones(serial) {
    if (isBusy()) return;
    const zone = state.zone[serial];
    if (!zone) return;
    const confirmed = await askConfirm({
      title: '清理区带',
      body: '对 ' + serial + '（' + (zone.name || '映射') + '）启动区带回收？回收会增加磁盘读写，不会删除文件。',
      okLabel: '开始清理',
      danger: false
    });
    if (!confirmed) return;
    beginBusy('正在提交区带清理');
    try {
      const result = await postJSON('api/zoned-status', { serial: serial });
      await refreshZoned();
      await refresh(true);
      setNotice((result && result.mapping ? result.mapping : '映射') + ' 已提交后台清理，稍后刷新查看区带计数。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
    } finally {
      endBusy();
    }
  }

  async function openPortDialog() {
    if (isBusy()) return;
    const button = $('#port-identify-btn');
    const select = $('#port-select');
    const submit = $('#port-submit');
    if (!select || !submit) return;
    if (button) button.disabled = true;
    beginBusy('正在读取 SATA 端口');
    try {
      const data = await apiFetch('api/port-identify', { cache: 'no-store' });
      const ports = Array.isArray(data && data.ports) ? data.ports : [];
      select.replaceChildren(new Option('请选择端口', ''));
      ports.forEach(port => {
        const label = [port.controller, port.ata || port.id].filter(Boolean).join(' · ') + (port.occupied ? '（已有设备）' : '');
        const option = new Option(label, String(port.id));
        option.disabled = !!port.occupied;
        select.append(option);
      });
      submit.disabled = true;
      endBusy();
      if (!ports.length) {
        setNotice('没有找到可用的 SATA 端口。', 'bad');
        return;
      }
      const dialog = $('#port-dialog');
      if (dialog && !dialog.open) dialog.showModal();
      if (dialog) dialog.focus();
    } catch (error) {
      endBusy();
      setNotice(error.message, 'bad');
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function submitPort(event) {
    event.preventDefault();
    const select = $('#port-select');
    const port = select ? select.value : '';
    if (!port || isBusy()) return;
    const dialog = $('#port-dialog');
    if (dialog && dialog.open) dialog.close();
    beginBusy('正在对端口执行识别');
    try {
      const data = await postJSON('api/port-identify', { port: port });
      await refresh(true);
      const disks = Array.isArray(data && data.disks) ? data.disks : [];
      if (disks.length) {
        setNotice('已识别 Host-SMR：' + disks.map(name => '/dev/' + name).join('、'), 'ok');
      } else if (data && data.evidence) {
        setNotice('检测到 ZAC 签名，但硬盘仍未通过识别。', 'bad');
      } else {
        setNotice('这次复位没有检测到新的 ZAC 签名。', 'bad');
      }
    } catch (error) {
      setNotice(error.message, 'bad');
    } finally {
      endBusy();
    }
  }

  /* 格式化用途：五种模式单选卡片。可用性来自 api/format-options（后端探测本机
     的 mkfs 工具与版本），读不到时退回内置文案并把模式全部置灰。 */

  function formatModes() {
    if (state.disk?.ordinary) return state.ordinaryOptions;
    return Array.isArray(state.formatOptions) && state.formatOptions.length
      ? state.formatOptions : FALLBACK_FORMAT_MODES;
  }

  function formatModeInfo(mode) {
    return formatModes().find(item => item && item.id === mode) || null;
  }

  function orderedFormatModes() {
    return formatModes().slice().sort((left, right) => {
      const leftIndex = FORMAT_MODE_ORDER.indexOf(left.id);
      const rightIndex = FORMAT_MODE_ORDER.indexOf(right.id);
      return (leftIndex < 0 ? 99 : leftIndex) - (rightIndex < 0 ? 99 : rightIndex);
    });
  }

  function pickFormatMode(preferred) {
    const usable = mode => {
      const info = formatModeInfo(mode);
      return info && info.available !== false ? mode : '';
    };
    const firstUsable = orderedFormatModes().find(item => item.available !== false);
    return usable(preferred) || usable(state.formatRecommended) ||
      usable(DEFAULT_FORMAT_MODE) || (firstUsable ? firstUsable.id : '');
  }

  async function loadFormatOptions() {
    try {
      const data = await apiFetch('api/format-options', { cache: 'no-store' });
      const modes = data && Array.isArray(data.modes) ? data.modes : [];
      state.ordinaryOptions = data.ordinary || [];
      state.formatOptions = modes.length ? modes : FALLBACK_FORMAT_MODES;
      state.formatRecommended = (data && data.recommended) || DEFAULT_FORMAT_MODE;
      state.formatError = (data && data.error) || '';
    } catch (error) {
      state.ordinaryOptions = [];
      state.formatOptions = FALLBACK_FORMAT_MODES;
      state.formatError = error.message;
    }
    const current = formatModeInfo(state.formatMode);
    if (!current || current.available === false) {
      state.formatMode = pickFormatMode(state.formatMode);
    }
    renderFormatModes();
    syncFormatMode();
  }

  function ensureFormatOptions() {
    if (state.formatOptions && (!state.disk?.ordinary || state.ordinaryOptions.length)) return;
    loadFormatOptions().catch(() => {
      /* 已退回内置文案，界面不会空白 */
    });
  }

  function renderFormatModes() {
    const box = $('#format-modes');
    if (!box) return;
    const recommended = state.disk?.ordinary ? 'ext4' : state.formatRecommended || DEFAULT_FORMAT_MODE;
    const visible = orderedFormatModes();
    if (visible.length && !visible.some(item => item.id === state.formatMode)) {
      const preferred = visible.find(item => item.id === recommended && item.available !== false)
        || visible.find(item => item.available !== false) || visible[0];
      state.formatMode = preferred.id;
    }
    box.innerHTML = visible.map(item => {
      const selected = item.id === state.formatMode;
      const disabled = item.available === false;
      const badge = selected ? '<span class="badge accent">已选</span>'
        : disabled ? '<span class="badge muted">不可用</span>'
          : item.id === recommended ? '<span class="badge info">推荐</span>' : '';
      const classes = 'format-mode' + (selected ? ' selected' : '') + (disabled ? ' disabled' : '');
      return '<button type="button" class="' + classes + '"' +
        ' role="radio" aria-checked="' + (selected ? 'true' : 'false') + '"' +
        ' data-format-mode="' + esc(item.id) + '"' +
        (disabled ? ' disabled' : '') + '>' +
        '<span class="format-mode-head">' +
          '<span class="format-mode-name">' + esc(item.label || item.id) + '</span>' +
          badge +
        '</span>' +
        '<span class="format-mode-desc">' + esc(item.desc || '') + '</span>' +
        (item.perf ? '<span class="format-mode-perf">' + esc(item.perf) + '</span>' : '') +
        (item.warning ? '<span class="format-mode-warn">风险：' + esc(item.warning) + '</span>' : '') +
        (disabled ? '<span class="format-mode-reason">' + esc(item.reason || '当前不可用。') + '</span>' : '') +
      '</button>';
    }).join('');
    const note = $('#format-modes-note');
    if (note) {
      if (state.disk?.ordinary && !state.ordinaryOptions.length) note.textContent = '正在检查普通盘格式化工具，请稍后重试。';
      else if (state.formatError) note.textContent = '没能读到本机的格式化能力：' + state.formatError;
      else if (!state.formatMode) note.textContent = '没有可用的格式化方式，请检查系统中的格式化工具。';
      else note.textContent = '外置卷默认挂载到 /vol00/<型号>_<序列号>，可自定义目录名。';
    }
  }

  function selectFormatMode(mode) {
    const info = formatModeInfo(mode);
    if (!info || info.available === false) return;
    state.formatMode = mode;
    renderFormatModes();
    syncFormatMode();
  }

  function syncFormatMode() {
    const submit = $('#format-submit');
    if (!submit) return;
    const short = PLAIN_LABELS[state.formatMode] || FORMAT_MODE_SHORT[state.formatMode];
    submit.textContent = short ? '清空并格式化为 ' + short : '清空并格式化';
    const info = formatModeInfo(state.formatMode);
    submit.title = info && info.label ? info.label : '';
    const field = $('#format-mount-field');
    if (field) {
      const external = isZonedMode(state.formatMode);
      field.hidden = !external;
      const input = $('#format-mount-name');
      if (input && !external) input.value = '';
    }
    syncFormatConfirm();
  }

  function syncFormatConfirm() {
    const input = $('#format-confirm');
    const submit = $('#format-submit');
    if (!input || !submit) return;
    submit.disabled = !state.disk || !state.disk.serial || !formatModeInfo(state.formatMode)?.available || input.value !== state.disk.serial || isBusy();
  }

  function openFormat(disk, preset) {
    if (!disk) return;
    state.disk = disk;
    const nameField = $('#format-mount-name');
    if (nameField) nameField.value = '';
    const target = $('#format-target');
    if (target) target.textContent = [disk.model || disk.name || '未知型号', disk.serial || '序列号未知', sizeText(disk.size)].join(' · ');
    const mounts = statusOf(disk).mounts;
    state.formatMounts = mounts.slice();
    if (target && mounts.length) {
      target.textContent += ' · 确认后先卸载 ' + mounts.join('、') + '，再清空整盘。卸载失败将停止。';
    }
    if (target && disk.ordinary && disk.blocked) {
      target.textContent += ' 整盘格式化可能导致系统无法启动或整个阵列丢失。';
    }
    if (target && (!disk.ordinary || state.automount?.mappings?.[disk.name]?.length)) {
      target.textContent += ' 单盘 linear 或 zoned 映射会一并删除。';
      if (!disk.ordinary && mounts.some(m => /^\/vol[1-9]\d*$/.test(m))) {
        target.textContent += ' 本版本不会删除飞牛存储空间登记，请先在存储管理中处理登记。';
      }
    }
    // 预设优先（表格/详情页入口），否则沿用这块盘现有的模式，最后用推荐项。
    const wanted = preset || statusOf(disk).mode || (disk.ordinary ? 'ext4' : '');
    state.formatMode = pickFormatMode(wanted);
    renderFormatModes();
    syncFormatMode();
    const input = $('#format-confirm');
    if (input) input.value = '';
    syncFormatConfirm();
    const dialog = $('#format-dialog');
    if (dialog) {
      if (dialog.open) dialog.close();
      dialog.showModal();
      dialog.focus();
    }
    // 可用性是后端探测的：先按现有数据渲染，再在后台读一次真实能力。
    ensureFormatOptions();
    setTimeout(() => {
      // 卡片加风险提示比较高：内容超出一屏时先让用户看到顶部（风险提示与
      // 五种模式），只把焦点给弹窗本身，不再把焦点滚到最下面的输入框。
      if (dialog && dialog.scrollHeight > dialog.clientHeight + 4) {
        dialog.focus();
        dialog.scrollTop = 0;
        return;
      }
      const field = $('#format-confirm');
      if (field) field.focus();
    }, 50);
  }

  async function submitFormat(event) {
    event.preventDefault();
    const disk = state.disk;
    if (!disk) return;
    const input = $('#format-confirm');
    const value = input ? input.value : '';
    if (value !== disk.serial) return;
    if (isBusy()) return;
    const mode = state.formatMode;
    const info = formatModeInfo(mode);
    if (!mode || !info) {
      setNotice('请选择格式化用途。', 'bad');
      return;
    }
    if (info.available === false) {
      setNotice(info.reason || '所选格式化方式当前不可用。', 'bad');
      return;
    }
    const dialog = $('#format-dialog');
    if (dialog && dialog.open) dialog.close();
    beginBusy('正在格式化 ' + (disk.serial || '硬盘'));
    try {
      const mountField = $('#format-mount-name');
      const mountName = mountField && mountField.value.trim();
      const result = await postJSON('api/initialize-selected', {
        serial: disk.serial,
        device: disk.name,
        model: disk.model,
        mode: mode,
        confirm: value,
        confirmed_mounts: state.formatMounts,
        mount_name: mountName || undefined
      });
      await refresh(true);
      setNotice((result && result.message) || '格式化完成。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
      try {
        await refresh(true);
      } catch (_) {
        /* 保留错误提示 */
      }
    } finally {
      endBusy();
      try {
        render();
      } catch (_) {
        /* 渲染区已各自兜底 */
      }
    }
  }

  function openDisk(serial) {
    if (!findDisk(serial)) {
      setNotice('这块硬盘已经不在列表里了，请先刷新。', 'bad');
      return;
    }
    // 已经展开就收起：详情入口本身就是开关，否则点了没法关掉。
    state.diskKind = findDisk(serial).ordinary ? 'ordinary' : 'hm';
    if (state.expanded[serial] && state.tab === 'disks') {
      toggleDisk(serial);
      return;
    }
    state.expanded[serial] = true;
    if (state.tab !== 'disks') setTab('disks');
    else render();
    requestAnimationFrame(() => {
      const panel = $$('[data-detail-panel]').find(el => el.dataset.detailPanel === serial);
      if (panel) panel.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    });
  }

  function toggleDisk(serial) {
    state.expanded[serial] = !state.expanded[serial];
    render();
  }

  async function runPrimary(serial) {
    const disk = findDisk(serial);
    if (!disk || isBusy()) return;
    const primary = primaryOf(disk, statusOf(disk));
    if (primary.type === 'detail') return openDisk(serial);
    return runDiskAction(primary.type, serial);
  }


  async function manualRefresh() {
    if (isBusy()) return;
    const button = $('#refresh-btn');
    if (button) button.disabled = true;
    setNotice('正在刷新列表…', 'info');
    try {
      await refresh(true);
      await refreshZoned();
      setNotice('已刷新。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function refreshZoned() {
    try {
      const data = await apiFetch('api/zoned-status', { cache: 'no-store' });
      state.zone = data && data.disks && typeof data.disks === 'object' ? data.disks : {};
      state.zoneError = '';
    } catch (error) {
      state.zone = {};
      state.zoneError = error.message;
    }
    renderZoneNote();
    try {
      render();
    } catch (_) {
      /* 各区块已独立兜底 */
    }
  }

  async function loadUSB() {
    if (state.usbBusy) return;
    const button = $('#usb-scan-btn');
    const list = $('#usb-scan-list');
    const summary = $('#usb-summary');
    if (!list || !summary) return;
    state.usbBusy = true;
    if (button) button.disabled = true;
    summary.textContent = '扫描中…';
    try {
      const data = await apiFetch('api/usb-scan', { cache: 'no-store' });
      const controllers = Array.isArray(data && data.usb_controllers) ? data.usb_controllers : [];
      const devices = Array.isArray(data && data.usb_devices) ? data.usb_devices : [];
      summary.textContent = controllers.length + ' 个 USB 主控，' + devices.length + ' 个外接 USB 设备';
      const rows = [];
      controllers.forEach(controller => {
        const hubs = (Array.isArray(controller.root_hubs) ? controller.root_hubs : []).map(hub => {
          return esc(hub.name) + (hub.speed_mbps ? '（' + esc(hub.speed_mbps) + ' Mb/s）' : '');
        }).join(' · ');
        rows.push('<div class="row compact"><div class="row-info">' +
          '<div class="row-title">USB 主控 <span class="mono">' + esc(String(controller.path || '').split('/').pop()) + '</span></div>' +
          '<div class="row-desc">' + (hubs || '—') + '</div></div></div>');
      });
      devices.forEach(device => {
        const disks = (Array.isArray(device.disks) ? device.disks : []).map(disk => {
          return '/dev/' + disk.name + (disk.model ? ' ' + disk.model : '') + '（' + (disk.zoned || '分区式能力未知') + '）';
        });
        const parts = [device.port, USB_STATUS[device.status] || device.status]
          .concat(Array.isArray(device.drivers) ? device.drivers : [], disks)
          .filter(Boolean)
          .map(part => esc(part));
        rows.push('<div class="row compact"><div class="row-info">' +
          '<div class="row-title">' + esc(device.product || 'USB 设备') + ' <span class="mono">' + esc(device.vid_pid || '') + '</span></div>' +
          '<div class="row-desc">' + parts.join(' · ') + '</div></div></div>');
      });
      if (!devices.length) {
        rows.push('<div class="empty-state compact"><p>没有发现外接 USB 设备。插上硬盘盒后再扫描。</p></div>');
      }
      list.innerHTML = rows.join('');
      state.usbLoaded = true;
      state.usbError = '';
    } catch (error) {
      summary.textContent = 'USB 扫描失败';
      state.usbError = error.message;
      list.innerHTML = '<div class="alert bad"><div class="alert-title">无法读取 USB 状态</div><div class="alert-text">' + esc(error.message) + '</div></div>';
    } finally {
      state.usbBusy = false;
      if (button) button.disabled = false;
    }
  }

  /* ------------------------------------------------------------------ */
  /* 二次确认                                                            */
  /* ------------------------------------------------------------------ */

  function askConfirm(options) {
    if (state.ask) return Promise.resolve(false);
    return new Promise(resolve => {
      state.ask = resolve;
      const title = $('#ask-title');
      const body = $('#ask-body');
      const okButton = $('#ask-ok');
      if (title) title.textContent = options.title || '确认';
      if (body) {
        body.textContent = options.body || '';
        body.className = options.tone === 'warn' ? 'warn-note' : 'danger-note';
      }
      if (okButton) {
        okButton.textContent = options.okLabel || '继续';
        okButton.className = 'btn ' + (options.danger === false ? 'primary' : 'danger');
      }
      const dialog = $('#ask');
      if (dialog && !dialog.open) dialog.showModal();
      if (dialog) dialog.focus();
    });
  }

  function closeAsk(result) {
    const dialog = $('#ask');
    if (dialog && dialog.open) dialog.close();
    const resolve = state.ask;
    state.ask = null;
    if (resolve) resolve(result);
  }

  /* ------------------------------------------------------------------ */
  /* 标签页                                                              */
  /* ------------------------------------------------------------------ */

  function setTab(name, silent) {
    if (!TABS.includes(name)) name = 'overview';
    state.tab = name;
    $$('[data-tab]').forEach(button => {
      const selected = button.dataset.tab === name;
      button.classList.toggle('selected', selected);
      button.setAttribute('aria-selected', selected ? 'true' : 'false');
    });
    TABS.forEach(key => {
      const page = document.getElementById('page-' + key);
      if (page) page.hidden = key !== name;
    });
    if (!silent) {
      try {
        if (location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
      } catch (_) {
        /* iframe 内可能不允许改地址，忽略即可 */
      }
    }
    render();
  }

  /* ------------------------------------------------------------------ */
  /* 事件绑定                                                            */
  /* ------------------------------------------------------------------ */

  const CLICK_ROUTES = [
    ['[data-kind]', el => {state.diskKind = el.dataset.kind; render();}],
    ['[data-remove-map]', removeMap],
    ['[data-ask-cancel]', () => closeAsk(false)],
    ['[data-close]', element => {
      const dialog = document.getElementById(element.dataset.close);
      if (dialog && dialog.open) dialog.close();
    }],
    ['[data-goto]', element => setTab(element.dataset.goto)],
    ['[data-identify]', () => act({ action: 'identify' })],
    ['[data-primary]', element => runPrimary(element.dataset.primary)],
    ['[data-detail]', element => openDisk(element.dataset.detail)],
    // 展开/收起必须在 [data-disk-row] 之前：两者元素嵌套，先命中者胜。
    ['[data-expand]', element => toggleDisk(element.dataset.expand)],
    // 详情面板的动作按钮带 data-serial，必须显式传下去；只传 action 会退回
    // state.disk（只有弹窗打开时才有值），点击就静默无响应。
    ['[data-act]', element => runDiskAction(element.dataset.act, element.dataset.serial)],
    ['[data-format]', element => openFormat(state.disk, element.dataset.format)],
    ['[data-reclaim]', element => reclaimZones(element.dataset.reclaim)],
    ['[data-disk-row]', element => openDisk(element.dataset.diskRow)]
  ];

  function bindEvents() {
    $$('[data-tab]').forEach(button => {
      button.addEventListener('click', () => setTab(button.dataset.tab));
    });

    on('#refresh-btn', 'click', manualRefresh);
    on('#identify-btn', 'click', () => state.diskKind === 'ordinary' ? manualRefresh() : act({ action: 'identify' }));
    on('#port-identify-btn', 'click', openPortDialog);
    on('#usb-scan-btn', 'click', loadUSB);
    on('#deps-check-btn', 'click', checkToolDeps);
    on('#deps-install-btn', 'click', installToolDeps);
    const depsFold = $('#deps-fold');
    if (depsFold) {
      depsFold.addEventListener('toggle', event => {
        if (event.target.open && !state.toolDeps) loadToolDeps();
      });
    }
    on('#help-btn', 'click', () => {
      const dialog = $('#help');
      if (dialog && !dialog.open) dialog.showModal();
      if (dialog) dialog.focus();
    });
    on('#notice-close', 'click', () => setNotice(''));
    on('#ask-ok', 'click', () => closeAsk(true));

    const askDialog = $('#ask');
    if (askDialog) {
      askDialog.addEventListener('cancel', event => {
        event.preventDefault();
        closeAsk(false);
      });
    }

    on('#port-select', 'change', () => {
      const select = $('#port-select');
      const submit = $('#port-submit');
      if (submit) submit.disabled = !select || !select.value;
    });
    on('#port-form', 'submit', submitPort);
    on('#format-form', 'submit', submitFormat);
    on('#format-confirm', 'input', syncFormatConfirm);

    const usbFold = $('#usb-fold');
    if (usbFold) {
      usbFold.addEventListener('toggle', event => {
        if (event.target.open && !state.usbLoaded) loadUSB();
      });
    }

    // 格式化用途卡片是每次渲染重建的，同样用委托监听。
    document.addEventListener('click', event => {
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      const card = target.closest('[data-format-mode]');
      if (!card || card.disabled) return;
      event.preventDefault();
      selectFormatMode(card.dataset.formatMode);
    });


    document.addEventListener('click', event => {
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      // 卡片里的「技术详情」是折叠区：展开/收起不应顺带打开详情弹窗。
      if (target.closest('.disk-tech, summary')) return;
      for (const route of CLICK_ROUTES) {
        const element = target.closest(route[0]);
        if (element) {
          route[1](element);
          return;
        }
      }
    });

    document.addEventListener('keydown', event => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      if (target.closest('button, input, select, textarea, a, summary, details')) return;
      const row = target.closest('[data-disk-row]');
      if (!row) return;
      event.preventDefault();
      openDisk(row.dataset.diskRow);
    });
  }

  /* ------------------------------------------------------------------ */
  /* 启动                                                                */
  /* ------------------------------------------------------------------ */

  function init() {
    bindEvents();
    const hash = location.hash.replace('#', '');
    setTab(TABS.includes(hash) ? hash : 'overview');
    state.loading = true;
    renderNotice();
    refresh().catch(error => setNotice(error.message, 'bad'));
    refreshZoned();
    setInterval(() => {
      if (state.busy || document.hidden) return;
      refresh().catch(() => {});
    }, IDLE_REFRESH);
    window.addEventListener('hashchange', () => {
      const name = location.hash.replace('#', '');
      if (TABS.includes(name) && name !== state.tab) setTab(name, true);
    });
  }

  init();
})();
