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

  const SERVICES = [
    { id: 'identify', name: '自动识别', desc: '开机时自动识别 SMR 硬盘；已经识别过的盘会直接跳过。' },
    { id: 'mapping', name: '自动映射与挂载', desc: '开机时恢复已管理硬盘的映射，并挂载外置空间。' },
    { id: 'association', name: '飞牛硬盘归属', desc: '让飞牛把已初始化的 SMR 空间归到对应存储空间，硬盘页不再显示「未使用」。开启会重启飞牛管理服务。' }
  ];

  // 链路速率上限的选项。值直接就是内核模块的 speed_mbps，和 /etc/smr-manager/speed
  // 第二列同单位；6000 表示不限速（模块在 >=6000 时不做任何限制）。
  const LINK_SPEEDS = [
    { value: 6000, label: '不限速（6000）' },
    { value: 3000, label: '3.0 Gbps' },
    { value: 1500, label: '1.5 Gbps' }
  ];

  // 直接在裸区带上格式化的三种方式：没有 dm 映射、没有 LVM，挂载由本应用负责。
  // 后端的 mount 动作只认 dm-zoned + Btrfs，所以这三种走 api/format-mount。
  const ZONED_MODES = ['btrfs-zoned', 'zonefs', 'xfs-zoned', 'f2fs-zoned'];

  // 飞牛原生空间（XFS）：dm-linear + XFS，挂载点是 /vol<id>，由飞牛「存储空间管理」
  // 显示和管理；重启后由开机服务重建 dm 映射。它既不是 /vol00 外置卷，也不是
  // 后端管理的 dm-zoned + LVM 卷，所以单独一个 family。
  const FNOS_XFS = 'fnos-xfs';
  const FNOS_F2FS = 'fnos-f2fs';
  /* dm-linear + btrfs 直接建在区带上。btrfs 是飞牛的原生文件系统，这条路不需要
     任何兼容层：飞牛照着它自己的 btrfs 流程挂载，权限和配额都走内核原生路径。 */
  const FNOS_BTRFS = 'fnos-btrfs';
  /* 飞牛存储空间：由飞牛「存储空间管理」接管，挂载点在 /vol<N>。 */
  const FNOS_MODES = [FNOS_XFS, FNOS_F2FS, FNOS_BTRFS];

  // 卡片顺序：推荐项排在最前，native 与 fnos-xfs 作为飞牛侧选项放最后。
  const FORMAT_MODE_ORDER = ['xfs-zoned', 'f2fs-zoned', 'btrfs-zoned', 'zonefs',
    'native', 'fnos-xfs', 'fnos-f2fs', 'fnos-btrfs'];
  const DEFAULT_FORMAT_MODE = 'xfs-zoned';

  // 提交按钮上的短名字，完整 label 会把按钮撑太宽。
  const FORMAT_MODE_SHORT = {
    native: '飞牛 BTRFS',
    'btrfs-zoned': 'Btrfs',
    zonefs: 'zonefs',
    'xfs-zoned': 'XFS',
    'f2fs-zoned': 'F2FS',
    'fnos-xfs': '飞牛 XFS',
    'fnos-f2fs': '飞牛 F2FS',
    'fnos-btrfs': '飞牛 Btrfs'
  };

  const MODE_LABELS = {
    native: '飞牛原生空间（BTRFS）',
    external: '外置盘（dm-zoned）',
    'btrfs-zoned': 'Btrfs（zoned）',
    zonefs: 'zonefs',
    'xfs-zoned': 'XFS（zoned）',
    'f2fs-zoned': 'F2FS（zoned）',
    'fnos-xfs': '飞牛原生空间（XFS）',
    'fnos-f2fs': '飞牛原生空间（F2FS）',
    'fnos-btrfs': '飞牛原生空间（BTRFS 区带）'
  };

  const FILESYSTEM_LABELS = {
    native: 'Btrfs', external: 'Btrfs', 'btrfs-zoned': 'Btrfs（zoned）',
    zonefs: 'zonefs', 'xfs-zoned': 'XFS（zoned）',
    'f2fs-zoned': 'F2FS（zoned）',
    'fnos-xfs': 'XFS',
    'fnos-f2fs': 'F2FS',
    'fnos-btrfs': 'BTRFS（zoned）'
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
        native: { type: 'detail', label: '挂载指引' },
        external: { type: 'mount', label: '挂载使用' },
        zoned: { type: 'mount', label: '挂载使用' },
        fnos: { type: 'mount', label: '挂载使用' },
        any: { type: 'format', label: '格式化' }
      },
      actions: {
        native: ['release', 'format'], external: ['mount', 'release', 'format'],
        zoned: ['mount', 'format'],
        fnos: ['mount', 'format', 'fnos-release'],
        any: ['format']
      }
    },
    mounted: {
      label: '已挂载', tone: 'ok',
      primary: {
        native: { type: 'unmount', label: '解除链接' },
        external: { type: 'unmount', label: '解除链接' },
        zoned: { type: 'unmount', label: '解除链接' },
        /* 飞牛原生空间的挂载点由飞牛管，解除链接会把存储空间弄成脱机状态，
           所以这里不给卸载，只给详情引导。 */
        fnos: { type: 'detail', label: '详情' },
        /* 不认识管理方式、但确实挂着的盘（例如飞牛自己挂到 /vol00 的盘）也要
           能操作，否则页面只剩「查看详情」，用户对着已挂载的盘无计可施。 */
        any: { type: 'unmount', label: '解除链接' }
      },
      actions: {
        native: ['unmount', 'release', 'format'], external: ['unmount', 'remount', 'release', 'format'],
        zoned: ['unmount', 'remount', 'format'],
        fnos: ['format', 'fnos-release'],
        any: ['adopt', 'unmount', 'remount', 'format']
      }
    },
    broken: {
      label: '映射或设备异常', tone: 'warn',
      primary: {
        native: { type: 'repair', label: '修复映射' },
        external: { type: 'repair', label: '修复映射' },
        zoned: { type: 'identify', label: '重新识别' },
        fnos: { type: 'detail', label: '查看详情' }
      },
      actions: {
        native: ['repair', 'format'], external: ['repair', 'format'],
        zoned: ['identify', 'format'],
        fnos: ['format', 'fnos-release']
      }
    },
    error: {
      label: '异常', tone: 'bad',
      primary: { any: { type: 'detail', label: '查看异常' } },
      actions: { any: ['format'], fnos: ['format', 'fnos-release'] }
    },
    inactive: {
      label: '未激活', tone: 'warn',
      primary: {
        native: { type: 'activate', label: '恢复映射' },
        external: { type: 'activate', label: '恢复映射' },
        any: { type: 'detail', label: '查看详情' }
      },
      actions: { native: ['activate', 'format'], external: ['activate', 'format'], any: ['format'] }
    },
    busy: {
      label: '使用中', tone: 'muted',
      primary: { any: { type: 'detail', label: '查看详情' } }, actions: { any: [] }
    },
    adoptable: {
      label: '盘上有文件系统', tone: 'warn',
      primary: { any: { type: 'adopt-space', label: '恢复为飞牛空间' } },
      actions: { any: ['adopt-space', 'format'] }
    },
    unknown: {
      label: '用途未知', tone: 'muted',
      primary: { any: { type: 'detail', label: '查看详情' } },
      actions: { any: ['adopt', 'identify', 'format'] }
    }
  };

  const DISK_ACTION_LABELS = {
    mount: '挂载使用', unmount: '解除链接', activate: '恢复映射', release: '解除映射',
    repair: '修复映射', identify: '重新识别', format: '格式化…',
    adopt: '登记此挂载',
    remount: '修改挂载点',
    /* 拆回裸盘：删除本应用在飞牛 mount 表里登记的那一行、卸载、移除 dm 映射。 */
    'fnos-release': '拆回裸盘'
  };

  // 兜底文案：只在 api/format-options 读不到时使用。这时四种模式全部置灰并写明
  // 原因，弹窗仍然能解释清楚，而不是空白一片。
  const FALLBACK_FORMAT_MODES = [
    {
      id: 'xfs-zoned', label: 'XFS（zoned）',
      desc: '裸盘 XFS，挂到 /vol00。',
      perf: '影视库、备份、大文件长期存放，可反复增删。不需要飞牛共享时选它。',
      warning: '飞牛 App 和共享看不到这个目录。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'btrfs-zoned', label: 'Btrfs（zoned）',
      desc: '裸盘 btrfs，挂到 /vol00。',
      perf: '只写不删的长期归档，比如监控录像、素材入库。',
      warning: '填到约 65% 后再删会死锁，只能重新格式化。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'zonefs', label: 'zonefs',
      desc: '每个区带是一个只能追加写的文件。',
      perf: '写一次、读很多的固定归档。',
      warning: '不能删文件，容量只有 128.7 GiB。不适合日常使用。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'f2fs-zoned', label: 'F2FS（zoned）',
      desc: '裸盘 F2FS，LFS 模式，挂到 /vol00。',
      perf: '照片、文档、代码这类大量小文件。',
      warning: '在 14T 的 HC620 上预占约 190 GB；飞牛 App 和共享看不到这个目录。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'native', label: '飞牛原生空间（BTRFS）',
      desc: 'dm-zoned + LVM + Btrfs。飞牛建成这个结构。',
      perf: '要团队空间、又会反复删改的库。',
      warning: '写入慢，大文件复制明显变慢。只建议给已有旧卷继续用。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'fnos-xfs', label: '飞牛原生空间（XFS）',
      desc: 'dm-linear + XFS，飞牛里显示为 /vol<N>，硬盘页认成员盘。',
      perf: '影视库、备份、大文件长期存放，可反复增删。新盘首选。',
      warning: '建不了团队空间，也设不了容量限额。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'fnos-f2fs', label: '飞牛原生空间（F2FS）',
      desc: 'dm-linear + F2FS，飞牛里显示为 /vol<N>。',
      perf: '照片、文档、代码这类大量小文件。',
      warning: '建不了团队空间和容量限额；在 14T 的 HC620 上预占约 190 GB。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    },
    {
      id: 'fnos-btrfs', label: '飞牛原生空间（BTRFS 区带）',
      desc: 'dm-linear + btrfs 建在区带上，飞牛里显示为 /vol<N>。',
      perf: '要团队空间或容量限额、且以写入为主的卷，比如监控、素材入库。',
      warning: '填到约 65% 后再删会死锁。会反复增删请改用飞牛原生空间（BTRFS）。',
      available: false, reason: '没能读到本机的格式化能力，请刷新页面重试。',
    }
  ];

  const ACTION_LABELS = {
    identify: '手动识别',
    'identify-force': '强制识别',
    initialize: '格式化',
    mount: '挂载',
    unmount: '解除链接',
    activate: '恢复映射',
    release: '解除映射',
    'adopt-space': '恢复为飞牛空间',
    service: '服务设置',
    policy: '控制器设置'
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
    linkDraft: null,
    diskKind: 'hm',
    ordinaryOptions: [],
    formatOptions: null,
    formatError: '',
    formatMode: '',
    formatTab: 'external',
    formatRecommended: DEFAULT_FORMAT_MODE,
    /* 能「恢复为飞牛空间」的盘：serial -> {mode, fstype}。重装系统后靠它认出
       哪些盘上有文件系统却还没登记，避免把有数据的盘显示成「未格式化」。 */
    adoptCandidates: {}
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
    /* state 与 automount 必须成对读取：前者认识 dm/LVM，后者认识裸 zoned 卷。 */
    const results = await Promise.allSettled([
      fetchState(), apiFetch('api/automount-status', { cache: 'no-store' }),
      apiFetch('api/adopt-candidates', { cache: 'no-store' })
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
    if (results[2].status === 'fulfilled') {
      const list = (results[2].value && results[2].value.candidates) || [];
      const map = {};
      list.forEach(item => { if (item && item.serial) map[item.serial] = item; });
      state.adoptCandidates = map;
    }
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
    if (seconds >= 20) return '正在更新 initramfs，通常需要 1-2 分钟，请勿关闭页面。';
    if (seconds >= 5) return '构建/更新 initramfs 时可能需要 1-2 分钟，请勿关闭页面。';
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

  function records() {
    const data = state.data;
    return data && data.config && Array.isArray(data.config.disks) ? data.config.disks : [];
  }

  function volumeRecords() {
    return state.automount && Array.isArray(state.automount.records) ? state.automount.records : [];
  }

  function recordOf(disk) {
    return records().find(record => record && record.serial === disk.serial) || null;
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

  /* dm-linear + XFS 的飞牛存储空间：挂载点在 /vol<id>，不是 /vol00 外置卷。 */
  function isFnosMode(mode) {
    return FNOS_MODES.indexOf(mode) >= 0;
  }

  function isExternalMode(mode) {
    return mode === 'external' || isZonedMode(mode);
  }

  function isKnownMode(mode) {
    return mode === 'native' || isExternalMode(mode) || isFnosMode(mode);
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

  /* 裸 zoned 记录优先：config.json 不认识它，disk.managed 也不代表它不存在。 */
  function modeOf(disk, record, volume) {
    if (volume && isKnownMode(volume.mode)) return volume.mode;
    if (disk.managed && isKnownMode(disk.managed.mode)) return disk.managed.mode;
    if (record && isKnownMode(record.mode)) return record.mode;
    if (isKnownMode(disk.mode)) return disk.mode;
    if (isKnownMode(disk.format)) return disk.format;
    /* 兜底：后端报了一个本页还不认识的模式（新增模式忘了同步标签表时就会
       这样）。原样返回，让界面显示真实模式名，而不是"未确定"——后者看起来
       像状态读取失败，实际只是缺一条标签映射。 */
    if (volume && volume.mode) return String(volume.mode);
    if (record && record.mode) return String(record.mode);
    if (disk.managed && disk.managed.mode) return String(disk.managed.mode);
    if (disk.mode) return String(disk.mode);
    return '';
  }

  function mappingOf(disk, record) {
    if (disk.managed && disk.managed.dm) return String(disk.managed.dm);
    if (disk.dm) return String(disk.dm);
    if (record && record.dm) return String(record.dm);
    return '';
  }

  function volumeOf(disk, record) {
    if (disk.managed && disk.managed.vg) return String(disk.managed.vg);
    if (disk.vg) return String(disk.vg);
    if (record && record.vg) return String(record.vg);
    return '';
  }

  function mountsOf(disk, volume) {
    /* 外置卷和飞牛原生空间的挂载点由本应用/开机服务维护，以 volumes.json 的
       复核结果为准：后端只认识 dm-zoned + LVM，看不到这两类卷的挂载。 */
    if (volume && (isZonedMode(volume.mode) || isFnosMode(volume.mode))) {
      const mounted = volume.mounted === true || volume.state === 'mounted';
      return mounted && volume.mountpoint ? [String(volume.mountpoint)] : [];
    }
    return Array.isArray(disk.mounts) ? disk.mounts.filter(Boolean).map(String) : [];
  }

  function mappingBroken(disk, record) {
    if (!record) return false;
    return disk['storage-driver-without-block-device'] === true || disk['block-device-present'] === false;
  }

  function statusFamily(status) {
    if (status.mode === 'native') return 'native';
    if (isFnosMode(status.mode)) return 'fnos';
    if (isZonedMode(status.mode)) return 'zoned';
    if (status.dmMode) return 'external';
    return 'any';
  }

  function stateDefinition(key) {
    return DISK_STATE_TABLE[key] || DISK_STATE_TABLE.unknown;
  }

  function statusHint(status) {
    if (status.reason) return status.reason;
    if (status.mounts.length && !status.mode && !status.dmMode) {
      return '这块盘已挂载但尚未登记。若要保留数据，请勿格式化。';
    }
    const family = statusFamily(status);
    const hints = {
      adoptable: '盘上已有文件系统，但本应用没有它的记录。点「恢复为飞牛空间」可以重新登记并挂载，不会格式化，数据不受影响。',
      unmapped: '还没有可用的存储空间。格式化会清空整块盘，需要输入完整序列号。',
      ready: family === 'native'
        ? '底层映射已就绪，请到飞牛「存储空间管理」创建或挂载存储空间。'
        : family === 'fnos'
          ? '映射没建立或没挂载。点「挂载使用」会按序列号重建 dm 映射并挂载；开机时由本应用的自动挂载服务完成。'
          : '文件系统已就绪，点击「挂载使用」即可访问。',
      mounted: family === 'native'
        ? '空间可以直接使用；挂载与权限由飞牛管理，也可在这里解除链接。'
        : family === 'fnos'
          ? '飞牛「存储空间管理」里可以看到这个空间，挂载点是 /vol<id>。映射由本应用在开机时重建；要释放请用「拆回裸盘」。'
          : '空间可以直接使用。解除链接前请关闭正在访问挂载目录的程序。',
      broken: family === 'zoned'
        ? '记录中的设备未出现。请检查链路并重新识别；裸 zoned 没有 dm 映射可修。'
        : family === 'fnos'
          ? '盘不在机器上，或 dm 映射没能重建。检查链路后点「挂载使用」重试；开机服务也会在下次开机时重建。'
          : '底层设备号已失效。按序列号重建映射可保留数据，修复时空间短暂不可用。',
      inactive: 'dm-zoned 映射或卷没有启动，恢复映射后再继续使用。',
      busy: '请先关闭使用该盘的程序。共享卷请先释放，系统盘需离线处理。',
      unknown: '两个数据源都没有这块盘的格式记录，不能安全推断用途。',
      error: '状态不完整或后端报告异常；在原因明确前不会提供挂载操作。'
    };
    return hints[status.key] || '';
  }

  /* 统一盘视图：状态只在这里判定，列表、概览、详情和按钮不再各算一套。 */
  function buildDiskView(disk) {
    if (disk.ordinary) return ordinaryView(disk);
    const record = recordOf(disk);
    const volume = volumeRecordOf(disk);
    const mode = modeOf(disk, record, volume);
    const bare = isZonedMode(mode);
    const fnos = isFnosMode(mode);
    const mounts = mountsOf(disk, volume);
    const base = {
      record: record, volumeRecord: volume, mode: mode, mounts: mounts,
      mapped: disk.mapping_active === true, vgActive: disk.vg_active === true,
      mapping: mappingOf(disk, record), volume: volumeOf(disk, record),
      managed: !!(disk.managed || record || volume),
      dmMode: mode === 'native' || mode === 'external',
      bare: bare, fnos: fnos,
      /* 飞牛原生空间的 dm 名与存储空间 id 只记在 volumes.json 里。 */
      dmName: volume && volume.dm ? String(volume.dm) : '',
      spaceId: volume && volume.mount_id !== undefined && volume.mount_id !== null ? String(volume.mount_id) : '',
      mountOwner: mode === 'native' || fnos ? '飞牛存储空间' : '本应用（/vol00 外置卷）',
      purpose: mountedUsage(mounts).purpose || (mounts.length ? '数据盘' : fnos || mode === 'native' ? '飞牛存储空间' : mode ? '外置卷' : '未登记'),
      fileSystem: mode ? fileSystemLabel(mode) : disk.fstype?.toUpperCase() || '未识别', reason: ''
    };
    const finish = (key, reason) => {
      /* 盘上有文件系统、本应用却没有记录 —— 重装系统后就是这个状态。
         必须在映射成 unmapped/error 之前拦下来：前者会引导用户去格式化一块
         装着数据的盘。候选信息来自 api/adopt-candidates，只读探到的。 */
      const candidate = adoptCandidateOf(disk);
      if (candidate && ['unmapped', 'unknown', 'error'].includes(key)) {
        key = 'adoptable';
        reason = '盘上已有文件系统（' + (candidate.fstype || candidate.mode) + '），' +
          '但本应用没有它的记录。这通常是重装系统后的状态 —— 点「恢复为飞牛空间」' +
          '可以重新登记并挂载，不会格式化，盘上数据不受影响。';
      }
      const definition = stateDefinition(key);
      const result = Object.assign(base, {
        key: key, tone: definition.tone, label: definition.label,
        reason: reason || ''
      });
      if (key === 'broken') {
        result.label = bare ? '设备未找到'
          : fnos ? '设备未找到 · 可重建映射'
            : '映射已失效 · 可修复';
      }
      result.hint = statusHint(result);
      return result;
    };

    if (base.dmMode && mappingBroken(disk, record)) return finish('broken');
    if (volume && ['invalid', 'mismatch', 'unknown'].includes(volume.state)) {
      return finish('error', volume.message || '裸卷记录或文件系统状态异常。');
    }
    if (volume && volume.state === 'mounted' && /不是记录里的设备|来源是/.test(volume.message || '')) {
      return finish('error', volume.message);
    }
    if (disk.error) return finish('error', '后端报告：' + disk.error);
    if ((bare || fnos) && state.automountError) {
      return finish('error', '无法核对卷状态：' + state.automountError + '。请刷新后再操作。');
    }
    if ((bare || fnos) && !volume) {
      return finish('error', '磁盘信息显示为 ' + modeLabel(mode) + '，但 volumes.json 中没有对应记录，禁止猜测挂载。');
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
    if (base.dmMode && (!base.mapped || (mode === 'native' && !base.vgActive))) return finish('inactive');
    if (volume && volume.state && !['ready', 'ignored'].includes(volume.state)) {
      return finish('error', volume.message || '无法确认裸卷是否可挂载。');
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
    return (definition.actions[family] || definition.actions.any || []).slice();
  }

  function servicesOf(data) {
    if (data && data.services) return data.services;
    if (data && data.config && data.config.services) return data.config.services;
    return {};
  }

  function applicableServices(data) {
    return SERVICES.filter(item => item.id !== 'association' || !data || data.association_supported !== false);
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
    run('自动服务', renderServices);
    run('控制器', renderControllers);
    run('链路策略', renderLinkPolicy);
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
    return ['ready', 'unmapped', 'broken', 'error', 'inactive', 'unknown'].includes(status.key);
  }

  function primaryClass(type) {
    if (type === 'format') return 'danger';
    if (type === 'repair') return 'warn';
    if (type === 'detail') return 'secondary';
    return 'primary';
  }

  function renderStats(data) {
    const box = $('#stat-grid');
    if (!box) return;
    const disks = physicalDisks(data).concat(ordinaryDisks());
    const views = disks.map(disk => ({ disk: disk, status: statusOf(disk) }));
    const tasks = views.filter(view => isActionable(view.status));
    const mounted = views.filter(view => view.status.key === 'mounted').length;
    const errors = views.filter(view => ['broken', 'error'].includes(view.status.key)).length;
    const first = tasks[0];
    const title = !disks.length ? '先识别一块硬盘' : tasks.length ? tasks.length + ' 项需要处理' : '存储状态良好';
    const subtitle = !disks.length
      ? '接入 Host-SMR 硬盘后，先做一次识别。'
      : tasks.length
        ? '下面已经按下一步操作整理好，不需要逐项翻详情。'
        : '所有硬盘都已就绪，没有待处理事项。';
    box.innerHTML = '<section class="health-card ' + (errors ? 'warn' : tasks.length ? 'info' : 'ok') + '">' +
      '<div class="health-copy"><span class="health-kicker">存储健康</span><h2>' + esc(title) + '</h2>' +
      '<p>' + esc(subtitle) + '</p></div>' +
      '<div class="health-side"><div class="health-metrics">' +
      '<span><strong>' + mounted + '</strong> 已挂载</span>' +
      '<span><strong>' + tasks.length + '</strong> 待处理</span>' +
      '<span><strong>' + disks.length + '</strong> 块硬盘</span></div>' +
      (first
        ? '<button type="button" class="btn primary" data-primary="' + esc(first.disk.serial) + '">处理第一项</button>'
        : '<button type="button" class="btn ' + (disks.length ? 'secondary' : 'primary') + '" ' + (disks.length ? 'data-goto="disks"' : 'data-identify') + '>' + (disks.length ? '查看硬盘' : '识别硬盘') + '</button>') +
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
      '<small><span class="mono">' + esc(disk.serial || '') + '</span> · ' + esc(status.purpose || modeLabel(status.mode)) + '</small></div>' +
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
    const count = $('#task-count');
    if (count) {
      count.textContent = tasks.length + ' 项';
      count.className = 'badge ' + (tasks.length ? 'warn' : 'ok');
    }
    grid.innerHTML = disks.length ? tasks.map(taskRowHtml).join('') : emptyStateHtml();
    empty.hidden = !disks.length || tasks.length > 0;
    const all = $('#overview-all-disks');
    if (all) all.innerHTML = views.map(compactDiskRowHtml).join('') || '<p class="hint">还没有硬盘。</p>';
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
      '<span class="disk-purpose"><strong>' + esc(status.purpose || modeLabel(status.mode)) + '</strong><small title="' + esc(location) + '">' + esc(location) + '</small></span>' +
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
    if (!disks.length) {
      box.innerHTML = '<div class="empty-state compact"><p>还没有识别到硬盘。点「识别新硬盘」开始扫描。</p></div>';
      return;
    }
    const rank = { error: 0, broken: 1, unmapped: 2, inactive: 3, unknown: 4, ready: 5, busy: 6, mounted: 7 };
    const sorted = disks.slice().sort((a, b) => (rank[statusOf(a).key] || 9) - (rank[statusOf(b).key] || 9));
    box.innerHTML = sorted.map(diskItemHtml).join('');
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

  function renderServices(data) {
    const box = $('#service-list');
    if (!box) return;
    const services = servicesOf(data);
    const list = applicableServices(data);
    const busy = isBusy();
    box.innerHTML = list.map(item => {
      const enabled = !!services[item.id];
      /* 归属由安装时写好的 75-smr-mountshim.conf 直接接管：那份 drop-in 已经把
         smr-parser.so 和另外两个兼容库一起放进 trim_main 的 LD_PRELOAD。
         后端那条 association 开关只认 config.json 里 mode=native 的卷，对
         fnos-xfs 空间永远报「没有已初始化的飞牛原生空间」，所以不再给开关，
         如实显示它已经处于启用状态。 */
      if (item.id === 'association') {
        /* 归属靠兼容层 drop-in 生效，但后端二进制里编译了一份 storage.hdl 的
           哈希当门控；飞牛换版本那个哈希就过期，功能被无声关掉。校准要改写本
           应用自己的二进制，所以不做成安装时的自动行为，放在这里由用户点。 */
        const ready = data.association_supported !== false;
        const badge = ready
          ? '<span class="badge ok">已启用（内置）</span>'
          : '<span class="badge warn">需校准适配表</span>';
        const hint = ready
          ? '由安装时写入的兼容层 drop-in 接管，重启飞牛存储服务后一直生效，无需单独开启。'
          : '飞牛更新过存储处理程序后，适配表会和当前版本对不上，归属功能被关闭。点「校准适配表」把本应用里的哈希更新为当前版本（会重载后端，不影响已挂载的空间）。'
        return '<div class="row">' +
          '<div class="row-info">' +
            '<div class="row-title">' + esc(item.name) + '</div>' +
            '<div class="row-desc">' + esc(hint) + '</div>' +
          '</div>' +
          '<div class="row-side">' + badge +
            '<button type="button" class="btn small quiet" data-calibrate="1"' + (busy ? ' disabled' : '') + '>校准适配表</button>' +
          '</div>' +
        '</div>';
      }
      return '<div class="row">' +
        '<div class="row-info">' +
          '<div class="row-title">' + esc(item.name) + '</div>' +
          '<div class="row-desc">' + esc(item.desc) + '</div>' +
        '</div>' +
        '<div class="row-side">' +
          '<span class="badge ' + (enabled ? 'ok' : 'muted') + '">' + (enabled ? '已注册' : '未注册') + '</span>' +
          '<button type="button" class="switch" role="switch" aria-checked="' + (enabled ? 'true' : 'false') + '" aria-label="' + esc(item.name) + '" data-service="' + esc(item.id) + '"' + (busy ? ' disabled' : '') + '></button>' +
        '</div>' +
      '</div>';
    }).join('');
    if (data.association_supported === false) {
      box.insertAdjacentHTML('beforeend', '<p class="hint">当前飞牛版本不支持「飞牛硬盘归属」，这个开关已隐藏。</p>');
    }
  }

  function renderControllers(data) {
    const box = $('#controller-list');
    if (!box) return;
    const controllers = Array.isArray(data.controllers) ? data.controllers : [];
    if (!controllers.length) {
      box.innerHTML = '<p class="empty-state compact"><p>未发现 SATA 控制器。</p></p>';
      return;
    }
    const busy = isBusy();
    box.innerHTML = controllers.map(controller => {
      const ports = (Array.isArray(controller.ports) ? controller.ports : []).map(port => {
        const disks = Array.isArray(port.disks) ? port.disks.filter(Boolean) : [];
        return '<span class="port-chip"><span class="port-name mono">' + esc(port.name || '?') + '</span>' +
          (disks.length ? '<span class="port-disk mono">' + esc(disks.join('、')) + '</span>' : '<span class="muted">空</span>') +
          '</span>';
      }).join('');
      const policy = controller.policy || {};
      const supported = controller.policy_supported !== false;
      const identity = controller.identity || '';
      const policyHtml = supported
        ? '<div class="policy-options">' +
            '<label class="policy"><span>强制关闭 NCQ</span>' +
            '<button type="button" class="switch" role="switch" aria-checked="' + (policy.disable_ncq ? 'true' : 'false') + '" aria-label="强制关闭 NCQ" data-policy="ncq" data-controller="' + esc(identity) + '"' + (busy ? ' disabled' : '') + '></button></label>' +
            '<label class="policy"><span>强制 32 位 DMA</span>' +
            '<button type="button" class="switch" role="switch" aria-checked="' + (policy.dma32 ? 'true' : 'false') + '" aria-label="强制 32 位 DMA" data-policy="dma32" data-controller="' + esc(identity) + '"' + (busy ? ' disabled' : '') + '></button></label>' +
          '</div>'
        : '<p class="hint">此控制器不支持单独设置策略。</p>';
      return '<div class="controller">' +
        '<div class="row-info">' +
          '<div class="row-title">' + esc(controller.driver || '未知驱动') + ' · <span class="mono">' + esc(controller.address || '—') + '</span></div>' +
          '<div class="row-desc">' + (controller.note ? esc(controller.note) + ' · ' : '') + (ports || '无端口') + '</div>' +
        '</div>' +
        policyHtml +
      '</div>';
    }).join('');
  }

  /* 链路策略：速率上限（内核模块参数）与 ALPM（sysfs 写入）。两者都不改变已经
     建立的链路，所以这里同时显示「当前配置」和「实际链路速率」，并明确提示速率
     要等下一次链路复位才生效。 */
  function speedLabel(mbps) {
    const value = Number(mbps);
    if (!Number.isFinite(value) || value <= 0) return '未设置';
    if (value >= 6000) return '不限速（6000）';
    // 硬件和模块都接受任意 Mbit/s，不再按三个档位归类显示。
    return (value / 1000).toFixed(1) + ' Gbps';
  }

  function linkConfigured() {
    const link = state.link || {};
    const speed = Number(link.speed_mbps);
    return {
      speed: Number.isFinite(speed) && speed > 0 ? speed : 6000,
      alpm: link.alpm === 'on' ? 'on' : 'off'
    };
  }

  // 用户改过但还没保存的选择。渲染时优先用它，这样每 4 秒的状态刷新不会把正在
  // 编辑的下拉框重置回已保存的值。
  function linkDraft() {
    const draft = state.linkDraft;
    if (draft) {
      return { speed: Number(draft.speed), alpm: draft.alpm === 'on' ? 'on' : 'off' };
    }
    return linkConfigured();
  }

  function linkDirty() {
    const configured = linkConfigured();
    const draft = linkDraft();
    return Number(draft.speed) !== Number(configured.speed) || draft.alpm !== configured.alpm;
  }

  function renderLinkPolicy() {
    const box = $('#link-policy');
    if (!box) return;
    const link = state.link;
    if (!link) {
      box.innerHTML = '<p class="hint">' +
        (state.linkError ? '无法读取链路策略：' + esc(state.linkError) : '正在读取链路策略…') +
        '</p>';
      return;
    }
    const configured = linkConfigured();
    const draft = linkDraft();
    const busy = isBusy();
    const actual = link.current_speeds && typeof link.current_speeds === 'object' ? link.current_speeds : {};
    const names = Object.keys(actual);
    const actualText = names.length
      ? names.map(name => name + ' ' + actual[name]).join('、')
      : '还没有已建链的端口';
    const pending = Number(draft.speed) !== Number(configured.speed)
      ? ' · 待保存：' + speedLabel(draft.speed)
      : '';
    const options = LINK_SPEEDS.map(item =>
      '<option value="' + item.value + '"' + (item.value === draft.speed ? ' selected' : '') + '>' +
      esc(item.label) + '</option>').join('');
    const alpmHosts = link.alpm_actual && typeof link.alpm_actual === 'object'
      ? Object.keys(link.alpm_actual)
      : [];
    const alpmValues = [];
    alpmHosts.forEach(name => {
      const value = link.alpm_actual[name] || '未知';
      if (!alpmValues.includes(value)) alpmValues.push(value);
    });
    const alpmText = alpmHosts.length
      ? alpmHosts.length + ' 个端口 ' + alpmValues.join(' / ')
      : '没有 SATA 主机';
    const moduleNote = link.module_loaded === false
      ? '<p class="hint">smr_policy 内核模块当前没有加载，速率上限要等模块可用后才生效（通常是这个内核的模块还没有编译出来）。</p>'
      : '';
    // 链路速率上限按需求不做（实测降速对掉盘无效，根因是盘位供电）。
    // 半成品代码保留在模块与配置文件里，但开机注入未接通，界面不暴露。
    // 这里只保留 ALPM 开关。
    box.innerHTML =
      '<div class="row">' +
        '<div class="row-info">' +
          '<div class="row-title">关闭 ALPM</div>' +
          '<div class="row-desc">开启这一项时每个 SATA 端口的电源管理固定为 max_performance，避免 SMR 盘在省电与唤醒之间反复切换而掉链；默认关闭。当前内核：' +
            esc(alpmText) + '</div>' +
        '</div>' +
        '<div class="row-side">' +
          '<span class="badge ' + (draft.alpm === 'off' ? 'ok' : 'info') + '">' +
            (draft.alpm === 'off' ? 'ALPM 已关闭' : 'ALPM 已开启') + '</span>' +
          '<button type="button" class="switch" role="switch" aria-checked="' +
            (draft.alpm === 'off' ? 'true' : 'false') + '" aria-label="关闭 ALPM" data-link-alpm' +
            (busy ? ' disabled' : '') + '></button>' +
        '</div>' +
      '</div>' +
      moduleNote +
      '<div class="link-actions">' +
        '<button type="button" class="btn primary" id="link-save"' + (busy || !linkDirty() ? ' disabled' : '') + '>保存链路策略</button>' +
        '<button type="button" class="btn quiet" id="link-refresh"' + (busy ? ' disabled' : '') + '>重新读取</button>' +
        '<span class="hint">修改后立即生效。</span>' +
      '</div>';
  }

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
      box.innerHTML = '<p class="ok-line">依赖齐全，识别与策略功能可用。</p>';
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

  function renderManaged(data) {
    const box = $('#managed-list');
    const counter = $('#managed-count');
    if (!box) return;
    const list = (data.config && Array.isArray(data.config.disks) ? data.config.disks : []).slice();
    /* fnos-xfs 的记录只在 volumes.json 里（config.json 那条在格式化时删掉了），
       不合并进来「登记列表」就会漏掉这类存储空间。 */
    volumeRecords().forEach(volume => {
      if (!volume || !isKnownMode(volume.mode)) return;
      if (list.some(item => item && item.serial === volume.serial)) return;
      list.push({ serial: volume.serial, mode: volume.mode, volumeRecord: volume });
    });
    if (counter) counter.textContent = list.length + ' 块';
    if (!list.length) {
      box.innerHTML = '<p class="empty-state compact"><p>还没有登记硬盘。在「硬盘」页格式化或恢复映射后会出现在这里。</p></p>';
      return;
    }
    const disks = physicalDisks(data).concat(ordinaryDisks());
    box.innerHTML = list.map(record => {
      const disk = disks.find(item => item.serial === record.serial);
      const volume = record.volumeRecord || (disk ? volumeRecordOf(disk) : null);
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
    /* 裸 zoned 没有 dm/LVM，明确省略，而不是显示误导性的“未映射 / —”。 */
    if (status.dmMode) {
      rows.push(['映射', status.mapping ? status.mapping + '（dm-zoned）' : '未映射', true]);
      rows.push(['卷', status.volume || '—', true]);
    }
    if (status.fnos) {
      rows.push(['映射', (status.dmName || '未记录') + '（dm-linear，开机重建）', true]);
      rows.push(['存储空间 id', status.spaceId || '未记录', true]);
    }
    if (disk.ordinary && disk.pttype) rows.push(['分区表', disk.pttype === 'dos' ? 'MBR' : disk.pttype.toUpperCase(), false]);
    rows.push(['文件系统', status.fileSystem, false]);
    rows.push(['挂载点', status.mounts.length ? status.mounts.join('、') : '未挂载', true]);
    /* 挂载参数：区带盘的 max_open_zones、f2fs 的 mode=lfs、飞牛空间的 prjquota
       都只存在于挂载表里，界面不给看的话，出问题时只能登 SSH 查。已挂载才显示。 */
    const volumeOptions = status.volumeRecord && status.volumeRecord.mounted
      ? (status.volumeRecord.options || '') : '';
    if (volumeOptions) rows.push(['挂载参数', volumeOptions, true]);
    rows.push(['管理方式', status.mode ? status.mountOwner : '未登记', false]);
    rows.push(['当前状态', status.label, false]);
    const volume = status.volumeRecord;
    const source = volume ? 'volumes.json / automount' : status.record ? 'config.json / state' : '无格式记录';
    const raw = [
      ['记录来源', source], ['后端状态', disk.state || '—'],
      ['dm 映射', status.fnos ? (status.dmName || '—') : '不适用'],
      ['存储空间 id', status.fnos ? (status.spaceId || '—') : '不适用'],
      ['裸卷检测', volume ? (volume.state || '—') : '不适用'],
      ['实际设备', volume && volume.device ? volume.device : '—'],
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

  async function toggleService(feature) {
    if (isBusy()) return;
    const services = servicesOf(state.data);
    const enabled = !services[feature];
    if (feature === 'association' && enabled) return enableAssociation();
    return act({ action: 'service', feature: feature, enabled: enabled });
  }

  async function enableAssociation() {
    if (isBusy()) return;
    const confirmed = await askConfirm({
      title: '开启飞牛硬盘归属',
      body: '开启后会重启飞牛管理服务 trim_main，正在进行的文件操作会中断，未完成的操作可能丢失。请先结束文件操作再开启。',
      okLabel: '开启并重启',
      danger: true
    });
    if (!confirmed) return;
    beginBusy('正在开启飞牛硬盘归属');
    try {
      const response = await fetch(base + 'api/association-enable', {
        method: 'POST',
        headers: { 'X-CSRF-Token': csrfToken() },
        body: ''
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data.restart_queued) {
        throw new Error((data && data.error) || '开启失败（HTTP ' + response.status + '）');
      }
      await refresh(true);
      setNotice('飞牛硬盘归属已开启，trim_main 即将重启。连接断开后请重新登录。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
    } finally {
      endBusy();
    }
  }

  async function togglePolicy(identity, kind) {
    if (isBusy()) return;
    const controllers = state.data && Array.isArray(state.data.controllers) ? state.data.controllers : [];
    const controller = controllers.find(item => item.identity === identity);
    const policy = (controller && controller.policy) || {};
    const payload = {
      action: 'policy',
      controller: identity,
      disable_ncq: !!policy.disable_ncq,
      dma32: !!policy.dma32
    };
    if (kind === 'ncq') payload.disable_ncq = !payload.disable_ncq;
    else payload.dma32 = !payload.dma32;
    return act(payload);
  }

  async function refreshLinkPolicy() {
    try {
      const data = await apiFetch('api/link-policy', { cache: 'no-store' });
      state.link = data && typeof data === 'object' ? data : null;
      state.linkError = '';
    } catch (error) {
      state.linkError = error.message;
    }
    try {
      render();
    } catch (_) {
      /* 各区块已独立兜底 */
    }
  }

  function setLinkSpeed(value) {
    const speed = Number(value);
    // 只挡非数字，档位不设限：内核模块在 >= 6000 时不限制，硬件也可能有
    // 1200 这类非标速率。
    if (!Number.isFinite(speed) || speed <= 0) return;
    const draft = linkDraft();
    state.linkDraft = { speed: speed, alpm: draft.alpm };
    render();
  }

  function toggleLinkAlpm() {
    const draft = linkDraft();
    state.linkDraft = { speed: draft.speed, alpm: draft.alpm === 'off' ? 'on' : 'off' };
    render();
  }

  // 保存链路策略：写 /etc/smr-manager/{speed,alpm} 并由后端热加载 smr_policy。
  // 速率变化要重载内核模块，所以先确认一次；ALPM 只是写 sysfs，直接保存。
  async function saveLinkPolicy() {
    if (isBusy() || !state.link) return;
    if (!linkDirty()) return;
    const draft = linkDraft();
    beginBusy('正在保存链路策略');
    try {
      // speed_mbps 暂不提交：界面不暴露，保留配置值不动。
      const result = await postJSON('api/link-policy', {
        alpm: draft.alpm
      });
      state.linkDraft = null;
      if (result && typeof result === 'object') state.link = result;
      state.linkError = '';
      const warnings = Array.isArray(result && result.warnings) ? result.warnings : [];
      const message = (result && result.message) || '链路策略已保存。';
      setNotice(message + (warnings.length ? '（' + warnings.join('；') + '）' : ''), warnings.length ? 'warn' : 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
    } finally {
      endBusy();
      try {
        render();
      } catch (_) {
        /* 各区块已独立兜底 */
      }
    }
  }

  /* 这块盘是不是「盘上有文件系统、但没有记录」——重装系统后的典型状态。 */
  function adoptCandidateOf(disk) {
    if (!disk || !disk.serial) return null;
    return state.adoptCandidates[disk.serial] || null;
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
    if (type === 'adopt-space') return adoptFnosSpace(disk);
    if (type === 'remount') return remountVolume(disk);
    if (type === 'repair') return runRepairMapping(disk.serial);
    if (type === 'release') return releaseMapping(disk);
    if (type === 'fnos-release') return releaseFnosVolume(disk);
    if (type === 'identify') return act({ action: 'identify' });
    if (type === 'unmount') return unlinkDisk(disk);
    if (!['mount', 'activate'].includes(type)) return;
    const status = statusOf(disk);
    /* 裸 zoned 和 fnos-xfs 都由本应用自己挂载，不走后端的 mount 动作。 */
    if (type === 'mount' && (isZonedMode(status.mode) || isFnosMode(status.mode))) {
      return mountZonedVolume(disk, 'mount');
    }
    return act({ action: type, serial: disk.serial });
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
      if (isZonedMode(status.mode)) {
        result = await postJSON('api/format-mount', { serial: disk.serial, action: 'unmount' });
      } else {
        result = await postJSON('api/action', { action: 'unmount', serial: disk.serial });
        const job = await waitForJob('解除链接');
        if (job && job.status === 'failed') throw new Error(job.output || '后端任务失败。');
      }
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

  /* 重装系统后把盘上已有的文件系统恢复成飞牛空间。

     后端只建映射、插 mount 行、挂载，不格式化、不写盘上数据。这里要提前说清
     楚「新的 /vol 编号可能和重装前不一样」，那是用户唯一会感到意外的点。 */
  async function adoptFnosSpace(disk) {
    if (isBusy()) return;
    const candidate = adoptCandidateOf(disk);
    if (!candidate) return;
    const modeLabelText = MODE_LABELS[candidate.mode] || candidate.mode;
    const confirmed = await askConfirm({
      title: '恢复为飞牛空间',
      body: '这块盘上有 ' + (candidate.fstype || '未知') + ' 文件系统，会恢复成「' +
        modeLabelText + '」。过程中只建映射、登记到飞牛、挂载，' +
        '不会格式化，盘上数据不受影响。' +
        '注意：分配到的 /vol 编号可能和重装前不同（挂载点变化需要重新指共享）。',
      okLabel: '恢复',
      danger: false
    });
    if (!confirmed) return;
    beginBusy('正在恢复 ' + (disk.serial || '硬盘'));
    try {
      const result = await postJSON('api/format-mount', {
        serial: disk.serial, action: 'adopt-space', mode: candidate.mode
      });
      endBusy();
      await refresh(true);
      setNotice((result && result.message) || '已恢复为飞牛空间。', 'ok',
        '盘上数据未改动。如果挂载点和重装前不同，请检查飞牛共享指向的目录。');
    } catch (error) {
      endBusy();
      setNotice('恢复失败：' + error.message, 'bad');
      try { await refresh(true); } catch (_) { /* 保留原始错误 */ }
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


  /* 拆回裸盘：把 fnos-xfs 存储空间从飞牛里摘掉，盘恢复成普通裸盘。
     步骤顺序由后端保证：先删挂载表那一行，再 lazy umount（飞牛的 monitor 持有
     /vol 目录句柄，普通 umount 会 EBUSY），最后 dmsetup remove 并删目录。 */
  async function releaseFnosVolume(disk) {
    if (isBusy()) return;
    const status = statusOf(disk);
    const target = status.mounts.length
      ? status.mounts[0]
      : (status.spaceId ? '/vol' + status.spaceId : '该存储空间');
    const confirmed = await askConfirm({
      title: '拆回裸盘',
      body: '会删除本应用在飞牛挂载表里登记的那一行、卸载 ' + target +
        '、移除 dm 映射 ' + (status.dmName || '（记录里的映射）') +
        '，并从 volumes.json 删除这块盘的记录。飞牛会把它从「存储空间管理」里移除，盘上原有的数据随之不可用（不会重新格式化）。确认继续？',
      okLabel: '确认拆回裸盘',
      danger: true
    });
    if (!confirmed) return;
    beginBusy('正在把 ' + (disk.serial || '硬盘') + ' 拆回裸盘');
    try {
      const result = await postJSON('api/format-mount', { serial: disk.serial, action: 'release' });
      await refresh(true);
      setNotice((result && result.message) || '已拆回裸盘。', 'ok');
    } catch (error) {
      setNotice('拆回裸盘失败：' + error.message, 'bad');
      try { await refresh(true); } catch (_) { /* 保留原始错误 */ }
    } finally {
      endBusy();
    }
  }

  async function releaseMapping(disk) {
    const confirmed = await askConfirm({
      title: '解除映射',
      body: '解除映射后盘上的数据还在，但需要重新识别或恢复映射才能访问。确定解除？',
      okLabel: '解除映射',
      danger: true
    });
    if (!confirmed) return;
    const dialog = $('#disk-dialog');
    if (dialog && dialog.open) dialog.close();
    beginBusy('正在解除映射');
    let handled = false;
    try {
      const result = await postJSON('api/release-empty-vg', { serial: disk.serial });
      handled = !!(result && result.handled);
      if (handled) {
        await refresh(true);
        setNotice((result && result.message) || '已解除空卷组映射。', 'ok');
      }
    } catch (error) {
      setNotice(error.message, 'bad');
      endBusy();
      return;
    }
    endBusy();
    if (!handled) await act({ action: 'release', serial: disk.serial });
  }

  // 修复失效的 dm-zoned 映射：后端按序列号重建映射、恢复卷与挂载。
  async function waitForMapping(serial) {
    const deadline = Date.now() + 3 * 60 * 1000;
    while (Date.now() < deadline) {
      await sleep(POLL_INTERVAL);
      let next = null;
      try {
        next = await fetchState();
      } catch (_) {
        continue;
      }
      state.data = next;
      state.loading = false;
      render();
      const disk = (Array.isArray(next.disks) ? next.disks : []).find(item => item.serial === serial);
      if (!disk) continue;
      const record = (next.config && Array.isArray(next.config.disks) ? next.config.disks : [])
        .find(item => item && item.serial === serial);
      if (!mappingBroken(disk, record)) return disk;
    }
    return null;
  }

  async function runRepairMapping(serial) {
    if (!serial || isBusy()) return;
    const disks = state.data && Array.isArray(state.data.disks) ? state.data.disks : [];
    const disk = disks.find(item => item.serial === serial);
    if (!disk) {
      setNotice('这块硬盘已经不在列表里了，请先刷新。', 'bad');
      return;
    }
    const confirmed = await askConfirm({
      title: '修复映射',
      body: '将按序列号重新建立 ' + serial + ' 的 dm-zoned 映射，并恢复卷与挂载。过程中该卷会短暂不可用，数据不会丢失。',
      okLabel: '开始修复',
      danger: false,
      tone: 'warn'
    });
    if (!confirmed) return;
    const dialog = $('#disk-dialog');
    if (dialog && dialog.open) dialog.close();
    beginBusy('正在修复 ' + serial + ' 的映射');
    try {
      const result = await postJSON('api/repair-mapping', { serial: serial });
      const restored = await waitForMapping(serial);
      await refresh(true);
      refreshZoned().catch(() => {});
      const message = (result && result.message) ? String(result.message) : '修复完成。';
      if (restored) setNotice(message, 'ok');
      else setNotice(message + ' 但界面还没看到恢复，请稍后刷新；详细步骤见应用日志。', 'warn');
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

  /* ---- 格式化工具依赖（deps.py） ---- */

  function renderToolDeps(data) {
    const box = $('#deps-tools');
    const summary = $('#deps-tool-summary');
    const btn = $('#deps-install-btn');
    if (!box) return;
    const report = data || {};
    state.toolDeps = report;
    const tools = Array.isArray(report.tools) ? report.tools : [];
    // tier === 'compat' 的是「兼容层编译工具」（gcc/make/binutils）：缺了只让
    // 归属、成员盘、trimacl 失效，安装与格式化照常，所以单独计数、单独措辞，
    // 不能和格式化工具混在「需要处理」里吓人。
    const missing = tools.filter(item => item.state === 'missing' && item.tier !== 'compat');
    const old = tools.filter(item => item.state === 'old' && item.tier !== 'compat');
    const broken = missing.length + old.length;
    const soft = tools.filter(item => item.tier === 'compat' && item.state !== 'ok');
    const canInstall = (report.installable || []).length > 0;
    if (btn) btn.disabled = !canInstall;
    if (summary) {
      if (report.error) {
        summary.textContent = '检查失败：' + report.error;
      } else if (!broken) {
        summary.textContent = soft.length
          ? '格式化工具齐全；兼容层编译工具缺 ' + soft.length + ' 项（只降级兼容层，不影响安装）。'
          : '格式化工具齐全（' + tools.length + ' 项）。';
      } else {
        summary.textContent = broken + ' 项需要处理：' +
          (missing.length ? missing.length + ' 项缺失' : '') +
          (missing.length && old.length ? '，' : '') +
          (old.length ? old.length + ' 项版本过低' : '') +
          (canInstall ? '；可自动补齐' : '；需手动安装') +
          (soft.length ? '。另有 ' + soft.length + ' 项兼容层编译工具缺失' : '');
      }
    }
    if (!tools.length) {
      box.innerHTML = '<p class="hint">没有拿到工具清单。</p>';
      return;
    }
    const modeLabels = { 'compat-compile': '兼容层编译' };
    const rows = tools.map(item => {
      const ok = item.state === 'ok';
      const soft = item.tier === 'compat';
      const need = item.minimum ? item.minimum : '—';
      const version = item.version ? esc(item.version) : (item.path ? '已安装' : '未安装');
      const modes = Array.isArray(item.modes) && item.modes.length
        ? ' · ' + item.modes.map(name => modeLabels[name] || name).join('/') : '';
      return '<div class="row"><div class="row-main">' +
        '<strong>' + esc(item.label || item.name) + '</strong>' +
        '<small>' + version + (soft ? '' : '（要求 ≥ ' + esc(need) + '）') + modes + '</small>' +
        '</div>' +
        (ok ? '<span class="badge ok">正常</span>'
           : soft ? '<span class="badge warn">兼容层缺</span>'
           : '<span class="badge bad">' + (item.state === 'old' ? '版本低' : '缺失') + '</span>') +
        '</div>';
    });
    let note = '';
    if (report.host && typeof report.host.tmpFreeMiB === 'number') {
      note = '<p class="hint">临时空间 ' + report.host.tmpFreeMiB + ' MiB；源码编译' +
        (report.host.canBuild ? '可用' : '不可用') + '。</p>';
    }
    box.innerHTML = rows.join('') + note;
  }

  async function loadToolDeps() {
    try {
      const data = await apiFetch('api/deps-status', { cache: 'no-store' });
      renderToolDeps(data || {});
    } catch (error) {
      renderToolDeps({ error: error.message });
    }
  }

  async function checkToolDeps() {
    if (isBusy()) return;
    beginBusy('正在检查格式化工具');
    try {
      const data = await apiFetch('api/deps-status', { cache: 'no-store' });
      endBusy();
      renderToolDeps(data || {});
    } catch (error) {
      endBusy();
      setNotice(error.message, 'bad');
    }
  }

  /* 手动校准后端二进制里的 storage.hdl 适配表。

     飞牛更新过存储处理程序后，编译在本应用二进制里的哈希就对不上了，归属功能
     会被后端拒绝。这里改写的是本应用自己的二进制（同长度原地替换，生成 .bak
     备份），改完网关会重载后端让它生效。不做成安装时的自动行为是有意的：
     改自己的可执行文件应该由用户明确触发。 */
  async function calibrateAllowlist() {
    if (isBusy()) return;
    const confirmed = await askConfirm({
      title: '校准适配表',
      body: '把本应用二进制里的 storage.hdl 适配表更新为当前飞牛版本。' +
        '会重写本应用自己的可执行文件（同长度替换，自动生成 .bak 备份）并重载后端。' +
        '不影响已挂载的存储空间和数据。',
      okLabel: '校准',
      danger: false
    });
    if (!confirmed) return;
    beginBusy('正在校准适配表');
    try {
      const data = await postJSON('api/patch-allowlist', {});
      endBusy();
      await refresh(true);
      if (data && data.changed) {
        setNotice('适配表已更新为当前版本。', 'ok',
          data.association_supported === false
            ? '但后端仍报告归属不可用，请刷新页面或重启服务后再看。'
            : '飞牛硬盘归属现在可以使用了。');
      } else {
        setNotice('适配表本来就匹配当前版本，无需改动。', 'ok');
      }
    } catch (error) {
      endBusy();
      setNotice('校准失败：' + error.message, 'bad');
      try { await refresh(true); } catch (_) { /* 保留原始错误 */ }
    }
  }

  /* 把补齐报告里的失败原因摊开：每一项带 action/steps，steps 里有 apt 或编译的
     具体报错。以前只读一个不存在的 data.failed，界面永远显示「完成」。 */
  function depsFailureLines(data) {
    const results = (data && data.results) || [];
    const lines = [];
    results.forEach(function (item) {
      if (item.action !== 'failed' && item.action !== 'skipped') return;
      const badStep = (item.steps || []).filter(function (step) {
        return step.result && step.result !== 'ok';
      }).slice(-1)[0];
      const detail = badStep
        ? (badStep.step + '：' + (badStep.detail || ''))
        : (item.message || '');
      lines.push((item.label || item.name) + (detail ? ' — ' + detail : ''));
    });
    return lines;
  }

  /* ---- 补齐依赖的实时终端：命令先出现，输出后追加 ---- */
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
    pollDepsLog();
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
    if (isBusy()) return;
    const report = state.toolDeps || {};
    const targets = report.installable || [];
    if (!targets.length) return;
    const confirmed = await askConfirm({
      title: '补齐格式化工具',
      body: '将尝试安装：' + targets.join('、') + '。会依次尝试 apt、backports、源码编译，' +
        '最长可能耗时十几分钟。安装期间不要关机；失败不会影响已装功能和已挂载空间。',
      okLabel: '开始安装',
      danger: false
    });
    if (!confirmed) return;
    const btn = $('#deps-install-btn');
    if (btn) btn.disabled = true;

    /* 立刻弹出终端窗口：命令在执行前就写进流里，页面边跑边读，不用等结束。 */
    startDepsConsole();

    try {
      const data = await postJSON('api/deps-install', {});
      const failed = (data && (data.hard_failed || data.failed)) || [];
      const lines = depsFailureLines(data);
      if (failed.length || lines.length) {
        await stopDepsConsole('未补齐：' + lines.slice(0, 4).join('；'));
        setNotice('部分工具未补齐：' + (failed.join('、') || '见上方原因') + '。', 'warn');
      } else {
        await stopDepsConsole('全部就绪，可以关闭这个窗口。');
        setNotice('依赖补齐完成。', 'ok');
      }
      await checkToolDeps();
    } catch (error) {
      await stopDepsConsole('补齐失败：' + error.message);
      setNotice(error.message, 'bad');
    }
  }

  /* ---- 卷记录重建（volumes.json 恢复） ---- */

  function renderReconcile(data) {
    const list = $('#reconcile-list');
    const summary = $('#reconcile-summary');
    const applyBtn = $('#reconcile-apply-btn');
    const report = data || {};
    state.reconcile = report;
    const added = report.added || [];
    const removed = report.removed || [];
    const changed = report.changed || [];
    const warnings = report.warnings || [];
    const actionable = added.length + removed.length + changed.length;

    if (summary) {
      if (report.error) {
        summary.textContent = '记录文件有问题：' + report.error;
      } else if (!actionable && !warnings.length) {
        summary.textContent = '现有 ' + (report.existing || 0) +
          ' 条记录与机器实际状态一致，无需重建。';
      } else {
        summary.textContent = '现有 ' + (report.existing || 0) + ' 条，从机器推导出 ' +
          (report.derived || 0) + ' 条；待写入 ' + actionable + ' 处差异。';
      }
    }
    if (applyBtn) applyBtn.disabled = !actionable;

    if (!list) return;
    const rows = [];
    added.forEach(serial => {
      const record = (report.records || {})[serial] || {};
      rows.push('<div class="row"><div class="row-main"><strong>' + esc(serial) +
        '</strong><small>新增 · ' + esc(record.mode || '') + ' · ' +
        esc(record.mountpoint || '') + '</small></div>' +
        '<span class="badge info">新增</span></div>');
    });
    changed.forEach(serial => {
      const record = (report.records || {})[serial] || {};
      rows.push('<div class="row"><div class="row-main"><strong>' + esc(serial) +
        '</strong><small>更新 · ' + esc(record.mode || '') + ' · ' +
        esc(record.mountpoint || '') + '</small></div>' +
        '<span class="badge warn">更新</span></div>');
    });
    removed.forEach(serial => {
      rows.push('<div class="row"><div class="row-main"><strong>' + esc(serial) +
        '</strong><small>机器上推导不出（盘可能没插），重建时默认保留</small></div>' +
        '<span class="badge muted">保留</span></div>');
    });
    warnings.forEach(text => {
      rows.push('<div class="row"><div class="row-main"><small>' + esc(text) +
        '</small></div></div>');
    });
    if (!rows.length) rows.push('<p class="hint">没有差异。</p>');
    list.innerHTML = rows.join('');
  }

  async function loadReconcile() {
    if (state.reconcile) return;
    try {
      const data = await apiFetch('api/reconcile-status', { cache: 'no-store' });
      renderReconcile(data || {});
    } catch (error) {
      renderReconcile({ error: error.message });
    }
  }

  async function checkReconcile() {
    if (isBusy()) return;
    state.reconcile = null;
    beginBusy('正在从机器实际状态推导卷记录');
    try {
      const data = await apiFetch('api/reconcile-status', { cache: 'no-store' });
      endBusy();
      renderReconcile(data || {});
    } catch (error) {
      endBusy();
      setNotice(error.message, 'bad');
    }
  }

  async function applyReconcile() {
    if (isBusy()) return;
    const report = state.reconcile || {};
    const count = (report.added || []).length + (report.removed || []).length +
      (report.changed || []).length;
    if (!count) return;
    const confirmed = await askConfirm({
      title: '重建卷记录',
      body: '将按检查结果重写卷记录文件（' + count + ' 处差异）。只影响应用自己的记录，' +
        '不会格式化硬盘、不会改动飞牛的存储空间。重建前会自动备份原文件。',
      okLabel: '重建记录',
      danger: false
    });
    if (!confirmed) return;
    beginBusy('正在重建卷记录');
    try {
      const data = await postJSON('api/reconcile-apply', {});
      endBusy();
      state.reconcile = null;
      setNotice((data && data.written ? '已重建 ' + data.written + ' 条卷记录。'
        : '卷记录已重建。'), 'ok');
      await checkReconcile();
      await refresh(true);
    } catch (error) {
      endBusy();
      setNotice(error.message, 'bad');
    }
  }

  async function rebuildRegistry() {
    if (isBusy()) return;
    beginBusy('正在检查可补回的登记');
    let list = [];
    try {
      const data = await apiFetch('api/native-registry', { cache: 'no-store' });
      list = Array.isArray(data && data.records) ? data.records : [];
    } catch (error) {
      endBusy();
      setNotice(error.message, 'bad');
      return;
    }
    endBusy();
    if (!list.length) {
      setNotice('没有发现可安全补回的飞牛原生登记。', 'info');
      return;
    }
    const names = list.map(record => record.serial + ' · ' + record.dm).join('、');
    const confirmed = await askConfirm({
      title: '重建登记',
      body: '将检查以下硬盘现有的 dm-zoned 元数据；未启动的映射会重新启动，再识别飞牛原生 LVM/Btrfs 并补回登记。不会格式化或初始化硬盘：' + names + '。',
      okLabel: '恢复映射并重建登记',
      danger: false
    });
    if (!confirmed) return;
    beginBusy('正在恢复映射并重建登记');
    try {
      const result = await postJSON('api/native-registry', { records: list });
      await refresh(true);
      const count = result && Array.isArray(result.records) ? result.records.length : list.length;
      setNotice('已重建 ' + count + ' 条飞牛原生登记。', 'ok');
    } catch (error) {
      setNotice(error.message, 'bad');
    } finally {
      endBusy();
    }
  }

  /* ------------------------------------------------------------------ */
  /* 端口识别 / 格式化 / USB                                             */
  /* ------------------------------------------------------------------ */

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
    beginBusy('正在对端口执行强制识别');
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

  /* 格式化用途：四种模式单选卡片。可用性来自 api/format-options（后端探测本机
     的 mkfs 工具与版本），读不到时退回内置文案并把模式全部置灰。 */
  /* 格式化弹窗分两个 tab：飞牛空间（由飞牛「存储空间管理」接管）和
     外置存储（本应用挂到 /vol00）。同一个文件系统在两边含义不同，混在一屏里
     用户很难分清「格式化后这块盘归谁管」。 */
  const FNOS_TAB_MODES = ['native', 'fnos-xfs', 'fnos-f2fs', 'fnos-btrfs'];
  function formatTabOf(mode) {
    return FNOS_TAB_MODES.indexOf(mode) >= 0 ? 'fnos' : 'external';
  }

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
    const locationTabs = $('#format-dialog .format-tabs');
    if (locationTabs) locationTabs.style.display = state.disk?.ordinary ? 'none' : '';
    const all = orderedFormatModes();
    // tab 只影响展示；已选模式若不在当前 tab，自动落到该 tab 的推荐项。
    const visible = all.filter(item => formatTabOf(item.id) === state.formatTab);
    if (visible.length && !visible.some(item => item.id === state.formatMode)) {
      const preferred = visible.find(item => item.id === recommended && item.available !== false)
        || visible.find(item => item.available !== false) || visible[0];
      state.formatMode = preferred.id;
    }
    $$('[data-format-tab]').forEach(tab => {
      const active = tab.getAttribute('data-format-tab') === state.formatTab;
      tab.setAttribute('aria-selected', active ? 'true' : 'false');
      tab.classList.toggle('active', active);
    });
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
      else if (!state.formatMode) note.textContent = '没有可用的格式化方式，请先到设置页补齐依赖。';
      else if (isFnosMode(state.formatMode)) {
        note.textContent = '飞牛原生空间（XFS）会挂到 /vol<id>，显示在飞牛「存储空间管理」里；重启后由本应用的自动挂载服务重建 dm 映射。';
      } else note.textContent = '外置盘会挂载到 /vol00/<型号>_<序列号>。';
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
    // 自定义挂载目录名只对外置卷有意义：native 走飞牛的 md/LVM 挂载，
    // fnos-xfs 挂到 /vol<n>，两者的目录名都不由这里决定。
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
        target.textContent += ' 请先解除未由本应用管理的飞牛空间登记。';
      }
    }
    // 预设优先（表格/详情页入口），否则沿用这块盘现有的模式，最后用推荐项。
    const wanted = preset || statusOf(disk).mode || (disk.ordinary ? 'ext4' : '');
    // 这块盘现在是什么用途，就打开对应的 tab：飞牛空间开飞牛空间的分页，
    // 裸盘开外置存储的分页。用户不用先想清楚再找。
    state.formatTab = formatTabOf(pickFormatMode(wanted));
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
      // 四种模式），只把焦点给弹窗本身，不再把焦点滚到最下面的输入框。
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
    // 链路策略只在设置页用得到：进入设置页时重新读一次，实际链路速率才是新的。
    if (name === 'settings') refreshLinkPolicy();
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
    ['[data-service]', element => toggleService(element.dataset.service)],
    ['[data-calibrate]', () => calibrateAllowlist()],
    ['[data-policy]', element => togglePolicy(element.dataset.controller, element.dataset.policy)],
    // 展开/收起必须在 [data-disk-row] 之前：两者元素嵌套，先命中者胜。
    ['[data-expand]', element => toggleDisk(element.dataset.expand)],
    // 详情面板的动作按钮带 data-serial，必须显式传下去；只传 action 会退回
    // state.disk（只有弹窗打开时才有值），点击就静默无响应。
    ['[data-act]', element => runDiskAction(element.dataset.act, element.dataset.serial)],
    ['[data-format]', element => openFormat(state.disk, element.dataset.format)],
    ['[data-reclaim]', element => reclaimZones(element.dataset.reclaim)],
    ['[data-repair]', element => runRepairMapping(element.dataset.repair)],
    ['[data-disk-row]', element => openDisk(element.dataset.diskRow)]
  ];

  function bindEvents() {
    $$('[data-tab]').forEach(button => {
      button.addEventListener('click', () => setTab(button.dataset.tab));
    });

    on('#refresh-btn', 'click', manualRefresh);
    on('#identify-btn', 'click', () => state.diskKind === 'ordinary' ? manualRefresh() : act({ action: 'identify' }));
    on('#identify-force-btn', 'click', () => act({ action: 'identify-force' }));
    on('#port-identify-btn', 'click', openPortDialog);
    on('#usb-scan-btn', 'click', loadUSB);
    on('#rebuild-btn', 'click', rebuildRegistry);
    on('#deps-check-btn', 'click', checkToolDeps);
    on('#deps-install-btn', 'click', installToolDeps);
    const depsFold = $('#deps-fold');
    if (depsFold) {
      depsFold.addEventListener('toggle', event => {
        if (event.target.open && !state.toolDeps) loadToolDeps();
      });
    }
    on('#reconcile-check-btn', 'click', checkReconcile);
    on('#reconcile-apply-btn', 'click', applyReconcile);
    const reconcileFold = $('#reconcile-fold');
    if (reconcileFold) {
      reconcileFold.addEventListener('toggle', event => {
        if (event.target.open) loadReconcile();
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
      const tab = target.closest('[data-format-tab]');
      if (tab) {
        const name = tab.getAttribute('data-format-tab');
        if (name && name !== state.formatTab) {
          state.formatTab = name;
          renderFormatModes();
          syncFormatMode();
        }
        return;
      }
      const card = target.closest('[data-format-mode]');
      if (!card || card.disabled) return;
      event.preventDefault();
      selectFormatMode(card.dataset.formatMode);
    });

    // 链路策略控件是每次渲染重建的，用委托监听，不随 innerHTML 失效。
    document.addEventListener('change', event => {
      const target = event.target;
      if (!target || target.id !== 'link-speed') return;
      setLinkSpeed(target.value);
    });

    document.addEventListener('click', event => {
      const target = event.target;
      if (!target || typeof target.closest !== 'function') return;
      if (target.closest('[data-link-alpm]')) {
        toggleLinkAlpm();
        return;
      }
      if (target.closest('#link-save')) {
        saveLinkPolicy();
        return;
      }
      if (target.closest('#link-refresh')) {
        state.linkDraft = null;
        refreshLinkPolicy();
        return;
      }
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
