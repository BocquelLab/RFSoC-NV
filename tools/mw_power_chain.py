# -*- coding: utf-8 -*-
"""
Microwave power of RFSoC DAC_B (generator 0) vs. generator gain and frequency, read with the USBADC power detector
(ZX47-40LN-S+ on the USBADC board, USB, COM7).

Setups (--setup, asked if not given):
  dac    DAC_B -> detector, nothing in between (default attenuation 0 dB): the DAC itself
  chain  DAC_B -> ZHL-10M4G21W0+ amplifier -> circulator port 1; port 2 OPEN (antenna disconnected); port 3 ->
         attenuator -> detector (default attenuation 30 dB): the power at the attenuator input ("measured point")
  both   dac, then the script asks to move the cables, then chain (the chain result uses the dac result just
         measured): DAC power, chain power and the estimated power at the antenna in one run

Power at the antenna: with port 2 open, all the power that reaches port 2 is reflected to port 3, so
P(port 2) = measured point + 0.75 dB (one pass of the circulator, PE83CR005 typical). With the antenna connected
instead, port 3 only sees what the antenna reflects: that is a measure of the antenna match, not of the power sent.

Two measurements (the frequency is asked if neither --frequency nor --sweep is given):
  one frequency   all gains of --gains at that frequency: power vs gain, linear fit, compression
  frequency sweep --sweep START STOP STEP (MHz): at every frequency the gains of --sweep-gains (default 2000 8000
                  32766): power vs frequency, calibration point (gain 8000, from the fit) vs frequency, compression
                  at full scale vs frequency

    python tools\\mw_power_chain.py                                  (asks for the setup and the frequency)
    python tools\\mw_power_chain.py --setup both --sweep 2000 4000 100   (DAC, then chain, then antenna estimate)
    python tools\\mw_power_chain.py --setup dac --frequency 2870
    python tools\\mw_power_chain.py --setup dac --sweep 1000 4000 100
    python tools\\mw_power_chain.py --setup chain --sweep 1000 4000 100
    python tools\\mw_power_chain.py --setup chain --frequency 2870 --hold 16000   (one gain until Ctrl+C, detector
                                                         printed every second: e.g. to measure the amplifier's 28 V)
    python tools\\mw_power_chain.py --simulate --fake-detector --setup dac --sweep 1000 4000 250   (test, no hardware)

Nyquist zone (--nqz, default auto): zone 1 below fs/2 = 2457.6 MHz, zone 2 above. Near fs/2 the DAC image
(fs - f) comes close to the tone; the broadband detector reads the sum of both (points within 150 MHz of fs/2 are
marked). In the chain setup, the latest dac measurement (same frequency and zone, or a dac frequency sweep covering
it) gives the gain of the path amplifier + circulator + cables.

Results, with the date and time of the measurement in the file name, the header and the plot:
~\\qudi\\Data\\<year>\\<month>\\<date>\\rfsoc_power_chain\\<date-time>_rfsoc_power_<setup>_<f>MHz_nqz<z>.dat / .png
                                                          <date-time>_rfsoc_power_<setup>_sweep_<f0>-<f1>MHz.dat / .png

Safety (chain setup):
  - the DAC gives about -9 dBm at full scale at 2870 MHz (measured 2026-12-10), the amplifier input absolute maximum
    is +5 dBm: the whole gain range is safe for the amplifier;
  - still, at every frequency gains above 2000 need a prediction from a reading inside the detector range, and the
    gains stop if the next point would exceed --max-point-power (+27 dBm at the measured point), --max-detector-power
    (+10 dBm at the detector; its maximum is +15 dBm) or --max-amp-input (-3 dBm, estimated with the amplifier's
    minimum gain of 31 dB); they also stop after a reading above one of these limits;
  - circulator Pasternack PE83CR005: 2-4 GHz, insertion loss 0.75 dB typ. per pass, isolation 16 dB typ., 10 W CW.
    Chain points outside 2-4 GHz are marked: there the circulator does not route the power as intended (part of it
    goes back to the amplifier, which stands an open or short output at up to +30 dBm output for 2 minutes; it gives
    about +19 dBm here), and the result is not the power at the antenna;
  - all outputs are switched off at the end, also after Ctrl+C or an error.
Close qudi's RFSoC modules first (the board runs one program at a time) and the USBADC web app (it holds COM7).

Limits of the result: datasheet detector calibration (1-2 dB, and it changes somewhat with frequency; it reads the
slope about 6 % low, see the dac measurement of 2026-12-10); the image of the DAC is summed with the tone.
"""

import argparse
import copy
import glob
import logging
import math
import os
import sys
import time

import numpy as np

