"""Discovery, automatic roles and editable table tests; no hardware access."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from bronkhorst_gui import ArduinoNMRService, ConfigStore, SerialService
from connection_helpers import AUTO_PORT, candidate_ports, infer_gas_role
import test_manual_controls as manual


def port(name, vid=0x0403, description='USB Serial'):
    return SimpleNamespace(device=name, vid=vid, description=description)


class ClassificationTests(unittest.TestCase):
    def test_gases_are_classified_without_guessing_mixtures_or_oxygenated_compounds(self):
        for gas in ('H2', 'H₂', 'Hydrogen', 'Водород', 'p-H2'):
            self.assertEqual(infer_gas_role(gas), 'H2')
        for gas in ('C2H4', 'C₄H₆', 'CH4', 'CxHy', 'C_xH_y', 'C2H4 (Ethylene)', 'Butadiene', 'Бутадиен'):
            self.assertEqual(infer_gas_role(gas), 'Alkene')
        for gas in ('He', 'Ar', 'N2', 'CO2', 'CO', 'C2H5OH', 'CH3OH', 'H2/He', '20% H2 + N2'):
            self.assertEqual(infer_gas_role(gas), 'Other')
        self.assertEqual(infer_gas_role('Unknown'), 'Unassigned')

    def test_numbered_profile_names_keep_the_gas_role_without_accepting_blends(self):
        for gas in ('C3H6 #3', 'C₃H₆ #3', 'C3H6#3', 'C2H4 # 12', 'Butadiene #2'):
            self.assertEqual(infer_gas_role(gas), 'Alkene', gas)
        self.assertEqual(infer_gas_role('H2 #1'), 'H2')
        for gas in ('N2 #3', 'He #2', 'CO2 #3', 'H2/N2 #3', 'C3H6 #3 + N2'):
            self.assertEqual(infer_gas_role(gas), 'Other', gas)

    def test_port_hints_are_only_ordering_and_known_arduino_is_not_probed_as_mfc(self):
        ports = [port('COM3'), port('COM4', 0x1A86), port('COM5', 0x2341, 'Arduino Uno'), port('COM1', None)]
        self.assertEqual(candidate_ports(ports), ['COM3', 'COM4'])
        self.assertEqual(candidate_ports(ports, arduino=True), ['COM5', 'COM4', 'COM3'])
        self.assertEqual(candidate_ports(ports, arduino=True, exclude=['COM3', 'COM5'], preferred='COM3'), ['COM4'])
        self.assertIn('COM1', candidate_ports(ports, include_non_usb=True))

    def test_legacy_read_modes_do_not_disable_control_and_overrides_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            path.write_text(json.dumps({'device_modes': {'A': 'Read flow'}}), encoding='utf8')
            store = ConfigStore(path)
            self.assertEqual(store.device_modes['A'], 'Set flow')
            store.save_role_overrides({'A': 'Other'})
            self.assertEqual(ConfigStore(path).role_overrides, {'A': 'Other'})


class DiscoveryServiceTests(unittest.TestCase):
    def test_selected_mfc_ports_connect_independently_without_writes(self):
        service = SerialService({'baudrate': 38400, 'timeout_s': .4}, {'probe_timeout_s': .5}, queue.Queue())
        service._discard_client = Mock()
        client = Mock()
        service._client = Mock(return_value=client)
        service._probe = Mock(side_effect=[manual.device('A', 'COM3'), manual.device('B', 'COM4')])
        service._apply = Mock()
        with patch('bronkhorst_gui.list_ports.comports', return_value=[port('COM3'), port('COM4')]):
            service._connect_port('COM3')
            service._connect_port('COM4')
        self.assertEqual(set(service.devices), {'A', 'B'})
        self.assertEqual(service.connected_ports, {'COM3', 'COM4'})
        self.assertEqual([call.args[1] for call in service._probe.call_args_list], ['COM3', 'COM4'])
        service._apply.assert_not_called()
        client.writeParameter.assert_not_called()

    def test_transient_identification_error_is_retried_without_removing_first_mfc(self):
        service = SerialService({'baudrate': 38400}, {}, queue.Queue())
        service.devices = {'A': manual.device('A', 'COM3')}
        service._client = Mock()
        service._discard_client = Mock()
        service._probe = Mock(side_effect=[IOError('late response'), manual.device('B', 'COM4')])
        with patch('bronkhorst_gui.list_ports.comports', return_value=[port('COM4')]), patch('bronkhorst_gui.time.sleep'):
            service._connect_port('COM4')
        self.assertEqual(set(service.devices), {'A', 'B'})
        self.assertEqual(service._probe.call_count, 2)

    def test_arduino_search_checks_identity_and_skips_mfc_ports(self):
        service = ArduinoNMRService({'port': '', 'startup_timeout_s': 1}, queue.Queue())
        def connect(settings, **kwargs):
            self.assertTrue(kwargs['require_identity'])
            if settings['port'] == 'COM4':
                raise TimeoutError('not our firmware')
            service.settings = dict(settings)
            service.ready = True
        service._connect = Mock(side_effect=connect)
        ports = [port('COM3'), port('COM4', 0x1A86), port('COM5')]
        with patch('bronkhorst_gui.list_ports.comports', return_value=ports):
            result = service._auto_connect({'settings': {'baudrate': 115200}, 'exclude_ports': ['COM3']})
        self.assertEqual(result['port'], 'COM5')
        self.assertEqual([call.args[0]['port'] for call in service._connect.call_args_list], ['COM4', 'COM5'])

    def test_generic_ready_is_not_accepted_as_our_arduino(self):
        service = ArduinoNMRService({}, queue.Queue())
        ticks = iter(i / 10 for i in range(100))
        service._read_line = Mock(return_value='READY')
        with patch('bronkhorst_gui.serial.Serial') as opened, patch('bronkhorst_gui.time.monotonic', side_effect=lambda: next(ticks)):
            with self.assertRaises(TimeoutError):
                service._connect({'port': 'COM_TEST', 'baudrate': 115200, 'startup_timeout_s': .5}, require_identity=True)
        self.assertFalse(service.ready)
        opened.return_value.write.assert_not_called()
        opened.return_value.close.assert_called()

    def test_current_firmware_identity_is_accepted_without_output_commands(self):
        service = ArduinoNMRService({}, queue.Queue())
        ticks = iter(i / 10 for i in range(100))
        service._read_line = Mock(side_effect=['CAPABILITIES NMR RELAYS_D4_D5', 'CAPABILITY RELAY_MASK', 'READY'])
        with patch('bronkhorst_gui.serial.Serial') as opened, patch('bronkhorst_gui.time.monotonic', side_effect=lambda: next(ticks)):
            service._connect({'port': 'COM_TEST', 'baudrate': 115200, 'startup_timeout_s': 1}, require_identity=True)
        self.assertTrue(service.ready)
        opened.return_value.write.assert_not_called()


class ConnectionGUITests(unittest.TestCase):
    setUp = manual.ManualControlsTests.setUp
    tearDown = manual.ManualControlsTests.tearDown

    def test_auto_roles_change_with_profile_but_explicit_override_survives(self):
        app = self.app
        app.store.save_role_overrides = Mock()
        app._update_devices([manual.device(), manual.device('MFC-B', 'COM_TEST_B')])
        self.assertEqual(app.roles, {'MFC-A': 'H2', 'MFC-B': 'Alkene'})
        original = app.role_cells.cells['MFC-B'][0]
        app._update_devices([manual.device(), replace(manual.device('MFC-B', 'COM_TEST_B'), fluid_name='He')])
        self.assertEqual(app.roles['MFC-B'], 'Other')
        self.assertIs(app.role_cells.cells['MFC-B'][0], original)
        app._set_device_role('MFC-B', 'Alkene')
        app._update_devices([manual.device(), replace(manual.device('MFC-B', 'COM_TEST_B'), fluid_name='N2')])
        self.assertEqual(app.roles['MFC-B'], 'Alkene')
        app._set_device_role('MFC-B', None)
        self.assertEqual(app.roles['MFC-B'], 'Other')
        self.assertEqual(app.role_overrides, {})

    def test_dropdown_is_placed_in_role_cell_and_can_be_changed(self):
        app = self.app
        app.store.save_role_overrides = Mock()
        app._update_devices([manual.device()])
        app.deiconify()
        app.notebook.select(0)
        app.update()
        box, variable = app.role_cells.cells['MFC-A']
        self.assertIs(box.master, app.tree)
        self.assertEqual(box.winfo_manager(), 'place')
        variable.set('Иное')
        box.event_generate('<<ComboboxSelected>>')
        self.assertEqual(app.roles['MFC-A'], 'Other')
        self.assertFalse(hasattr(app, 'device_mode_box'))
        self.assertFalse(hasattr(app, 'role_device_box'))

    def test_discovery_is_locked_by_run_positive_setpoint_or_other_search(self):
        app = self.app
        for condition in ('running', 'flow', 'search'):
            app.runner = Mock(is_alive=Mock(return_value=True), valves=None) if condition == 'running' else None
            app.arduino_connecting = condition == 'search'
            app._update_devices([replace(manual.device(), setpoint_flow=5 if condition == 'flow' else 0)])
            app._connect_selected_mfc()
            self.assertFalse(app.mfc_connecting)
            self.assertEqual(str(app.mfc_connect_button.cget('state')), 'disabled')
        app.arduino_connecting = False
        app.service.submit.assert_not_called()

    def test_mfc_list_includes_non_usb_ports_and_excludes_connected_arduino(self):
        app = self.app
        app.store.discovery['include_non_usb'] = False
        app.arduino.ready = True
        app.arduino.settings['port'] = 'COM8'
        with patch('bronkhorst_gui.list_ports.comports', return_value=[port('COM99', None), port('COM8', 0x1A86)]):
            app._update_available_ports()
        self.assertEqual(app.mfc_port_box.cget('values'), ('COM99',))
        self.assertEqual(app.available_port_var.get(), 'COM99')
        self.assertEqual(app.arduino_port_var.get(), AUTO_PORT)
        app.service.submit.assert_not_called()

    def test_mfc_connects_selected_port_and_arduino_keeps_automatic_search(self):
        app = self.app
        app._update_devices([manual.device()])
        app.arduino.ready = True
        app.arduino.settings['port'] = 'COM8'
        app.service.submit = Mock()
        def inline_thread(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))
        with patch('bronkhorst_gui.list_ports.comports', return_value=[port('COM_TEST_A'), port('COM_NEW'), port('COM8', 0x1A86)]), patch('bronkhorst_gui.threading.Thread', side_effect=inline_thread):
            app._update_available_ports()
            app.available_port_var.set('COM_NEW')
            app._connect_selected_mfc()
            self.assertEqual(app.service.submit.call_args.args, ('connect_port', {'port': 'COM_NEW'}))
            app._consume_events()
            app.arduino.ready = False
            app.store.save_arduino = Mock()
            app.arduino.submit = Mock(return_value={'port': 'COM8', 'baudrate': 115200, 'spectrum_timeout_s': 180, 'startup_timeout_s': 8})
            app._connect_arduino()
            self.assertEqual(app.arduino.submit.call_args.args[0], 'connect_auto')
            self.assertEqual(app.arduino.submit.call_args.args[1]['exclude_ports'], ['COM_TEST_A'])
            app._consume_events()
        self.assertFalse(app.arduino_connecting)

    def test_two_selected_mfc_ports_remain_connected_together(self):
        app = self.app
        devices = []
        def connect(name, payload, **kwargs):
            self.assertEqual(name, 'connect_port')
            serial = 'MFC-A' if payload['port'] == 'COM3' else 'MFC-B'
            devices.append(manual.device(serial, payload['port']))
            app.events.put(('devices', list(devices)))
        app.service.submit.side_effect = connect
        def inline_thread(*, target, args, **_kwargs):
            return SimpleNamespace(start=lambda: target(*args))
        with patch('bronkhorst_gui.list_ports.comports', return_value=[port('COM3', None), port('COM4')]), \
                patch('bronkhorst_gui.threading.Thread', side_effect=inline_thread):
            app._update_available_ports()
            for selected in ('COM3', 'COM4'):
                app.available_port_var.set(selected)
                app._connect_selected_mfc()
                app._consume_events()
            self.assertEqual(set(app.devices), {'MFC-A', 'MFC-B'})
            self.assertFalse(app.mfc_port_box.cget('values'))

    def test_arduino_port_cannot_be_submitted_as_mfc_even_with_stale_selection(self):
        app = self.app
        app.arduino.ready = True
        app.arduino.settings['port'] = 'COM8'
        app.available_port_var.set('COM8')
        app._connect_selected_mfc()
        self.assertFalse(app.mfc_connecting)
        app.service.submit.assert_not_called()

    def test_lost_board_can_be_reconnected_to_confirm_off_without_unlocking_mfc(self):
        app = self.app
        app.manual_valve_requires_off = True
        app.arduino.ready = False
        self.assertFalse(app._connection_search_allowed())
        self.assertTrue(app._connection_search_allowed(allow_off_recovery=True))
        app.arduino.ready = True
        self.assertFalse(app._connection_search_allowed(allow_off_recovery=True))

    def test_connection_results_update_ui_and_remember_real_arduino_port(self):
        app = self.app
        app.store.save_arduino = Mock()
        app.mfc_connecting = True
        app.events.put(('connection_status', 'COM4: подключён.'))
        app.events.put(('mfc_connection_finished', None))
        app.arduino_connecting = True
        app.events.put(('arduino_connected', {'port': 'COM8', 'baudrate': 115200, 'spectrum_timeout_s': 180, 'startup_timeout_s': 8}))
        app._consume_events()
        self.assertFalse(app.mfc_connecting)
        self.assertIn('COM4', app.mfc_status_var.get())
        self.assertIn('COM8', app.arduino_status_var.get())
        app.store.save_arduino.assert_called_once()


if __name__ == '__main__':
    unittest.main()
