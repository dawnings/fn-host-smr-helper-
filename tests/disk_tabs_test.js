const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const app = fs.readFileSync(path.join(__dirname, '../app/www/app.js'), 'utf8');
const elements = {};
const document = {
  querySelector(selector) { return elements[selector] ||= { style: {} }; },
  querySelectorAll() { return []; },
};
vm.runInNewContext(app.replace('  init();', `
  const bundled = toolRow({name:'mkfs.xfs',version:'6.15.0',ok:true,source:'bundled',path:'/app/compat/tools/mkfs.xfs'});
  assert.match(bundled,/应用内置/);
  assert(bundled.includes('/app/compat/tools/mkfs.xfs'));
  const link = toolRow({name:'gcc',ok:true,source:'system',path:'/usr/bin/gcc',real_path:'/usr/bin/gcc-12'});
  assert.match(link,/系统安装/);
  assert(link.includes('链接目标') && link.includes('/usr/bin/gcc-12'));
  const missing = toolRow({name:'make',source:'missing',ok:false,path:''});
  assert.match(missing,/未找到可用路径/);
  assert.doesNotMatch(missing,/系统安装|应用内置/);
  assert(!toolRow({name:'gcc',path:'<bad>',source:'system'}).includes('<bad>'));
  const disk = {name:'sdb', serial:'SSD1', ordinary:true, mounts:[], upper:[], model:'SSD'};
  state.automount={ordinary:[disk], records:[], mappings:{sda:[{kernel:'dm-4',mounted:true}]}};
  state.data={disks:[{serial:'HGST1',name:'sda',upper:['dm-4'],busy:true,mounts:['/vol5'],fstype:'xfs'},{serial:'',name:'dm-4'}]};
  state.expanded.HGST1=true;
  renderDiskTable(state.data);
  assert.match($('#disk-table').innerHTML,/HGST1/);
  assert.doesNotMatch($('#disk-table').innerHTML,/SSD1|序列号未知/);
  assert.match($('#disk-table').innerHTML,/disabled>删除映射 dm-4/);
  const systemDisk = state.data.disks[0];
  systemDisk.fstype = 'f2fs';
  state.expanded.HGST1 = false;
  for (const n of [1,2]) {
    const serial = 'MEDIA' + n;
    state.data.disks.push({serial, name:'sd' + n, mounts:[], fstype:'xfs'});
    state.automount.records.push({serial, mode:'xfs-zoned', state:'mounted', mountpoint:'/vol00/media' + n});
  }
  renderDiskTable(state.data);
  const table = $('#disk-table').innerHTML;
  assert.match(table, /存储空间 5/);
  assert.equal(table.split('<strong>外置卷</strong>').length, 3);
  assert(table.includes('/vol00/media1') && table.includes('/vol00/media2'));
  for (const item of [systemDisk, state.data.disks[2], state.data.disks[3]]) {
    assert.equal(diskActionsHtml(item, statusOf(item)).split('data-act="format"').length, 2);
  }
  assert.match(statusOf(systemDisk).fileSystem, /F2FS/);
  assert.match(statusOf(state.data.disks[2]).fileSystem, /XFS/);
  state.diskKind='ordinary';
  renderDiskTable(state.data);
  assert.match($('#disk-table').innerHTML,/SSD1/);
  assert.doesNotMatch($('#disk-table').innerHTML,/HGST1|dm-4/);
  state.disk=disk;
  state.formatOptions = [...Object.keys(PLAIN_LABELS).map(id=>({id,ordinary:true,available:true})),
    {id:'xfs-zoned',ordinary:false,available:true}];
  assert.equal(orderedFormatModes().length,4);
  assert.equal(primaryOf(disk,statusOf(disk)).type,'format');
  Object.assign(disk,{blocked:'occupied', mounts:['/vol3'], pttype:'gpt', filesystems:{'/vol3':'btrfs'}});
  renderDiskTable(state.data);
  assert.match($('#disk-table').innerHTML,/存储空间 3/);
  assert.doesNotMatch($('#disk-table').innerHTML,/gpt/i);
  assert.equal(statusOf(disk).fileSystem,'Btrfs');
  disk.blocked='';
  assert.match(diskDetailHtml(disk,statusOf(disk)),/data-act="format"/);
  disk.blocked='系统盘';
  disk.mounts=['/','/boot/efi','/vol1'];
  disk.filesystems={'/':'ext4','/boot/efi':'vfat','/vol1':'xfs'};
  assert.equal(statusOf(disk).purpose,'系统盘 / 存储空间 1');
  assert.equal(statusOf(disk).location,'/vol1');
  assert.match(diskDetailHtml(disk,statusOf(disk)), /GPT/);
  assert.match(statusOf(disk).fileSystem,/EXT4.*vfat.*XFS/);
  assert.equal(primaryOf(disk,statusOf(disk)).type,'detail');
  assert.equal(actionsOf(statusOf(disk)).join(','),'format');
  state.disk=state.data.disks[0];
  assert.equal(formatModes().map(m=>m.id).join(','),'xfs-zoned');
`), {assert, document, location:{pathname:'/app/'}, console});