SAFE_MAX_GAIN = 2000  # chain setup: above this, every step needs a prediction from a reading inside the range
FULL_SCALE_GAIN = 32766
DEFAULT_GAINS = [100, 200, 500, 1000, 2000, 4000, 8000, 11300, 16000, 22600, 32766]
DEFAULT_SWEEP_GAINS = [2000, 8000, 32766]
CAL_GAIN = 8000  # gain of the calibration point proposed for rfsoc_microwave
AMP_MIN_GAIN = 31.0  # dB, ZHL-10M4G21W0+ minimum small-signal gain (datasheet): worst case for the input estimate
CIRCULATOR_LOSS = 1.0  # dB assumed between the amplifier output and the measured point (safety estimate)
CIRCULATOR_BAND = (2000.0, 4000.0)  # MHz, Pasternack PE83CR005 (datasheet)
CIRCULATOR_PASS_LOSS = 0.75  # dB per pass, PE83CR005 typical: port 2 (antenna) = measured point (port 3 side) + this
DETECTOR_RANGE = (-38.0, 12.0)  # dBm at the detector input where the datasheet calibration is meaningful
FLOOR_MARGIN = 10.0  # dB above the outputs-off reading for a point to enter the fit
FS_MHZ = 4915.2  # DAC sample rate of the firmware (checked against the board after connecting)
IMAGE_WARN_MHZ = 150.0  # mark points with the tone this close to fs/2 (tone and image both read by the detector)
SETUPS = {
    'dac': ('DAC_B straight to the detector (no amplifier, no circulator)', 0.0),
    'chain': ('DAC_B -> ZHL-10M4G21W0+ -> circulator (port 2 open) -> port 3 -> attenuator -> detector', 30.0),
}
CABLING = {
    'dac': 'Connect DAC_B straight to the detector input (no amplifier, no attenuator).',
    'chain': ('Connect DAC_B to the amplifier input, amplifier output to circulator port 1, circulator port 2 OPEN '
              '(antenna disconnected), port 3 -> attenuator -> detector. Amplifier 28 V on.'),
}


class UsbAdcDetector:
    """ The qudi USBADC driver (qudi.hardware.bocquellab.usbadc) used without qudi. """

    def __init__(self, attenuation, port=None):
        from qudi.hardware.bocquellab.usbadc import BocquelLabUsbAdc
        config = {'attenuation': float(attenuation)}
        if port:
            config['port'] = port
        self._adc = BocquelLabUsbAdc(qudi_main_weakref=lambda: None, name='usbadc', config=config)
        self._adc.on_activate()

    def read(self, seconds):
        """ Mean detector voltage (V), mean power at the measured point (dBm), voltage std (new sample every 0.1 s). """
        volts = []
        end = time.monotonic() + seconds
        while True:
            volts.append(float(self._adc.get_process_value('Detector voltage')))
            if time.monotonic() >= end:
                break
            time.sleep(0.11)
        v = float(np.mean(volts))
        return v, float(self._adc._power_for_voltage(v)), float(np.std(volts))

    def close(self):
        self._adc.on_deactivate()


class FakeDetector:
    """ For --fake-detector: DAC full scale about -9 dBm, falling with frequency; chain: amplifier 32 dB compressing
    at +19 dBm, 1 dB loss. """

    def __init__(self, attenuation, setup, board_state):
        self.attenuation = attenuation
        self.setup = setup
        self.state = board_state

    def read(self, seconds):
        gain, f = self.state.get('gain', 0), self.state.get('freq', 2870.0)
        full_scale = -6.0 - 3.0 * (f - 1000.0) / 3000.0 - 2.0 * math.exp(-((f - FS_MHZ / 2) / 200.0) ** 2)
        point = -80.0 if gain == 0 else 20 * math.log10(gain / FULL_SCALE_GAIN) + full_scale
        if self.setup == 'chain' and gain:
            linear = point + 32.0 + 2.0 * (2870.0 - f) / 3000.0
            point = linear - 10 * math.log10(1 + 10 ** ((linear - 19.0) / 10)) - 1.0
        point = 10 * math.log10(10 ** (point / 10) + 10 ** ((-48.0 + self.attenuation) / 10))  # detector floor
        return float('nan'), point + np.random.normal(0, 0.05), 0.0

    def close(self):
        pass


# ---------------------------------------------------------------------------------------------- files
def data_root():
    return os.path.join(os.path.expanduser('~'), 'qudi', 'Data')


def data_folder(now):
    day = time.strftime('%Y-%m-%d', now)
    folder = os.path.join(data_root(), day[:4], day[5:7], day, 'rfsoc_power_chain')
    os.makedirs(folder, exist_ok=True)
    return folder


def _dac_files(simulate):
    files = glob.glob(os.path.join(data_root(), '*', '*', '*', 'rfsoc_power_chain', '*.dat'))
    keep = []
    for path in files:
        name = os.path.basename(path)
        if ('_rfsoc_power_dac_' in name or '_DAC_only_' in name) and ('SIMULATION' in name) == simulate:
            keep.append(path)
    return sorted(keep, key=os.path.basename, reverse=True)  # newest first (names start with the date-time)


