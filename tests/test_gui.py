import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
import json
import threading
import unittest
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt,QEvent
from PySide6.QtTest import QTest
import app
from oplus_tool.catalog import Catalog,Package
from oplus_tool import payload,adb,tracker
from tests.fixtures import make_payload

class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.qt=QApplication.instance() or QApplication([])
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        with patch.object(app.Window,'scan_devices',lambda self:None):self.win=app.Window(True)
        self.win.catalog=Catalog(self.root/'catalog.db');self.win.params['model'].setText('PHY110');self.win.params['region'].setCurrentText('cn')
    def tearDown(self):
        self.win.catalog_timer.stop();self.win.hide();self.win.deleteLater()
        self.qt.sendPostedEvents(None,QEvent.DeferredDelete);self.qt.processEvents();self.tmp.cleanup()
    def test_filters_copy_same_version_packages_and_source_invalidation(self):
        packages=[Package('PHY110','cn','正式版',kind,'PHY110_17.0.0.100(CN01)','OTA','System','https://test/'+kind+'.zip',major='17',base_version='OLD' if kind=='增量包' else '') for kind in ('全量包','增量包')]
        self.win.catalog.put(packages);self.win.load_catalog();self.assertEqual(self.win.package_table.rowCount(),2)
        self.win.kind_filter.setCurrentText('增量包');self.assertEqual(self.win.package_table.rowCount(),1)
        self.win.copy_package_name(0,0);self.assertEqual(self.qt.clipboard().text(),'OTA')
        self.win.search.setText('missing');self.assertEqual(self.win.package_table.rowCount(),0)
        archive,_=make_payload(self.root);self.win.info=payload.inspect(str(archive));self.win.populate_images();self.win.check_images(True)
        self.assertEqual(len(self.win.image_names()),3);self.win.image_search.setText('boot');self.assertEqual(len(self.win.image_names()),3)
        self.win.source_edit.setText('other.zip');self.assertIsNone(self.win.info);self.assertEqual(self.win.image_table.rowCount(),0)
    def test_large_firmware_progress_uses_64bit_values(self):
        signals=app.JobSignals();signals.progress.connect(self.win.set_progress)
        signals.progress.emit(5*1024**3,10*1024**3,'大型固件下载')
        self.assertEqual(self.win.progress.value(),500)
    def test_nv_change_switches_selected_record_and_clears_online_source(self):
        from dataclasses import replace
        first = Package('PHY110', 'cn', '正式版', '全量包', '17.0', 'OTA', 'System',
                        'https://example.invalid/current.zip', recipe={'nvid': '10010111'})
        second = replace(first, url='https://example.invalid/other.zip', recipe={'nvid': '10011000'})
        self.win.catalog.put([first, second])
        self.win.params['nvid'].setText('10010111')
        self.win.load_catalog()
        self.assertEqual(self.win.selected_package.id, first.id)
        self.win.source_mode.setCurrentIndex(1)
        self.win.online_combo.setCurrentIndex(self.win.online_combo.findData(first.id))
        self.win.source_edit.setText(first.url)
        self.win.params['nvid'].setText('10011000')
        self.assertEqual([p.id for p in self.win.packages], [second.id])
        self.assertEqual(self.win.selected_package.id, second.id)
        self.assertEqual(self.win.url_edit.text(), second.url)
        self.assertEqual(self.win.online_combo.findData(first.id), -1)
        self.assertEqual(self.win.source_edit.text(), '')

    def test_reclassified_opex_invalidates_loaded_and_inflight_online_images(self):
        from dataclasses import replace
        from oplus_tool.catalog import MANIFEST_EVIDENCE
        old = Package('PHY110', 'cn', '正式版', '全量包', '17.0Patch01', 'OTA', 'OPEX',
                      'https://old.invalid/a.zip', sha256='a' * 64, evidence=MANIFEST_EVIDENCE)
        corrected = replace(old, kind='补丁包', base_version='适用底包: 17.0', evidence='OPEX',
                            url='https://new.invalid/b.zip')
        archive, _ = make_payload(self.root)
        info = payload.inspect(str(archive))
        self.win.catalog.put([old])
        self.win.load_catalog()
        with patch.object(self.win, 'start_job') as start:
            self.win.use_online_package()
            start.call_args.args[1](info)
            self.assertEqual(self.win.image_table.rowCount(), 3)
            self.win.inspect_source()
            pending = start.call_args.args[1]
            self.win.catalog.put([corrected])
            self.win.load_catalog()
            self.assertEqual(self.win.source_edit.text(), '')
            self.assertIsNone(self.win.info)
            self.assertEqual(self.win.image_table.rowCount(), 0)
            self.assertEqual(self.win.online_combo.count(), 1)
            self.win.source_edit.setText(old.url)
            pending(info)
            self.assertIsNone(self.win.info)
            self.assertEqual(self.win.image_table.rowCount(), 0)
            start.reset_mock()
            self.win.extract_images()
            start.assert_not_called()
        for source in (str(archive), 'https://independent.invalid/firmware.zip'):
            with self.subTest(source=source):
                self.win.source_mode.setCurrentIndex(int(source.startswith('https:')))
                self.win.source_edit.setText(source)
                self.win.info = info
                self.win.populate_images()
                self.win.load_catalog()
                self.assertEqual(self.win.source_edit.text(), source)
                self.assertIs(self.win.info, info)
    def wait_job(self):
        deadline=time.monotonic()+3
        while self.win.job and time.monotonic()<deadline:
            self.qt.processEvents();QTest.qWait(10)
        self.assertIsNone(self.win.job)
    def connect_device(self,serial='SERIAL'):
        device=adb.Device(serial,name='OPPO',model='PHY110',region='cn',ota='PHY110_11.A')
        self.win.devices_found(([device],[]));return device
    def test_root_is_manual_and_scoped_to_selected_device(self):
        guid='a1'*32;duid='B2'*32
        result=adb.RootIdentifiers('SERIAL',guid,duid)
        with patch.object(adb,'read_root_identifiers',return_value=result) as reader:
            self.assertFalse(self.win.root_button.isEnabled());self.connect_device();reader.assert_not_called()
            self.assertTrue(self.win.root_button.isEnabled());self.win.root_button.click();self.wait_job()
            self.assertEqual(reader.call_args.args[0],'SERIAL')
            self.assertEqual(self.win.params['guid'].text(),guid);self.assertEqual(self.win.params['duid'].text(),duid)
            self.assertNotIn(guid,self.win.log_view.toPlainText());self.assertNotIn(duid,self.win.log_view.toPlainText())
            self.connect_device();reader.assert_called_once();self.assertEqual(self.win.params['guid'].text(),guid)
            self.connect_device('OTHER');self.assertEqual(self.win.params['guid'].text(),'');reader.assert_called_once()
    def test_partial_root_read_retains_existing_input(self):
        self.connect_device();original='c3'*32;self.win.params['guid'].setText(original)
        result=adb.RootIdentifiers('SERIAL',duid='B2'*32,notes=['GUID 配置未找到，保留已有输入。'])
        with patch.object(adb,'read_root_identifiers',return_value=result):
            self.win.root_button.click();self.wait_job()
        self.assertEqual(self.win.params['guid'].text(),original);self.assertEqual(self.win.params['duid'].text(),'B2'*32)
    def test_completion_status_uses_available_width(self):
        self.qt.setStyleSheet(app.STYLE)
        text='查询完成：本轮返回 13 条包记录（含重复）；网络或服务器异常 0 次。'
        self.win.set_progress(1,1,text);self.win.tabs.setCurrentIndex(1)
        for width in (1060,1380):
            self.win.resize(width,840);self.win.show();self.qt.processEvents()
            self.assertGreater(self.win.status.width(),width*.55)
            self.assertGreaterEqual(self.win.status.height(),self.win.status.heightForWidth(self.win.status.width()))
            self.assertEqual(self.win.status.text(),text);self.assertGreaterEqual(self.win.progress.height(),18)
    def choose_model(self,code):
        self.win.target_mode.setCurrentIndex(1);self.win.model_search.clear()
        self.win.model_combo.setCurrentIndex(self.win.model_combo.findData(code));self.win.apply_model_button.click()
    def test_manual_model_clears_device_identity_and_never_requests_root(self):
        self.connect_device();self.win.params['guid'].setText('ab'*32);self.win.params['duid'].setText('cd'*32)
        self.win.params['project'].setText('12345');self.win.params['serial'].setText('PRIVATE')
        self.win.components.setText('system:PHY110_11.A');self.win.params['extra_versions'].setText('PHY110_11.A')
        with patch.object(adb,'read_root_identifiers') as root:
            self.choose_model('PKB110')
            self.assertIsNone(self.win.current_device);self.assertFalse(self.win.root_button.isEnabled())
            self.win.root_button.click();root.assert_not_called()
        opts=self.win.get_options();opts.validate()
        self.assertEqual((opts.model,opts.region,opts.nvid),('PKB110','cn','10010111'))
        for field in ('guid','duid','serial','project','ota','components','extra_versions'):self.assertEqual(getattr(opts,field),'')
        self.assertIn('Find X8',self.win.device_labels['name'].text())
        self.assertIn('OP5A3DL1',self.win.device_labels['model'].text())
        jobs=tracker.build_queries(opts)
        self.assertTrue(jobs);self.assertTrue(all(c.ota_version.startswith('PKB110_') and not c.components_input for _,c in jobs))
    def test_adb_refresh_preserves_manual_target_and_can_switch_back(self):
        device=self.connect_device();self.choose_model('PKB110')
        self.win.params['ota'].setText('PKB110_11.A');self.win.devices_found(([device],[]))
        self.assertEqual(self.win.params['model'].text(),'PKB110');self.assertEqual(self.win.params['ota'].text(),'PKB110_11.A')
        self.win.devices_found(([],[]));self.assertEqual(self.win.params['model'].text(),'PKB110')
        with patch.object(self.win,'query_firmware') as query:
            self.win.query_connected_device(device);query.assert_not_called()
        self.win.devices_found(([device],[]));self.win.target_mode.setCurrentIndex(0)
        self.assertIs(self.win.current_device,device);self.assertEqual(self.win.params['model'].text(),'PHY110')
        self.assertTrue(self.win.root_button.isEnabled())
    def test_manual_search_custom_model_and_unknown_region(self):
        self.win.target_mode.setCurrentIndex(1);self.win.model_search.setText('find x8 PKB110')
        self.assertEqual(self.win.model_combo.count(),3)
        self.assertEqual(self.win.model_combo.itemData(1),'PKB110')
        self.win.model_search.clear()
        international=next(p for p in self.win.model_profiles if p.brand=='OPPO' and p.model.startswith('CPH'))
        self.choose_model(international.model)
        self.assertEqual(self.win.params['region'].currentData(),'');self.assertEqual(self.win.params['nvid'].text(),'')
        with self.assertRaises(ValueError):self.win.get_options().validate()
        self.win.params['region'].setCurrentText('eu');self.win.region_changed()
        opts=self.win.get_options();opts.validate();self.assertEqual(opts.nvid,tracker.upstream.REGION_CONFIG['eu']['carrier_id'])
        self.win.model_combo.setCurrentIndex(self.win.model_combo.findData('__custom__'));self.win.apply_manual_model()
        self.assertEqual(self.win.params['model'].text(),'');self.assertEqual(self.win.params['nvid'].text(),'')
        self.win.params['model'].setText('TEST123');self.win.params['region'].setCurrentText('cn');self.win.region_changed()
        self.win.get_options().validate()
    def test_push_file_picker_keeps_selected_downgrade_record(self):
        record = Package('PHY110','cn','降级包','全量包','16','OTA','System','',
                         recipe={'downgrade':True},md5='a'*32)
        self.win.load_catalog();self.win.catalog_timer.stop()
        self.win.selected_package = record
        self.win.settings['download_dir'] = str(self.root)
        file = self.root/'renamed.ozip'
        with patch.object(app.QMessageBox,'question',return_value=app.QMessageBox.Yes), \
             patch.object(app.QFileDialog,'getOpenFileName',return_value=(str(file),'')), \
             patch.object(self.win,'do_push_package') as submit:
            self.win.push_selected_package()
            submit.assert_called_once_with(file,record)

    def test_push_dialog_requires_the_version_and_size_returned_by_the_updater(self):
        device = adb.Device('SERIAL', name='Test device', model='PHY110')
        self.win.current_device = device
        file = self.root / 'firmware.zip'
        file.write_bytes(b'test entry point')
        preview = 'PHY110_17.0.0.100 | 8.65 GB'
        with patch.object(app.QMessageBox, 'warning', return_value=app.QMessageBox.Yes), \
             patch.object(self.win, 'start_job') as start, \
             patch.object(app.push, 'push_and_install', return_value=preview), \
             patch.object(app.QMessageBox, 'information') as info, \
             patch.object(self.win, 'show_error') as error:
            self.win.do_push_package(file)
            work, done, _ = start.call_args.args
            done(None)
            error.assert_called_once()
            info.assert_not_called()
            done(work(None, app.JobSignals()))
            self.assertIn(preview, info.call_args.args[2])
            self.assertIn(preview, self.win.status.text())

    def test_manual_query_to_online_images_is_scoped_to_model(self):
        archive,_=make_payload(self.root);info=payload.inspect(str(archive))
        p=Package('PKB110','cn','正式版','全量包','PKB110_16.0.0','PKB110_11.F','System','https://example.invalid/pkb110.zip',major='16')
        def query(opts,cancel,progress,log,emit,cached,baselines):
            self.assertEqual(opts.model,'PKB110');self.assertEqual(opts.ota,'');emit([p]);return [p]
        self.choose_model('PKB110')
        with patch.object(tracker,'query_all',side_effect=query):self.win.query_firmware();self.wait_job()
        self.assertEqual(self.win.package_table.rowCount(),1)
        with patch.object(tracker,'resolve_url',side_effect=lambda url, **kw:url),patch.object(payload,'inspect',return_value=info) as inspect:
            self.win.use_online_package();self.wait_job()
            inspect.assert_called_once();self.assertEqual(inspect.call_args.args[0],p.url)
        self.assertEqual(self.win.image_table.rowCount(),3);self.assertIs(self.win.info,info)
        self.choose_model('PHY110')
        self.assertEqual(self.win.package_table.rowCount(),0);self.assertEqual(self.win.online_combo.count(),1)
        self.assertEqual(self.win.source_edit.text(),'');self.assertIsNone(self.win.info)
    def test_manual_switch_keeps_local_source_and_locks_during_job(self):
        archive,_=make_payload(self.root);self.win.source_edit.setText(str(archive));self.win.info=payload.inspect(str(archive))
        self.choose_model('PKB110');self.assertIsNotNone(self.win.info);self.assertEqual(self.win.source_edit.text(),str(archive))
        self.win.start_job(lambda c,s:None)
        self.assertFalse(self.win.target_mode.isEnabled());self.assertFalse(self.win.model_combo.isEnabled())
        self.assertFalse(self.win.params['model'].isEnabled());self.assertFalse(self.win.params['nvid'].isEnabled())
        self.wait_job();self.assertTrue(self.win.target_mode.isEnabled());self.assertTrue(self.win.model_combo.isEnabled())

    def test_scan_is_cancellable_and_serialized_with_other_tasks(self):
        started = threading.Event()
        current = self.connect_device()
        def scan(custom, *, cancel):
            started.set()
            if not cancel.wait(3):raise AssertionError('scan cancellation not delivered')
            return [], []
        with patch.object(adb, 'scan', side_effect=scan):
            self.win.scan_devices()
            self.assertTrue(started.wait(3))
            self.assertFalse(self.win.start_job(lambda c, s: None))
            self.assertFalse(self.win.query_button.isEnabled())
            self.win.cancel_button.click()
            deadline = time.monotonic() + 3
            while self.win.scan_job and time.monotonic() < deadline:
                self.qt.processEvents();QTest.qWait(10)
            self.assertIsNone(self.win.scan_job)
        self.assertIs(self.win.current_device, current)
        self.assertTrue(self.win.scan_button.isEnabled())

    def test_scope_clears_pasted_url_even_when_local_mode_is_selected(self):
        self.win.load_catalog()
        url = 'https://example.invalid/old.zip'
        self.win.source_edit.setText(url)
        self.choose_model('PKB110')
        self.assertEqual(self.win.source_edit.text(), '')

    def test_saved_default_folder_excludes_the_suggested_package_subdirectory(self):
        self.win.catalog.put([Package('PHY110','cn','正式版','全量包','17','OTA','System',
                                      'https://example.invalid/update.ozip?key=1')])
        self.win.load_catalog()
        self.win.output_edit.setText(str(self.root))
        with patch.object(self.win, 'inspect_source'), patch.object(app, 'DATA', self.root):
            self.win.use_online_package()
            suggestion = Path(self.win.output_edit.text())
            self.assertEqual(suggestion.parent, self.root)
            self.win.save_settings()
            settings = json.loads((self.root / 'settings.json').read_text(encoding='utf-8'))
            self.assertEqual(settings['output_dir'], str(self.root))
            self.win.use_online_package()
            self.assertEqual(Path(self.win.output_edit.text()), suggestion)
        self.assertTrue(app.package_filename(self.win.selected_package).endswith('.ozip'))

if __name__=='__main__':unittest.main(verbosity=2)
