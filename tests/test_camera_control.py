"""Exercise the operator controls on a stateful, fragmented Phantom wire simulation."""
from concurrent.futures import CancelledError
import re
import unittest
from unittest.mock import patch

import numpy as np

import camera_control as cc
from event_camera import _Channel
from test_event_camera import _Socket


class _Veo:
    def __init__(self):
        self.commands = []
        self.opened = []
        self.stall = False
        self.stamp = 4
        self.fields = {
            'info.pver':'16','info.serial':'45678','info.model':'"Simulated VEO"',
            'info.features':'"attach aexp mag"','info.imgformats':'"8 P16"',
            'info.minfrate':'50','info.maxrate':'1000000','info.minexp':'689','info.expdead':'740',
            'defc.res':'800 x 600','defc.rate':'20000','defc.exp':'49256','defc.ptframes':'75',
            'defc.frcount':'100','defc.shoff':'0','defc.aexpmode':'0','cam.syncimg':'0',
            'mag.state':'0','mag.runstop':'0'
        }
        self.state = ['RDY DEF PRE ACT','RDY DEF']
        self.frame = np.arange(21, dtype=np.uint8).reshape(3,7)
        self.image_reply = 'Ok! {cine : 0, res : 7 x 3}'
        self.truncated = False
        self.lose_trigger_ack = False

    def connect(self, address, timeout):
        sock = _Socket(self, address[1])
        self.opened.append(sock)
        if address[1] == 7116:
            self.data = sock
        return sock

    def reply(self, cmd):
        self.commands.append(cmd)
        if cmd.startswith('get '):
            key = cmd[4:]
            if key == 'c1.trigtime':
                return f'trigtime : {{ secs : 203, frac : {self.stamp} }}'
            if key == 'c1.state':
                return 'state : {' + self.state[1] + '}'
            if key not in self.fields:
                return 'ERR: unknown field'
            return f'{key} : {self.fields[key]}'
        if cmd == 'cstats':
            return ' '.join(f'c{i} : {{ {flags} }}' for i,flags in enumerate(self.state+['INV']))
        if cmd.startswith('attach '):
            return 'Ok!'
        if cmd.startswith('img '):
            assert re.fullmatch(r'img \{cine:-1, start:0, cnt:1, fmt:(8|P16)\}', cmd)
            pixels = self.frame.tobytes()
            self.data.buffer.extend(pixels[:8] if self.truncated else pixels)
            return self.image_reply
        if cmd == 'bref':
            self.fields['auto.bref_progress'] = '8'
            return 'Ok!'
        if cmd.startswith('set defc '):
            geometry = re.search(r'res:(\d+x\d+)', cmd)
            if geometry:
                self.fields['defc.res'] = geometry[1]
                self.fields['defc.frcount'] = '273'
            binned = re.search(r'bin:(\d+)', cmd)
            if binned:
                self.fields['defc.bin'] = binned[1]
            for field, value in re.findall(r'(rate|exp|ptframes):([0-9.e+-]+)', cmd):
                # Model exposure quantization in readback.
                self.fields['defc.'+field] = str(int(value)//4*4) if field=='exp' else value
            return 'Ok!'
        if cmd in {'rec','rec 1'}:
            self.state = ['RDY DEF PRE','WTR DEF ACT ABL']
            return 'Ok!'
        if cmd == 'trig':
            self.state = ['RDY DEF PRE ACT','TRG DEF STR']
            if self.lose_trigger_ack:
                raise ConnectionResetError('test dropped acknowledgement')
            return 'Ok!'
        raise AssertionError(cmd)

    @property
    def writes(self):
        return [c for c in self.commands if c.startswith(('trig','rec','set ','del ','rel ','bref'))]


class CameraControlTests(unittest.TestCase):
    def setUp(self):
        self.veo = _Veo()
        self.cancel = False
        self.session = cc.CameraControl('127.0.0.1', '45678', cancelled=lambda:self.cancel)
        patcher = patch.object(cc,'_Channel',side_effect=lambda h,c:_Channel(h,c,self.veo.connect))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.session.close)

    def test_live_observation_uses_reply_dimensions_and_owns_no_acquisition(self):
        status = self.session.status()
        self.assertTrue(status.can_arm)
        self.assertFalse(status.can_trigger)
        self.assertEqual((status.exposure_us,status.capacity,status.post_frames), (49.256,100,75))
        np.testing.assert_array_equal(self.session.preview(), self.veo.frame)
        self.session.stop_preview()
        self.assertTrue(all(s.closed for s in self.veo.opened))
        self.assertTrue(self.session.status().can_apply)
        self.assertEqual(self.veo.writes,[])

    def test_unrecognized_ph23_model_monitors_without_acquisition_commands(self):
        self.veo.fields['info.pver'] = '23'
        status = self.session.status()
        self.assertEqual(status.protocol, '23')
        np.testing.assert_array_equal(self.session.preview(), self.veo.frame)
        for state in (['RDY DEF PRE ACT','RDY DEF'], ['RDY DEF PRE','WTR DEF ABL ACT'],
                      ['RDY DEF PRE ACT','TRG DEF STR']):
            self.veo.state = state
            status = self.session.status()
            self.assertFalse(any((status.can_apply, status.can_arm, status.can_trigger,
                                  status.can_csr, status.replaceable)))
            for action in (lambda: self.session.apply(fps=1000), self.session.arm,
                           lambda: self.session.trigger(1), self.session.csr):
                with self.assertRaises(ValueError):
                    action()
        self.assertEqual(self.veo.writes, [])

    def select_c980(self):
        self.veo.fields.update({
            'info.pver': '23', 'info.model': '"Phantom C980"',
            'info.features': '"attach aexp bref cf"', 'auto.bref_progress': '0',
            'defc.res': '3840 x 1680', 'defc.rate': '768', 'defc.exp': '585937',
            'info.cfa': '0', 'info.memsz': '28000', 'info.cinemem': '27000',
            'cf': '{state : 0, size : 0}',
        })

    def test_c980_settings_use_camera_readback_and_preserve_armed_cine(self):
        self.select_c980()
        self.veo.state = ['RDY DEF PRE', 'WTR DEF ACT ABL']
        state = self.session.status()
        self.assertTrue(state.can_apply and state.can_trigger and state.can_csr)
        self.assertFalse(state.can_arm or state.capping_shutter)
        self.assertEqual(self.veo.writes, [])
        self.assertEqual(state.identity.sensor_label, 'Monochrome')
        self.assertEqual(state.identity.installed_mb, 28000)
        self.assertIn('No media', state.identity.media_label)
        choices = state.rate_options()
        self.assertIn(cc.RateOption(1000, 3840, 2160, 1), choices)
        self.assertIn(cc.RateOption(1510, 3840, 1680, 1), choices)
        self.assertIn(cc.RateOption(50820, 1920, 24, 1), choices)
        self.assertTrue(all(row.binning == 1 and row.width >= 1920 for row in choices))
        with self.assertRaisesRegex(ValueError, 'up to'):
            self.session.apply(fps=2000)
        state = self.session.apply(fps=1000, exposure_us=50.123, post_frames=63)
        self.assertEqual((state.fps, state.exposure_us, state.post_frames), (1000, 50.12, 63))
        self.assertTrue(state.can_trigger)
        self.assertEqual(self.veo.writes, ['set defc {rate:1000, exp:50123, ptframes:63}'])

    def test_c980_trigger_requires_armed_slot_and_recording_blocks_edits(self):
        self.select_c980()
        with self.assertRaises(ValueError):
            self.session.trigger(1)
        self.assertTrue(self.session.arm().can_trigger)
        self.assertFalse(self.session.trigger(1).can_trigger)
        self.assertEqual(self.veo.writes, ['rec', 'trig'])
        self.veo.state = ['RDY DEF PRE', 'TRG DEF ACT']
        with self.assertRaises(ValueError):
            self.session.apply(exposure_us=40)
        self.veo.state = ['RDY DEF PRE', 'WTR ACT ABL']   # Partition with its own settings.
        self.assertFalse(self.session.status().can_apply)
        self.assertEqual(self.veo.writes, ['rec', 'trig'])

    def select_kt1610(self):
        self.veo.fields.update({
            'info.pver': '23', 'info.model': '"Phantom KT-1610"',
            'info.features': '"attach bin2 bref"', 'auto.bref_progress': '0',
            'defc.res': '1280 x 832', 'defc.bin': '1', 'defc.rate': '1000',
            'defc.exp': '100000', 'info.minfrate': '100', 'info.maxrate': '916660',
        })

    def test_kt1610_control_and_binned_readback(self):
        self.select_kt1610()
        status = self.session.status()
        self.assertTrue(status.supports_acquisition and status.can_apply and status.can_arm)
        self.assertIn(cc.RateOption(100, 1280, 832, 1), status.rate_options())
        self.assertIn(cc.RateOption(100, 640, 384, 2), status.rate_options())
        self.assertEqual(status.max_rate_for((640, 384, 2)), 67480)
        self.assertEqual(status.max_rate_for((1280, 832, 1)), 15640)
        with self.assertRaisesRegex(ValueError, 'up to'):
            self.session.apply(fps=67481, mode=(640, 384, 2))
        self.assertEqual(self.veo.writes, [])
        status = self.session.apply(fps=50000, exposure_us=10.123, mode=(640, 384, 2))
        self.assertEqual((status.fps, status.exposure_us, status.width, status.height, status.binning),
                         (50000, 10.120, 640, 384, 2))
        self.assertEqual(status.post_frames, 205)
        self.assertTrue(self.session.arm().can_trigger)
        self.assertFalse(self.session.trigger(1).can_trigger)
        self.veo.state = ['RDY DEF PRE', 'TRG DEF ACT']
        self.assertFalse(self.session.status().can_apply)
        self.assertEqual(self.veo.writes, ['set defc {bin:2, res:640x384, rate:50000, exp:10123}',
                                           'set defc {ptframes:205}', 'rec', 'trig'])

    def test_kt1610_presets_require_reported_options_and_respect_unit_limit(self):
        self.select_kt1610()
        self.veo.fields['info.features'] = '"attach"'
        del self.veo.fields['info.maxrate']
        status = self.session.status()
        self.assertEqual({r.binning for r in status.rate_options()}, {1})
        self.assertEqual(status.max_rate_for((512, 32, 1)), 578940)
        self.session.close()
        self.veo.fields.update({'info.features': '"attach bin2"', 'info.maxrate': '916660'})
        self.assertEqual(self.session.status().max_rate_for((256, 64, 2)), 916660)
        self.session.close()
        self.veo.fields['info.maxrate'] = '225000'
        self.assertTrue(all(r.fps <= 225000 for r in self.session.status().rate_options()))
        self.session.close()
        self.veo.fields.update({'info.maxrate': '916660', 'info.model': '"Phantom KT1610-E225"'})
        status = self.session.status()
        self.assertTrue(status.supports_acquisition)
        self.assertEqual(status.max_rate_for((512, 32, 1)), 225000)
        self.session.close()
        self.veo.fields['info.model'] = '"Phantom KT1210"'
        status = self.session.status()
        self.assertFalse(status.supports_acquisition)
        self.assertEqual(status.published_rates, ())
        self.assertEqual(self.veo.writes, [])

    def test_kt1610_black_reference_and_trigger_follow_firmware_state(self):
        self.select_kt1610()
        self.veo.state = ['RDY DEF PRE', 'WTR DEF ABL ACT']
        status = self.session.status()
        self.assertTrue(status.can_csr and status.can_trigger)
        self.assertEqual(self.veo.writes, [])
        self.assertEqual(self.session.csr().csr_remaining, 8)
        with self.assertRaises(ValueError):
            self.session.trigger(1)
        with self.assertRaises(ValueError):
            self.session.csr()
        self.veo.fields['auto.bref_progress'] = '0'
        self.assertTrue(self.session.status().can_trigger)
        self.session.trigger(1)
        self.assertEqual(self.veo.writes, ['bref', 'trig'])

    def test_monitor_can_request_shadow_bits_or_the_fast_eight_bit_format(self):
        dark = np.arange(21, dtype='<u2').reshape(3, 7) * 16
        self.veo.frame = dark
        self.veo.image_reply = 'Ok! {cine:1, res:7x3, fmt:272}'
        np.testing.assert_array_equal(self.session.preview(full_precision=True), dark)
        self.veo.frame = np.full((3, 7), 102, dtype=np.uint8)
        self.veo.image_reply = 'Ok! {cine:1, res:7x3, fmt:8}'
        np.testing.assert_array_equal(self.session.preview(), self.veo.frame)
        self.assertEqual([c for c in self.veo.commands if c.startswith('img ')],
                         ['img {cine:-1, start:0, cnt:1, fmt:P16}',
                          'img {cine:-1, start:0, cnt:1, fmt:8}'])
        self.assertFalse(self.veo.writes)

    def test_p16_fallback_and_truncated_or_oversized_image_discards_channel(self):
        self.veo.fields['info.imgformats']='"272"'
        expected=self.veo.frame
        self.veo.frame=(expected.astype('<u2')<<8)
        self.veo.image_reply='Ok! {cine:1, res:7x3, fmt:272}'
        np.testing.assert_array_equal(self.session.preview(),expected)
        self.veo.truncated=True
        with self.assertRaisesRegex(cc.CameraReadError,'closed'):
            self.session.preview()
        self.assertTrue(all(s.closed for s in self.veo.opened))
        self.veo.truncated=False
        self.veo.image_reply='Ok! {cine:1, res:65536x65536, fmt:272}'
        with self.assertRaisesRegex(cc.CameraReadError,'dimensions'):
            self.session.preview()
        self.assertTrue(all(s.closed for s in self.veo.opened))

    def test_apply_preserves_armed_recording_and_reads_back_camera_rounding(self):
        self.veo.state=['RDY DEF PRE','ACT DEF WTR ABL']
        state=self.session.apply(10000, 20.123, 40)
        self.assertEqual((state.fps,state.exposure_us,state.post_frames),(10000,20.120,40))
        self.assertTrue(state.can_trigger)
        self.assertEqual(self.veo.writes,['set defc {rate:10000, exp:20123, ptframes:40}'])
        self.session.apply(10000,20.120,40)
        self.assertEqual(len(self.veo.writes),1)

    def test_reject_invalid_or_externally_controlled_changes_before_writing(self):
        for kw in (dict(fps=float('nan')),dict(fps=3),dict(fps=2000001),dict(exposure_us=.002),
                   dict(exposure_us=50),dict(post_frames=105),dict(post_frames=2.2),dict(exposure_us=1e300)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.session.apply(**kw)
        self.veo.fields['defc.shoff']='1'
        with self.assertRaisesRegex(ValueError,'Manual exposure'):
            self.session.apply(exposure_us=8)
        self.veo.fields['cam.syncimg']='1'
        with self.assertRaisesRegex(ValueError,'external frame sync'):
            self.session.apply(fps=5000)
        self.assertFalse(self.veo.writes)

    def test_arm_trigger_and_confirmed_replacement_are_separate(self):
        armed=self.session.arm()
        self.assertEqual(armed.active_slot,1)
        with self.assertRaises(ValueError):
            self.session.trigger(3)
        stored=self.session.trigger(1)
        self.assertFalse(stored.can_trigger)
        self.assertFalse(stored.can_arm)
        with self.assertRaises(ValueError):
            self.session.arm()
        token,=stored.replaceable
        self.veo.stamp+=1
        with self.assertRaisesRegex(ValueError,'changed'):
            self.session.arm(replace=token)
        current,=self.session.status().replaceable
        self.assertTrue(self.session.arm(replace=current).can_trigger)
        self.assertEqual(self.veo.writes,['rec','trig','rec 1'])

    def test_direct_media_posttrigger_and_pending_input_prevent_trigger(self):
        self.veo.state=['RDY DEF PRE','ACT WTR DEF']  # not triggerable yet
        with self.assertRaises(ValueError):
            self.session.trigger(1)
        self.veo.state[1]='ACT DEF TRG'
        with self.assertRaises(ValueError):
            self.session.apply(fps=30000)
        with self.assertRaises(ValueError):
            self.session.trigger(1)
        self.veo.state[1]='WTR DEF ACT ABL'
        self.veo.fields['mag.state']='5'
        with self.assertRaises(ValueError):
            self.session.trigger(1)
        self.assertFalse(self.veo.writes)

    def test_trigger_expires_in_queue_and_after_slow_state_read(self):
        self.veo.state = ['RDY DEF PRE', 'WTR DEF ABL ACT']
        with patch.object(cc, 'monotonic', return_value=12.0):
            with self.assertRaisesRegex(ValueError, 'No trigger was sent'):
                self.session.trigger(1, deadline=12.0)
        self.assertEqual(self.veo.commands, [])
        with patch.object(cc, 'monotonic', side_effect=[11.8, 12.01]):
            with self.assertRaisesRegex(ValueError, 'No trigger was sent'):
                self.session.trigger(1, deadline=12.0)
        self.assertIn('cstats', self.veo.commands)
        self.assertEqual(self.veo.writes, [])
        with patch.object(cc, 'monotonic', side_effect=[12.1, 12.12]):
            self.session.trigger(1, deadline=13.0)
        self.assertEqual(self.veo.writes, ['trig'])

    def test_lost_acknowledgement_never_reissues_trigger_and_rechecks_identity(self):
        self.veo.state=['RDY DEF PRE','WTR DEF ABL ACT']
        self.veo.lose_trigger_ack=True
        with self.assertRaisesRegex(cc.CameraReadError,'did not confirm'):
            self.session.trigger(1)
        self.assertFalse(self.session.status().can_trigger)
        self.assertEqual(self.veo.writes,['trig'])
        self.session.close()
        self.veo.fields['info.serial']='23456'
        with self.assertRaisesRegex(cc.CameraReadError,'identity'):
            self.session.arm()
        self.assertTrue(all(s.closed for s in self.veo.opened))

    def test_cancelled_and_malformed_state_never_arm_or_trigger(self):
        self.veo.state=['PRE ACT','ACT WTR ABL']
        with self.assertRaises(cc.CameraReadError):
            self.session.trigger(1)
        self.cancel=True
        with self.assertRaises(CancelledError):
            self.session.arm()
        self.assertFalse(self.veo.writes)

    def select_1310(self):
        self.veo.fields.update({'info.model':'"Phantom VEO 1310S"',
                                'info.features':'"attach aexp bin2 bref shtr"',
                                'auto.bref_progress':'0','defc.bin':'1'})

    def test_rate_options_respect_geometry_binning_and_camera_limits(self):
        self.select_1310()
        s = self.session.status()
        self.assertEqual(s.binning, 1)
        options = {(r.fps,r.mode) for r in s.rate_options()}
        self.assertIn((40300,(640,480,2)), options)
        self.assertIn((30030,(640,480,1)), options)
        self.assertIn((200,(800,600,1)), options)
        self.assertEqual(s.max_rate_for((1280,960,1)), 10860)
        self.assertEqual(s.max_rate_for((800,600,1)), None)
        self.assertEqual(s.longest_exposure_us(200), 4999.260)
        self.assertEqual(s.longest_exposure_us(20000), 49.260)
        self.assertIsNone(s.longest_exposure_us(1000000))
        with self.assertRaisesRegex(ValueError,'up to'):
            self.session.apply(mode=(1280,960,1),fps=12000)
        with self.assertRaisesRegex(ValueError,'listed'):
            self.session.apply(mode=(1280,960,2),fps=5000)
        self.assertFalse(self.veo.writes)
        self.session.close()
        self.veo.fields.update({'info.model':'"Phantom VEO 1310-E225"','info.features':'"attach"'})
        state = self.session.status()
        self.assertLessEqual(max(o.fps for o in state.rate_options()),225000)
        self.assertEqual({o.binning for o in state.rate_options()},{1})

    def test_same_rate_offers_full_field_in_both_readouts_and_keeps_current_crop(self):
        self.select_1310()
        self.veo.fields['defc.rate'] = '1234.5'
        options = self.session.status().rate_options()
        at_rate = lambda fps: [option.mode for option in options if option.fps == fps]
        full, crop, binned = (1280, 960, 1), (800, 600, 1), (640, 480, 2)
        self.assertEqual(at_rate(100), [full, crop, binned])
        self.assertEqual(at_rate(1234.5), [full, crop, binned])
        self.assertEqual(at_rate(40300), [(1280, 240, 1), binned])
        self.assertEqual(at_rate(400000), [(320, 24, 2)])
        self.assertEqual(len(set(options)), len(options))
        self.assertFalse(self.veo.writes)

        s = self.session.apply(fps=100, mode=binned)
        self.assertEqual((s.fps, s.width, s.height, s.binning), (100, *binned))
        self.assertIn(cc.RateOption(100, *full), s.rate_options())
        s = self.session.apply(fps=100, mode=full)
        self.assertEqual((s.fps, s.width, s.height, s.binning), (100, *full))
        self.assertIn('set defc {bin:1, res:1280x960}', self.veo.writes)

    def test_rate_table_honors_live_limits_and_needs_known_binning_modes(self):
        self.select_1310()
        self.veo.fields.update({'info.features':'"attach"', 'info.minfrate':'500',
                                'info.maxrate':'35000'})
        options = self.session.status().rate_options()
        self.assertEqual({o.binning for o in options}, {1})
        self.assertTrue(all(500 <= o.fps <= 35000 for o in options))
        self.assertIn(cc.RateOption(500, 1280, 960, 1), options)

        self.session.close()
        self.veo.fields.update({'info.model':'"Other model"', 'info.features':'"attach bin2"',
                                'defc.rate':'1234.5'})
        options = self.session.status().rate_options()
        self.assertEqual({o.mode for o in options}, {(800, 600, 1)})
        self.assertEqual([o.fps for o in options], [500, 1000, 1234.5])
        self.assertFalse(self.veo.writes)

    def test_round_rates_keep_current_view_or_choose_the_largest_supported_field(self):
        self.select_1310()
        self.veo.fields['defc.rate'] = '200'
        s = self.session.status()
        options = {(o.fps, o.mode) for o in s.rate_options()}
        self.assertIn((20000, (800, 600, 1)), options)
        self.assertIn((50000, (640, 240, 2)), options)
        self.assertIn((100000, (320, 240, 2)), options)
        self.assertIsNone(s.max_rate_for((800, 600, 1)))
        self.session.apply(mode=(640, 240, 2), fps=50000, exposure_us=15)
        restored = self.session.apply(mode=(800, 600, 1), fps=20000)
        self.assertEqual((restored.width, restored.height, restored.binning), (800, 600, 1))
        self.assertEqual(self.session.apply(fps=20001).fps, 20001)

    def test_apply_binned_mode_keeps_trigger_proportion_using_actual_new_capacity(self):
        self.select_1310()
        s = self.session.apply(fps=40300, exposure_us=20, mode=(640,480,2))
        self.assertEqual((s.width,s.height,s.binning,s.fps,s.post_frames), (640,480,2,40300,205))
        self.assertEqual(self.veo.writes, ['set defc {bin:2, res:640x480, rate:40300, exp:20000}',
                                           'set defc {ptframes:205}'])
        s = self.session.apply(mode=(1280,960,1),fps=5000,before_percent=100)
        self.assertEqual((s.width,s.height,s.binning,s.post_frames), (1280,960,1,0))

    def test_fast_rate_cannot_silently_keep_an_impossible_exposure(self):
        self.select_1310()
        with self.assertRaisesRegex(ValueError,'shorter exposure'):
            self.session.apply(fps=40300,mode=(640,480,2))
        with self.assertRaisesRegex(ValueError,'frame period'):
            self.session.apply(fps=200,exposure_us=100007)
        self.assertFalse(self.veo.writes)

    def test_csr_is_explicit_and_blocks_duplicates_and_trigger_during_calibration(self):
        self.assertFalse(self.session.status().can_csr)
        with self.assertRaisesRegex(ValueError, 'Black reference'):
            self.session.csr()
        self.session.close()
        self.select_1310()
        self.veo.state = ['RDY DEF PRE', 'WTR ABL ACT']
        start = self.session.status()
        self.assertTrue(start.can_csr and start.capping_shutter)
        self.assertFalse(self.veo.writes)
        s = self.session.csr()
        self.assertEqual(s.csr_remaining,8)
        self.assertFalse(s.can_csr or s.can_apply or s.can_trigger)
        with self.assertRaises(ValueError): self.session.csr()
        self.assertEqual(self.veo.writes, ['bref'])
        self.veo.fields['auto.bref_progress'] = '0'
        self.assertTrue(self.session.status().can_csr)
        self.veo.state[1] = 'ACT TRG'
        with self.assertRaises(ValueError): self.session.csr()
        self.assertEqual(self.veo.writes, ['bref'])