def dac_reference(frequency, nqz, simulate):
    """ (file name, function gains -> DAC dBm) from the newest dac measurement for this frequency and zone:
    a single-frequency file (interpolated over the gain) or a sweep file covering the frequency (linear DAC: the
    fitted offset + 20 log10(gain)). (None, None) if there is none. """
    for path in _dac_files(simulate):
        name = os.path.basename(path)
        try:
            data = np.atleast_2d(np.loadtxt(path, delimiter='\t'))
        except ValueError:
            continue
        if '_sweep_' in name:
            rows = data[(data[:, 1] == nqz) & ~np.isnan(data[:, -4])]
            if len(rows) >= 1 and rows[0, 0] <= frequency <= rows[-1, 0]:
                offset = float(np.interp(frequency, rows[:, 0], rows[:, -4]))
                return name, (lambda g, o=offset: o + 20 * np.log10(np.asarray(g, dtype=float)))
        elif f'{frequency:.0f}MHz' in name and f'nqz{nqz}' in name:
            good = usable_points(data)
            if len(good) >= 2:
                def func(g, good=good):
                    lg = np.log10(np.asarray(g, dtype=float))
                    out = np.interp(lg, np.log10(good[:, 0]), good[:, 1])
                    out[(lg < np.log10(good[0, 0])) | (lg > np.log10(good[-1, 0]))] = np.nan
                    return out
                return name, func
    return None, None


def usable_points(table, floor=None):
    """ Rows (gain > 0) inside the detector range and FLOOR_MARGIN dB above the outputs-off reading. """
    floor = table[0, 1] if floor is None else floor
    on = table[table[:, 0] > 0]
    ok = (on[:, 2] >= DETECTOR_RANGE[0]) & (on[:, 2] <= DETECTOR_RANGE[1]) & (on[:, 1] >= floor + FLOOR_MARGIN)
    return on[ok]


def linear_fit(points, fit_max_gain):
    """ offset of P = offset + 20 log10(gain) over the points with gain <= fit_max_gain, or None. """
    pts = points[points[:, 0] <= fit_max_gain]
    if len(pts) < 2:
        return None, pts
    return float(np.mean(pts[:, 1] - 20 * np.log10(pts[:, 0]))), pts


# ---------------------------------------------------------------------------------------------- questions
def ask_setup():
    print('Which setup is connected?')
    for i, (key, (label, att)) in enumerate(SETUPS.items(), 1):
        print(f'  {i}  {key:5s}  {label} (default attenuation {att:g} dB)')
    print('  3  both   dac, then chain (the script asks to move the cables): estimated power at the antenna')
    while True:
        answer = input('Setup [1/2/3]: ').strip().lower()
        if answer in ('1', 'dac'):
            return 'dac'
        if answer in ('2', 'chain'):
            return 'chain'
        if answer in ('3', 'both'):
            return 'both'


def ask_frequency():
    """ (frequency MHz, None) or (None, [start, stop, step]). """
    print('\nFrequency: one value in MHz (e.g. 2870), or a sweep "start stop step" in MHz (e.g. 1000 4000 100).')
    while True:
        answer = input('Frequency [2870]: ').replace(',', ' ').split()
        try:
            values = [float(v) for v in answer]
        except ValueError:
            continue
        if not values:
            return 2870.0, None
        if len(values) == 1:
            return values[0], None
        if len(values) == 3:
            return None, values


