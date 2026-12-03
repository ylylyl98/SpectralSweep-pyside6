"""Interpret announced Local WinUSB exposure limits in milliseconds."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


@dataclass(frozen=True)
class LocalExposure:
    minimum_ms: float
    maximum_ms: float
    step_ms: float
    decimals: int

    def accepts(self, value):
        if isinstance(value, bool):
            return False
        try:
            exposure = Decimal(str(value))
            return (exposure.is_finite() and Decimal(str(self.minimum_ms)) <= exposure <= Decimal(str(self.maximum_ms))
                    and exposure % Decimal(str(self.step_ms)) == 0)
        except InvalidOperation:
            return False

    def floor(self, value):
        step = Decimal(str(self.step_ms))
        return max(self.minimum_ms, float((Decimal(str(value)) // step) * step))

    def default(self, preferred):
        if self.accepts(preferred):
            return float(preferred)
        return 100. if self.accepts(100.) else self.minimum_ms

    def require(self, value):
        if not self.accepts(value):
            raise ValueError(f'Local WinUSB exposure must be {self.minimum_ms:g}–{self.maximum_ms:g} ms '
                             f'in {self.step_ms:g} ms steps; received {value!s} ms.')


def local_exposure(data):
    bounds = data.get('exposure_range_ms')
    if bounds is None:
        if data.get('fixed_exposure_ms') is not None:
            bounds = [data['fixed_exposure_ms']] * 2
        elif 'exposure_min_ms' in data or 'exposure_max_ms' in data:
            bounds = [data.get('exposure_min_ms'), data.get('exposure_max_ms')]
        else:
            bounds = [100, 100]
    step = data.get('exposure_step_ms', 1)
    places = data.get('exposure_decimals', 0)
    valid_shape = isinstance(bounds, (list, tuple)) and len(bounds) == 2
    if (not valid_shape or type(places) is not int or not 0 <= places <= 6
            or any(type(v) not in (int, float) for v in (*bounds, step))):
        raise ValueError('Invalid Local WinUSB exposure capability')
    spec = LocalExposure(float(bounds[0]), float(bounds[1]), float(step), places)
    try:
        quantum = Decimal(1).scaleb(-places)
        tick = Decimal(str(step))
        if (not 0 < spec.minimum_ms <= spec.maximum_ms < float('inf')
                or not tick.is_finite() or tick <= 0 or tick % quantum
                or not all(spec.accepts(bound) for bound in bounds)):
            raise ValueError('Invalid Local WinUSB exposure capability')
    except InvalidOperation as exc:
        raise ValueError('Invalid Local WinUSB exposure capability') from exc
    return spec
