"""Simulated AHCI topology and systemd calls. No live disk operations."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/bin"))
import boot_identify as boot

PCI = '0000:02:00.0'


class BootTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.var = Path(tmp.name)
        self.sys = self.var / "sys"
        self.ids = self.var / "by-id"
        self.ids.mkdir()
        self.system = self.var / "system"
        self.system.mkdir()
        self.args = (self.var, self.var, self.sys, self.ids)
        boot.save(self.var / 'volumes.json', {'HC1': {'mode': 'xfs-zoned'}, 'SSD': {'mode': 'ext4'}})
        boot.save(self.var / 'config.json', {'disks': [{'serial': 'HC2'}]})
        mock = patch.object(boot, 'boot_id', return_value='boot-a')
        mock.start()
        self.addCleanup(mock.stop)
        self.port(7, 1)
        self.port(8, 2)

    def port(self, ata, number):
        host = self.sys / f'devices/{PCI}/ata{ata}/host{ata}'
        host.mkdir(parents=True)
        (host / 'proc_name').write_text('ahci')
        link = self.sys / f'class/scsi_host/host{ata}'
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(host)
        port = self.sys / f'class/ata_port/ata{ata}'
        port.mkdir(parents=True)
        (port / 'port_no').write_text(str(number))

    def online(self, ata, serial):
        disk = self.sys / f'devices/{PCI}/ata{ata}/host{ata}/block/sd{ata}'
        (disk / 'queue').mkdir(parents=True, exist_ok=True)
        (disk / 'queue/zoned').write_text('host-managed')
        link = self.sys / f'class/block/sd{ata}'
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.exists():
            link.symlink_to(disk)
        (self.ids / f'ata-HGST_{serial}').symlink_to(disk)

    @patch.object(boot.subprocess, 'run')
    def test_timeout_visible(self, cmd):
        boot.report(self.var, '正在识别', running=True)
        cmd.return_value.stdout = 'ActiveState=failed\nResult=timeout\n'
        self.assertIn('timeout', boot.status(self.var))

    def test_backfill_move_and_remove(self):
        self.online(7,'HC1')
        self.online(8,'HC2')
        self.assertEqual(boot.snapshot(*self.args[1:])[2], {'HC1':[PCI,0], 'HC2':[PCI,1]})
        (self.ids / 'ata-HGST_HC1').unlink()
        self.port(9, 3)
        self.online(9,'HC1')
        boot.save(self.var / 'config.json', {})
        self.assertEqual(boot.snapshot(*self.args[1:])[2], {'HC1':[PCI,2]})

    @patch.object(boot,'identify')
    def test_renumber(self, probe):
        self.online(7,'HC1')
        boot.snapshot(*self.args[1:])
        (self.ids / 'ata-HGST_HC1').unlink()
        (self.sys / 'class/scsi_host/host7').unlink()
        self.port(12, 1)
        probe.side_effect = lambda *args: self.online(12, 'HC1')
        self.assertIn('HC1 · '+PCI+'/ata12 已恢复',boot.recover(*self.args))
        probe.assert_called_once_with(self.var,self.var,self.sys,PCI+'/ata12')

    @patch.object(boot,'identify')
    def test_occupied_and_online(self, probe):
        self.online(7,'HC1')
        self.online(8,'HC2')
        boot.snapshot(*self.args[1:])
        (self.ids / 'ata-HGST_HC2').unlink()
        (self.sys / 'class/scsi_device/8:0:0:0').mkdir(parents=True)
        self.assertIn('已有设备',boot.recover(*self.args))
        probe.assert_not_called()

    @patch.object(boot.time,'sleep')
    @patch.object(boot,'identify')
    def test_two_ports_wrong_serial(self, probe, sleep):
        boot.save(self.var/'registered-ports.json', {'HC1':[PCI,0], 'HC2':[PCI,1]})
        probe.side_effect = [ValueError("探针失败"), {}]
        result = boot.recover(*self.args)
        self.assertIn('探针失败',result)
        self.assertIn('未找到匹配',result)
        self.assertEqual(probe.call_count,2)
        sleep.assert_called_once()

    @patch.object(boot,'remember')
    @patch.object(boot,'control')
    def test_existing_service(self, ctl, remember):
        (self.system / boot.UNIT).touch()
        boot.startup(self.var, self.var, self.system)
        self.assertEqual(ctl.call_args_list, [call('daemon-reload'), call('enable',boot.UNIT),
                                              call('start','--no-block',boot.UNIT)])
        wants = self.system / 'multi-user.target.wants'
        wants.mkdir()
        (wants / boot.UNIT).touch()
        (wants / 'smr-manager-automount.service').touch()
        boot.startup(self.var, self.var, self.system)
        ctl.assert_called_with('start','--no-block',boot.UNIT,'smr-manager-automount.service')
        ctl.reset_mock()
        boot.report(self.var, "本次开机已运行")
        boot.startup(self.var, self.var, self.system)
        ctl.assert_not_called()
        self.assertEqual(boot.status(self.var), "本次开机已运行")

    @patch.object(boot,'remember')
    @patch.object(boot,'control')
    def test_disabled(self, ctl, remember):
        boot.save(self.var / 'config.json', {'services':{'identify':False}})
        boot.startup(self.var,self.var,self.system)
        ctl.assert_not_called()
        self.assertEqual(boot.run(self.var,self.var),0)

    @patch.object(boot,'identify')
    @patch.object(boot.subprocess,'run')
    def test_boot_checks_registry_after_normal_scan(self, binary, probe):
        self.online(7,'HC1')
        self.online(8,'HC2')
        boot.snapshot(*self.args[1:])
        for link in self.ids.iterdir():
            link.unlink()
        def regular(cmd, **kwargs):
            self.assertEqual(cmd[-2:], ['--task', 'identify'])
            self.online(7,'HC1')
            return boot.subprocess.CompletedProcess(cmd, 0)
        binary.side_effect = regular
        probe.side_effect = lambda *args: self.online(8,'HC2')
        self.assertEqual(boot.run(*self.args),0)
        probe.assert_called_once_with(self.var,self.var,self.sys,PCI+'/ata8')
        self.assertIn('强制探测 1 块',boot.status(self.var))
        self.assertIn('HC2 · '+PCI+'/ata8 已恢复',boot.status(self.var))

    @patch.object(boot,'identify')
    @patch.object(boot.subprocess,'run',side_effect=boot.subprocess.TimeoutExpired('identify',300))
    def test_timeout_does_not_skip_registered_ports(self, binary, probe):
        boot.save(self.var/'registered-ports.json', {'HC1':[PCI,0]})
        self.assertNotEqual(boot.run(*self.args),0)
        probe.assert_called_once_with(self.var,self.var,self.sys,PCI+'/ata7')
        self.assertIn('HC2 未记录端口',boot.status(self.var))

    @patch.object(boot,'recover',return_value='已恢复')
    @patch.object(boot.subprocess,'run')
    def test_service(self, binary, recover):
        binary.return_value.returncode = 0
        self.assertEqual(boot.run(self.var,self.var),0)
        self.assertEqual(binary.call_args.args[0][-2:],['--task','identify'])
        recover.assert_called_once()
        self.assertIn('已恢复',boot.status(self.var))


if __name__ == '__main__':
    unittest.main()