# ---------------------------------------------------------------------------------------------- main
def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--setup', choices=tuple(SETUPS) + ('both',), default=None,
                        help='dac, chain or both (asked if not given)')
    parser.add_argument('--frequency', type=float, default=None, help='MHz, one frequency (asked if no --sweep)')
    parser.add_argument('--sweep', type=float, nargs=3, default=None, metavar=('START', 'STOP', 'STEP'),
                        help='MHz: frequency sweep instead of one frequency')
    parser.add_argument('--gains', type=int, nargs='+', default=None,
                        help=f'one frequency: generator gains, increasing (default {DEFAULT_GAINS})')
    parser.add_argument('--sweep-gains', type=int, nargs='+', default=None,
                        help=f'frequency sweep: gains at every frequency, increasing (default {DEFAULT_SWEEP_GAINS})')
    parser.add_argument('--hold', type=int, default=None, metavar='GAIN',
                        help='one frequency: play this gain until Ctrl+C, detector every second (no file)')
    parser.add_argument('--nqz', default='auto', choices=('auto', '1', '2'),
                        help='DAC Nyquist zone setting (default auto: 1 below fs/2, 2 above)')
    parser.add_argument('--attenuation', type=float, default=None,
                        help='dB in front of the detector in the chain setup (default 30; dac: 0 unless --setup dac '
                             'with this option)')
    parser.add_argument('--average', type=float, default=1.0, help='s of detector readings per point (default 1)')
    parser.add_argument('--settle', type=float, default=0.5, help='s after switching the tone on (default 0.5)')
    parser.add_argument('--fit-max-gain', type=int, default=CAL_GAIN,
                        help=f'only gains up to this enter the linear fit (default {CAL_GAIN}: below compression)')
    parser.add_argument('--max-gain', type=int, default=FULL_SCALE_GAIN, help=f'hard limit (default {FULL_SCALE_GAIN})')
    parser.add_argument('--max-amp-input', type=float, default=-3.0,
                        help='chain: dBm, stop if the estimated amplifier input would exceed it (default -3; '
                             'absolute maximum +5)')
    parser.add_argument('--max-point-power', type=float, default=27.0,
                        help='dBm at the measured point where the gains stop (default +27)')
    parser.add_argument('--max-detector-power', type=float, default=10.0,
                        help='dBm at the detector input where the gains stop (default +10; detector maximum +15)')
    parser.add_argument('--note', default='', help='free text written into the file header (cables, antenna, ...)')
    parser.add_argument('--port', default=None, help='USBADC serial port (default: found by its USB ID)')
    parser.add_argument('--host', default='192.168.0.2')
    parser.add_argument('--simulate', action='store_true', help='simulated RFSoC')
    parser.add_argument('--fake-detector', action='store_true', help='simulated detector (with --simulate)')
    parser.add_argument('--no-show', action='store_true', help='save the plot without opening a window')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(name)s: %(message)s')

    if args.fake_detector and not args.simulate:
        sys.exit('--fake-detector only together with --simulate.')
    if args.frequency is not None and args.sweep is not None:
        sys.exit('Either --frequency or --sweep.')
    setup = args.setup or ask_setup()
    frequency, sweep = args.frequency, args.sweep
    if frequency is None and sweep is None:
        frequency, sweep = ask_frequency()
    if sweep is not None:
        start, stop, step = sweep
        if step <= 0 or stop < start:
            sys.exit('Sweep: STOP >= START and STEP > 0.')
        frequencies = list(np.round(np.arange(start, stop + step / 2, step), 6))
        gains = list(args.sweep_gains or DEFAULT_SWEEP_GAINS)
        if args.hold is not None:
            sys.exit('--hold needs one frequency.')
    else:
        frequencies = [frequency]
        gains = [args.hold] if args.hold is not None else list(args.gains or DEFAULT_GAINS)
    if min(frequencies) < 10.0 or max(frequencies) > FS_MHZ - 10.0:
        sys.exit(f'Frequencies must be within 10 .. {FS_MHZ - 10:g} MHz.')
    if gains != sorted(gains) or len(set(gains)) != len(gains) or min(gains) < 1:
        sys.exit('Gains must be increasing and >= 1.')
    if args.max_gain > FULL_SCALE_GAIN:
        sys.exit(f'--max-gain is at most {FULL_SCALE_GAIN}.')
    if args.max_amp_input > 0.0:
        sys.exit('--max-amp-input above 0 dBm is not allowed (amplifier absolute maximum +5 dBm).')
    if max(gains) > args.max_gain:
        sys.exit(f'Gains above --max-gain {args.max_gain} refused: {[g for g in gains if g > args.max_gain]}')

    if setup != 'both':
        measure(args, setup, frequencies, sweep, gains)
        return
    step_args = copy.copy(args)
    step_args.no_show, step_args.attenuation = True, None
    print('\n========== Step 1 of 2: DAC_B alone ==========')
    if not measure(step_args, 'dac', frequencies, sweep, gains):
        return
    print('\n========== Step 2 of 2: amplifier + circulator + attenuator ==========')
    measure(args, 'chain', frequencies, sweep, gains)


