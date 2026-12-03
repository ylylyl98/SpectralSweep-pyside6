"""Bounded manual recipes and lossless software accumulation evidence."""
import hashlib
import math
import struct
import uuid
from decimal import Decimal


MAX_EXPOSURE_MS = 5000
WIRE_MAX_EXPOSURE_US = (1 << 32) - 1
CONTROLLER_GAIN_OPTIONS = {1: 'Low (X1)', 3: 'High (GAMMA)'}
DEFAULT_CONTROLLER_GAIN = 3
_SMART_HEAD_GAIN_WORDS = {1: 8, 3: 136}


def recipe(exposure_ms, accumulations, *, maximum_ms=MAX_EXPOSURE_MS):
    values = []
    if type(maximum_ms) is not int or not 10 <= maximum_ms <= MAX_EXPOSURE_MS:
        raise ValueError('Invalid Local WinUSB exposure capability')
    for value, low, high, label in ((exposure_ms,10,maximum_ms,'exposure (ms)'),
                                   (accumulations,1,100,'accumulations')):
        if (isinstance(value, bool) or not isinstance(value, (int,float))
                or not math.isfinite(value) or int(value) != value or not low <= value <= high):
            raise ValueError(f'Local WinUSB {label} must be an integer from {low} to {high}')
        values.append(int(value))
    return tuple(values)


def exposure_microseconds(exposure_ms):
    """Translate a millisecond value to a lossless whole-microsecond recipe."""
    if (isinstance(exposure_ms, bool) or not isinstance(exposure_ms, (int, float))
            or not 0 < exposure_ms <= WIRE_MAX_EXPOSURE_US / 1000
            or not math.isfinite(exposure_ms)):
        raise ValueError('Local WinUSB exposure must be positive and fit the native microsecond field')
    value = Decimal(str(exposure_ms)) * 1000
    if value != value.to_integral_value():
        raise ValueError('Local WinUSB exposure must use whole microseconds (0.001 ms)')
    return int(value)


def microsecond_recipe(exposure_ms, accumulations, *, minimum_us, maximum_us):
    if (type(minimum_us) is not int or type(maximum_us) is not int
            or not 1 <= minimum_us <= maximum_us <= WIRE_MAX_EXPOSURE_US):
        raise ValueError('Invalid Local WinUSB microsecond exposure capability')
    exposure_us = exposure_microseconds(exposure_ms)
    if not minimum_us <= exposure_us <= maximum_us:
        raise ValueError(f'Local WinUSB exposure must be {minimum_us} to {maximum_us} microseconds')
    if (isinstance(accumulations, bool) or not isinstance(accumulations, (int, float))
            or not 1 <= accumulations <= 100 or int(accumulations) != accumulations):
        raise ValueError('Local WinUSB accumulations must be an integer from 1 to 100')
    return exposure_us, int(accumulations)


def validate_controller_gain(value):
    if type(value) is not int or value not in CONTROLLER_GAIN_OPTIONS:
        raise ValueError('Local WinUSB controller gain must be 1 (X1) or 3 (GAMMA)')
    return value


def controller_gain_proof(receipt, gain):
    expected = {'gain_protocol': 1, 'controller_gain': gain, 'controller_gain_readback': gain,
                'analog_gain_readback': gain,
                'smart_head_gain_word': _SMART_HEAD_GAIN_WORDS[validate_controller_gain(gain)],
                'controller_gain_verified': True}
    if any(type(receipt.get(key)) is not type(value) or receipt[key] != value for key, value in expected.items()):
        raise ValueError('Native controller gain getter or Smart Head wire evidence does not match the requested gain')
    return expected