def measure(args, setup, frequencies, sweep, gains):
    """ One setup: measure, save, plot. Returns False if interrupted. """
    setup_label, default_att = SETUPS[setup]
    attenuation = default_att if args.attenuation is None else args.attenuation
    what = (f'{len(frequencies)} frequencies {frequencies[0]:g} .. {frequencies[-1]:g} MHz, gains {gains}'
            if sweep is not None else f'{frequencies[0]:g} MHz, gains {gains}')
    print(f'\nSetup "{setup}": {setup_label}, attenuation {attenuation:g} dB in front of the detector.\n{what}')
    if sweep is not None:
        minutes = len(frequencies) * len(gains) * (args.average + args.settle + 0.4) / 60
        print(f'About {minutes:.0f} min.')
    print(CABLING[setup])
    if not args.simulate:
        try:
            input('Press Enter when the cables are connected (Ctrl+C to cancel) ')
        except KeyboardInterrupt:
            print('\nCancelled.')
            return False

    def zone_for(f_mhz):
        return int(args.nqz) if args.nqz != 'auto' else (1 if f_mhz < FS_MHZ / 2 else 2)

    def over_limits(point):
        amp_input = point + CIRCULATOR_LOSS - AMP_MIN_GAIN if setup == 'chain' else -99.0
        return (point > args.max_point_power or point - attenuation > args.max_detector_power
                or amp_input > args.max_amp_input, amp_input)

    from rfsoc_nv import QickBoard, SteppedCW

    state = {'gain': 0}
    detector = (FakeDetector(attenuation, setup, state) if args.fake_detector
                else UsbAdcDetector(attenuation, args.port))
    board = None
    cws = {}
    results = []  # per frequency: (f MHz, nqz, rows [gain, point, det, V, V std], stop reason)
    floor_row = None
    interrupted = ''
    now = time.localtime()

    def play(f_mhz, nqz, gain):
        for other in cws.values():
            if other.running:
                other.stop()
        if nqz not in cws:
            cws[nqz] = SteppedCW(board, gen_ch=0, nqz=nqz, check_zone=False)
        cw = cws[nqz]
        cw.configure([f_mhz * 1e6], gain=gain)
        cw.start()
        state.update(gain=gain, freq=f_mhz)

    def gain_sweep(f_mhz, nqz, verbose):
        rows, reason, previous = [], '', None
        for gain in gains:
            if setup == 'chain' and gain > SAFE_MAX_GAIN and previous is None:
                reason = f'no reading inside the detector range up to gain {SAFE_MAX_GAIN}: higher gains skipped'
                break
            if previous is not None:
                predicted = previous[1] + 20 * math.log10(gain / previous[0])
                too_high, amp_input = over_limits(predicted)
                if too_high:
                    reason = (f'stopped before gain {gain}: predicted {predicted:.1f} dBm at the measured point'
                              + (f', amplifier input up to {amp_input:.1f} dBm' if setup == 'chain' else ''))
                    break
            play(f_mhz, nqz, gain)
            time.sleep(args.settle)
            v, point, sv = detector.read(args.average)
            det = point - attenuation
            rows.append([gain, point, det, v, sv])
            if verbose:
                flag = '' if DETECTOR_RANGE[0] <= det <= DETECTOR_RANGE[1] else '   (outside the detector range)'
                print(f'  {gain:5d}   {v:8.3f}     {det:9.2f}      {point:9.2f}{flag}')
            if over_limits(point)[0]:
                reason = f'stopped at gain {gain}: {point:.1f} dBm at the measured point is over a limit'
                break
            if DETECTOR_RANGE[0] <= det <= DETECTOR_RANGE[1]:
                previous = (gain, point)
        return rows, reason

    try:
        board = QickBoard(max_gain=max(gains), host=args.host, simulate=args.simulate)
        board.connect()
        board.outputs_off()
        fs = board.soccfg['gens'][0]['fs']
        if abs(fs - FS_MHZ) > 1:
            print(f'Note: DAC sample rate {fs} MHz, not {FS_MHZ} MHz: the automatic Nyquist zone uses {FS_MHZ / 2}.')
        v, point, sv = detector.read(args.average)
        floor_row = [0, point, point - attenuation, v, sv]
        print(f'\nOutputs off: detector {v:.3f} V, {point - attenuation:.2f} dBm ({point:.2f} dBm at the measured '
              f'point).\n')

        if sweep is None:
            f, nqz = frequencies[0], zone_for(frequencies[0])
            probe = SteppedCW(board, gen_ch=0, nqz=nqz, check_zone=False)
            played = probe.round_frequency(f * 1e6) / 1e6
            print(f'Tone {played:.3f} MHz (image {fs - played:.3f} MHz), DAC Nyquist zone {nqz}.')
            if abs(f - FS_MHZ / 2) < IMAGE_WARN_MHZ:
                print('  tone and image are close to fs/2: the detector reads both.')
            if setup == 'chain' and not CIRCULATOR_BAND[0] <= f <= CIRCULATOR_BAND[1]:
                print(f'  outside the circulator band {CIRCULATOR_BAND[0]:g}-{CIRCULATOR_BAND[1]:g} MHz: the result is '
                      f'not the power at the antenna.')
            if args.hold is not None:
                play(f, nqz, args.hold)
                print(f'Gain {args.hold} on. Ctrl+C to switch off.')
                while True:
                    v, point, sv = detector.read(1.0)
                    print(f'  {args.hold:5d}   {v:8.3f} V   {point - attenuation:8.2f} dBm at the detector   '
                          f'{point:8.2f} dBm at the measured point   {time.strftime("%H:%M:%S")}')
                    if over_limits(point)[0]:
                        print('Stopped: over a limit.')
                        break
            else:
                print('\n   gain   detector V   detector dBm   measured point dBm')
                rows, reason = gain_sweep(f, nqz, verbose=True)
                results.append((f, nqz, rows, reason))
                if reason:
                    print(reason)
        else:
            print(f'   f (MHz)  zone   ' + '   '.join(f'gain {g:>5d}' for g in gains) + '   (dBm at the measured point)')
            for f in frequencies:
                nqz = zone_for(f)
                rows, reason = gain_sweep(f, nqz, verbose=False)
                results.append((f, nqz, rows, reason))
                measured = {int(r[0]): r for r in rows}
                cells = []
                for g in gains:
                    r = measured.get(g)
                    if r is None:
                        cells.append('       --')
                    else:
                        inside = DETECTOR_RANGE[0] <= r[2] <= DETECTOR_RANGE[1]
                        cells.append(f'{r[1]:8.2f}' + (' ' if inside else '*'))
                note = '  image close' if abs(f - FS_MHZ / 2) < IMAGE_WARN_MHZ else ''
                if setup == 'chain' and not CIRCULATOR_BAND[0] <= f <= CIRCULATOR_BAND[1]:
                    note += '  outside circulator band'
                print(f'  {f:8.1f}   {nqz}   ' + '   '.join(f'{c:>10s}' for c in cells) + note
                      + (f'  ({reason})' if reason else ''))
            print('  * outside the detector range')
    except KeyboardInterrupt:
        interrupted = 'interrupted (Ctrl+C)'
    finally:
        state['gain'] = 0
        if board is not None:
            try:
                board.outputs_off()
                print('All outputs off.')
            finally:
                board.close()
        detector.close()
    if interrupted:
        print(interrupted)
    if not results or floor_row is None:
        return not interrupted

    base_name = time.strftime('%Y%m%d-%H%M-%S', now) + f'_rfsoc_power_{setup}_'
    base_name += (f'{frequencies[0]:.0f}MHz_nqz{results[0][1]}' if sweep is None
                  else f'sweep_{frequencies[0]:.0f}-{frequencies[-1]:.0f}MHz')
    base = os.path.join(data_folder(now), base_name + ('_SIMULATION' if args.simulate else ''))
    date_txt = time.strftime('%Y-%m-%d %H:%M', now)
    head = [f'RFSoC DAC_B power, measured {time.strftime("%Y-%m-%d %H:%M:%S", now)}'
            + (' (SIMULATION)' if args.simulate else ''),
            f'setup: {setup} = {setup_label}, attenuation {attenuation:g} dB in front of the ZX47-40LN-S+ / USBADC',
            f'Nyquist zone {args.nqz}, average {args.average} s, settle {args.settle} s, detector calibration: datasheet '
            f'(1-2 dB); outputs off: {floor_row[1]:.2f} dBm at the measured point',
            *([f'note: {args.note}'] if args.note else []),
            *([interrupted] if interrupted else [])]
    title = (f'RFSoC DAC_B, setup "{setup}" ({setup_label}, {attenuation:g} dB) - measured {date_txt}'
             + (' - SIMULATION' if args.simulate else ''))
    if sweep is None:
        single_result(results[0], floor_row, setup, attenuation, args, base, head, title, date_txt)
    else:
        sweep_result(results, floor_row, gains, setup, attenuation, args, base, head, title, date_txt)
    return not interrupted