def microsecond_timing(receipt, exposure_us):
    """Validate the requested duration, SDK getter and actual timer independently."""
    getter = receipt.get('exposure_readback_us')
    expected_getter = exposure_us if exposure_us < 100_000 else ((exposure_us + 500) // 1000) * 1000
    if (type(receipt.get('long_exposure_protocol')) is not int or receipt['long_exposure_protocol'] != 2
            or type(receipt.get('exposure_us')) is not int or receipt['exposure_us'] != exposure_us
            or type(getter) is not int or getter != expected_getter):
        raise ValueError('Native requested exposure or SDK getter does not match')
    mode, mantissa, exponent, ticks = (receipt.get(key) for key in
                                       ('exposure_timer_mode', 'exposure_timer_mantissa',
                                        'exposure_timer_exponent', 'exposure_timer_ticks_100ns'))
    if (mode not in ('100ns', '1ms') or any(type(value) is not int for value in (mantissa, exponent, ticks))
            or not 1 <= mantissa <= 255 or not 0 <= exponent <= 15):
        raise ValueError('Native exposure timer encoding is invalid')
    quantum = (1 << exponent) * (1 if mode == '100ns' else 10_000)
    if ticks != mantissa * quantum or not 0 <= getter * 10 - ticks <= quantum:
        raise ValueError('Native programmed timer does not match its encoding or SDK getter')
    return {'exposure_readback_us': getter, 'exposure_timer_mode': mode,
            'exposure_timer_mantissa': mantissa, 'exposure_timer_exponent': exponent,
            'exposure_timer_ticks_100ns': ticks}


def raw_payload(counts):
    if (not isinstance(counts, list) or len(counts) != 512
            or any(isinstance(x, bool) or not isinstance(x,(int,float)) or not math.isfinite(x)
                   or int(x) != x or not 0 <= x <= 65535 for x in counts)):
        raise ValueError('Saved export is missing raw detector counts')
    return struct.pack('<512H', *(int(x) for x in counts))


def _verified_microsecond_frame(native, exposure_us, gain):
    receipt = native.get('native_receipt') or {}
    timing = microsecond_timing(receipt, exposure_us)
    gain_evidence = controller_gain_proof(receipt, gain)
    return (type(native.get('long_exposure_protocol')) is int and native['long_exposure_protocol'] == 2
            and type(native.get('exposure_us')) is int and native['exposure_us'] == exposure_us
            and exposure_microseconds(native.get('exposure_ms')) == exposure_us
            and all(type(native.get(key)) is type(value) and native[key] == value
                    for key, value in {**timing, **gain_evidence}.items()))


def saved_members(snapshot):
    """Validate every constituent before allowing any save acknowledgement."""
    native = snapshot['native_capture']
    if native.get('acquisition_backend') != 'winusb_local':
        raise ValueError('Not a local WinUSB export')
    if 'batch_protocol' not in native:
        payload = raw_payload(snapshot['raw_accumulated_counts'])
        if hashlib.sha256(payload).hexdigest() != native['payload_sha256']:
            raise ValueError('Saved raw detector counts do not match the acquired frame')
        if native.get('long_exposure_protocol') == 2 and not _verified_microsecond_frame(
                native, exposure_microseconds(native.get('exposure_ms')), native.get('controller_gain')):
            raise ValueError('Saved frame has inconsistent native microsecond exposure')
        return [native]
    if type(native['batch_protocol']) is not int or native['batch_protocol'] != 1:
        raise ValueError('Unsupported accumulation evidence')
    microseconds = native.get('long_exposure_protocol') == 2
    if microseconds:
        exposure, n = microsecond_recipe(native['exposure_ms'], native['accumulations'],
                                         minimum_us=1, maximum_us=WIRE_MAX_EXPOSURE_US)
        if type(native.get('exposure_us')) is not int or native['exposure_us'] != exposure:
            raise ValueError('Accumulation microsecond exposure is inconsistent')
        gain = validate_controller_gain(native.get('controller_gain'))
    else:
        exposure, n = recipe(native['exposure_ms'], native['accumulations'])
    batch = native['batch_id']
    if str(uuid.UUID(batch)) != batch: raise ValueError('Invalid acquisition batch ID')
    frames, counts = native['frames'], native['raw_frames']
    if not isinstance(frames,list) or not isinstance(counts,list) or len(frames) != n or len(counts) != n:
        raise ValueError('Incomplete accumulation evidence')
    sums, ids, session, previous = [0]*512, set(), None, None
    for i, (frame, raw) in enumerate(zip(frames,counts), 1):
        payload = raw_payload(raw)
        request = frame['request_id']; sequence = frame['request_sequence']
        if (frame.get('acquisition_backend') != 'winusb_local' or frame.get('frame_cleanup_verified') is not True
                or str(uuid.UUID(request)) != request or request in ids
                or type(sequence) is not int or sequence < 1
                or (previous is not None and sequence != previous+1)
                or (session is not None and frame['bridge_session_id'] != session)
                or (not _verified_microsecond_frame(frame, exposure, gain) if microseconds
                    else frame.get('exposure_ms') != exposure or frame.get('long_exposure_protocol') == 2)
                or hashlib.sha256(payload).hexdigest() != frame['payload_sha256']):
            raise ValueError('Accumulation subframe identity, exposure or payload mismatch')
        context = frame['request_context']
        if (context.get('batch_id'),context.get('accumulation_index'),context.get('accumulations')) != (batch,i,n):
            raise ValueError('Accumulation subframe belongs to another batch')
        ids.add(request); session=frame['bridge_session_id']; previous=sequence
        sums=[a+int(b) for a,b in zip(sums,raw)]
    if snapshot['raw_accumulated_counts'] != sums:
        raise ValueError('Saved accumulated counts do not match all raw subframes')
    return frames