def _pyplot(args):
    import matplotlib
    if args.no_show or args.simulate:
        matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    return plt


def single_result(result, floor_row, setup, attenuation, args, base, head, title, date_txt):
    f, nqz, rows, reason = result
    if not rows:
        return
    table = np.array([floor_row] + rows, dtype=float)
    on = table[1:]
    good = usable_points(table)
    offset, fit_pts = linear_fit(good, args.fit_max_gain)
    lines = [f'frequency {f} MHz, Nyquist zone {nqz}'] + ([reason] if reason else [])
    compression = np.full(len(on), np.nan)
    if offset is not None:
        x = 20 * np.log10(fit_pts[:, 0])
        slope = float(np.polyfit(np.log10(fit_pts[:, 0]), fit_pts[:, 1], 1)[0])
        residual = float(np.max(np.abs(fit_pts[:, 1] - (offset + x))))
        lines.append(f'Linear fit (gains {fit_pts[0, 0]:.0f}..{fit_pts[-1, 0]:.0f}): P = {offset:.2f} dBm + '
                     f'20 log10(gain); max deviation {residual:.2f} dB; free slope {slope:.2f} dB/decade (20 expected)')
        lines.append(f'  => full scale ({FULL_SCALE_GAIN}) if linear: {offset + 20 * math.log10(FULL_SCALE_GAIN):+.2f} '
                     f'dBm; gain {CAL_GAIN}: {offset + 20 * math.log10(CAL_GAIN):+.2f} dBm')
        in_good = np.isin(on[:, 0], good[:, 0])
        compression[in_good] = on[in_good, 1] - (offset + 20 * np.log10(on[in_good, 0]))
    else:
        lines.append('No fit: fewer than 2 usable points.')
    path_gain = np.full(len(on), np.nan)
    reference = None
    if setup == 'chain':
        reference, dac = dac_reference(f, nqz, args.simulate)
        if reference:
            in_good = np.isin(on[:, 0], good[:, 0])  # chain point inside the detector range, above the floor
            path_gain[in_good] = on[in_good, 1] - dac(on[in_good, 0])
            lines.append(f'DAC reference: {reference}')
            lines.append('Gain of the path (amplifier + circulator + cables) = chain - DAC: '
                         + ', '.join(f'{g:.0f}: {p:.1f} dB' for g, p in zip(on[:, 0], path_gain) if not np.isnan(p)))
        else:
            lines.append(f'No dac measurement at {f:.0f} MHz, zone {nqz}: run --setup dac once for the path gain.')
        if offset is not None:
            port2 = offset + 20 * math.log10(CAL_GAIN) + CIRCULATOR_PASS_LOSS
            lines.append(f'For rfsoc_microwave (power at circulator port 2 = antenna side, measured point + '
                         f'{CIRCULATOR_PASS_LOSS:g} dB): calibration_gain: {CAL_GAIN}, calibration_power: {port2:.1f}'
                         f'  # measured {date_txt}, {f:.0f} MHz, nqz {nqz}')
    lines.append(f'Highest power measured: {np.max(on[:, 1]):+.2f} dBm at gain {on[np.argmax(on[:, 1]), 0]:.0f}')
    if setup == 'chain':
        lines.append(f'Estimated power at the antenna (circulator port 2 = measured point + {CIRCULATOR_PASS_LOSS:g} dB, '
                     f'valid with port 2 open during the measurement):')
        lines += [f'  gain {g:5.0f}: {p + CIRCULATOR_PASS_LOSS:+6.2f} dBm ({10 ** ((p + CIRCULATOR_PASS_LOSS) / 10):7.2f} mW)'
                  for g, p in good[:, :2]]
    print('\n' + '\n'.join(lines))

    header = '\n'.join(head + lines + ['gain (0 = outputs off)\tmeasured_point_dBm\tdetector_dBm\tdetector_V\t'
                                       'detector_V_std\tdeviation_from_linear_dB\tpath_gain_dB'])
    extra = np.column_stack([np.r_[np.nan, compression], np.r_[np.nan, path_gain]])
    np.savetxt(base + '.dat', np.column_stack([table, extra]), delimiter='\t', header=header, fmt='%.4f')
    print(f'Saved {base}.dat')

    plt = _pyplot(args)
    panels = 3 if reference else 2
    fig, axes = plt.subplots(1, panels, figsize=(5.2 * panels, 4.6))
    ax = axes[0]
    ax.semilogx(on[:, 0], on[:, 1], 'o', label='measured')
    if offset is not None:
        g = np.logspace(np.log10(on[:, 0].min()), np.log10(FULL_SCALE_GAIN), 100)
        ax.semilogx(g, offset + 20 * np.log10(g), '-', lw=1, label=f'{offset:.2f} dBm + 20 log10(gain)')
    ax.axhline(table[0, 1], color='gray', ls=':', label='outputs off')
    ax.axhspan(DETECTOR_RANGE[0] + attenuation, DETECTOR_RANGE[1] + attenuation, color='green', alpha=0.06,
               label='detector range')
    ax.set_ylabel('power at the measured point (dBm)' if setup == 'chain' else 'DAC_B output power (dBm)')
    ax.set_title('Power vs gain')
    ax.legend(fontsize=8)
    ax = axes[1]
    ax.semilogx(on[:, 0], compression, 'o-')
    ax.axhline(0, color='gray', lw=0.8)
    ax.axvline(args.fit_max_gain, color='gray', ls=':', lw=0.8)
    ax.set_ylabel('measured - linear fit (dB)')
    ax.set_title('Deviation from linear (compression < 0)')
    if reference:
        ax = axes[2]
        ax.semilogx(on[:, 0], path_gain, 'o-')
        ax.axhspan(31, 40, color='orange', alpha=0.08, label='amplifier datasheet 31-40 dB')
        ax.axhline(37, color='orange', ls=':', lw=0.8, label='typical 37 dB')
        ax.set_ylabel('chain - DAC (dB)')
        ax.set_title('Gain of the amplifier path')
        ax.legend(fontsize=8)
    for ax in axes:
        ax.set_xlabel('generator gain (DAC units)')
        ax.grid(alpha=0.3, which='both')
    fig.suptitle(f'{title}\n{f:.0f} MHz, Nyquist zone {nqz}', fontsize=10)
    _finish(plt, fig, base, args)


def sweep_result(results, floor_row, gains, setup, attenuation, args, base, head, title, date_txt):
    floor = floor_row[1]
    freqs = np.array([r[0] for r in results])
    zones = np.array([r[1] for r in results])
    power = np.full((len(results), len(gains)), np.nan)  # measured point, inside the detector range only
    offsets = np.full(len(results), np.nan)
    path_gain = np.full(len(results), np.nan)
    references = set()
    for i, (f, nqz, rows, reason) in enumerate(results):
        if not rows:
            continue
        table = np.array([floor_row] + rows, dtype=float)
        good = usable_points(table, floor)
        for r in good:
            power[i, gains.index(int(r[0]))] = r[1]
        offset, _ = linear_fit(good, args.fit_max_gain)
        if offset is not None:
            offsets[i] = offset
            if setup == 'chain':
                name, dac = dac_reference(f, nqz, args.simulate)
                if name:
                    references.add(name)
                    path_gain[i] = float(offset + 20 * math.log10(CAL_GAIN) - dac([CAL_GAIN])[0])
    cal_power = offsets + 20 * math.log10(CAL_GAIN)
    full_scale_linear = offsets + 20 * math.log10(FULL_SCALE_GAIN)
    fs_col = gains.index(FULL_SCALE_GAIN) if FULL_SCALE_GAIN in gains else None
    compression = power[:, fs_col] - full_scale_linear if fs_col is not None else np.full(len(results), np.nan)

    lines = [f'frequency sweep {freqs[0]:g} .. {freqs[-1]:g} MHz, {len(freqs)} points, gains {gains}',
             f'calibration point = linear fit at gain {CAL_GAIN} (gains <= {args.fit_max_gain}); compression = measured '
             f'at full scale - linear fit']
    if np.any(~np.isnan(cal_power)):
        i_max, i_min = np.nanargmax(cal_power), np.nanargmin(cal_power)
        lines.append(f'power at gain {CAL_GAIN}: {np.nanmin(cal_power):+.1f} dBm ({freqs[i_min]:g} MHz) .. '
                     f'{np.nanmax(cal_power):+.1f} dBm ({freqs[i_max]:g} MHz)')
    if fs_col is not None and np.any(~np.isnan(power[:, fs_col])):
        lines.append(f'power at full scale: {np.nanmin(power[:, fs_col]):+.1f} .. {np.nanmax(power[:, fs_col]):+.1f} dBm')
    if setup == 'chain':
        lines.append('DAC reference: ' + (', '.join(sorted(references)) if references else
                                          'none (run --setup dac with the same sweep for the path gain)'))
    antenna = power + CIRCULATOR_PASS_LOSS if setup == 'chain' else None
    if setup == 'chain':
        lines.append(f'Estimated power at the antenna (circulator port 2 = measured point + {CIRCULATOR_PASS_LOSS:g} dB, '
                     f'valid with port 2 open, inside {CIRCULATOR_BAND[0]:g}-{CIRCULATOR_BAND[1]:g} MHz):')
        for j, g in enumerate(gains):
            col = antenna[:, j]
            band = (freqs >= CIRCULATOR_BAND[0]) & (freqs <= CIRCULATOR_BAND[1]) & ~np.isnan(col)
            if np.any(band):
                lines.append(f'  gain {g:5d}: {np.min(col[band]):+.1f} .. {np.max(col[band]):+.1f} dBm')
    skipped = [f'{r[0]:g} MHz: {r[3]}' for r in results if r[3]]
    lines += [f'  {s}' for s in skipped]
    print('\n' + '\n'.join(lines))

    columns = (['f_MHz', 'nqz'] + [f'P_gain{g}_dBm' for g in gains]
               + ['fit_offset_dBm', f'P_gain{CAL_GAIN}_fit_dBm', 'compression_full_scale_dB', 'path_gain_dB'])
    if setup == 'chain':  # after the four columns read by dac_reference (counted from the end): keep them last
        columns = columns[:2 + len(gains)] + [f'antenna_gain{g}_dBm' for g in gains] + columns[2 + len(gains):]
    header = '\n'.join(head + lines + ['P = power at the measured point, NaN outside the detector range',
                                       '\t'.join(columns)])
    parts = [freqs, zones, power] + ([antenna] if setup == 'chain' else [])
    data = np.column_stack(parts + [offsets, cal_power, compression, path_gain])
    np.savetxt(base + '.dat', data, delimiter='\t', header=header, fmt='%.4f')
    print(f'Saved {base}.dat')

    plt = _pyplot(args)
    panels = 3 if setup == 'chain' and references else 2
    fig, axes = plt.subplots(1, panels, figsize=(5.4 * panels, 4.8))
    ax = axes[0]
    for j, g in enumerate(gains):
        ax.plot(freqs, power[:, j], 'o-', ms=3, label=f'gain {g}')
    ax.plot(freqs, cal_power, 'k--', lw=1, label=f'gain {CAL_GAIN} (fit)')
    if setup == 'chain':
        if freqs.min() < CIRCULATOR_BAND[0]:
            ax.axvspan(freqs.min(), CIRCULATOR_BAND[0], color='gray', alpha=0.12, label='outside circulator band')
        if freqs.max() > CIRCULATOR_BAND[1]:
            ax.axvspan(CIRCULATOR_BAND[1], freqs.max(), color='gray', alpha=0.12)
    ax.set_ylabel(f'measured point (dBm); antenna = +{CIRCULATOR_PASS_LOSS:g} dB' if setup == 'chain'
                  else 'DAC_B output power (dBm)')
    ax.set_title('Power vs frequency')
    ax.legend(fontsize=8)
    ax = axes[1]
    ax.plot(freqs, compression, 'o-', ms=3)
    ax.axhline(0, color='gray', lw=0.8)
    ax.set_ylabel('measured - linear fit (dB)')
    ax.set_title(f'Compression at full scale ({FULL_SCALE_GAIN})')
    if panels == 3:
        ax = axes[2]
        ax.plot(freqs, path_gain, 'o-', ms=3)
        ax.axhspan(31, 40, color='orange', alpha=0.08, label='amplifier datasheet 31-40 dB')
        ax.axhline(37, color='orange', ls=':', lw=0.8, label='typical 37 dB')
        ax.set_ylabel('chain - DAC (dB)')
        ax.set_title(f'Gain of the amplifier path (gain {CAL_GAIN})')
        ax.legend(fontsize=8)
    for ax in axes:
        ax.set_xlabel('frequency (MHz)')
        ax.axvline(FS_MHZ / 2, color='red', ls=':', lw=0.8)
        ax.axvspan(FS_MHZ / 2 - IMAGE_WARN_MHZ, FS_MHZ / 2 + IMAGE_WARN_MHZ, color='red', alpha=0.05)
        ax.grid(alpha=0.3)
    axes[0].text(FS_MHZ / 2, 0.02, ' fs/2: zone 1 | zone 2', color='red', fontsize=7, transform=axes[0].get_xaxis_transform())
    fig.suptitle(f'{title}\nfrequency sweep, Nyquist zone {args.nqz}', fontsize=10)
    _finish(plt, fig, base, args)


def _finish(plt, fig, base, args):
    fig.tight_layout()
    fig.savefig(base + '.png', dpi=150)
    print(f'Saved {base}.png')
    if not (args.no_show or args.simulate):
        plt.show()


if __name__ == '__main__':
    main()
