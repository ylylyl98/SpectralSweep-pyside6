"""Conservative Ne/Ar matching and independent broad validation; no hardware I/O."""
import itertools
import re
import numpy as np
from scipy.signal import find_peaks
from app.wavelength_calibration import fit_calibration, fit_broad_calibration, valid_context
from utils.local_exposure import local_exposure


def is_local_winusb(data):
    if data.get('acquisition_backend') == 'winusb_local':
        return True
    context = data.get('context')
    detector = context.get('detector') if isinstance(context, dict) else None
    return isinstance(detector, dict) and detector.get('acquisition_backend') == 'winusb_local'


def local_winusb_exposure_range(data):
    """Use the verified installed recipe, including fixed-exposure helpers."""
    spec = local_exposure(data)
    return spec.minimum_ms, spec.maximum_ms


def peaks(counts):
    y=np.asarray(counts,dtype=float)
    if y.shape!=(512,) or not np.all(np.isfinite(y)): raise ValueError('Invalid detector frame')
    noise=max(1.,np.median(np.abs(np.diff(y)-np.median(np.diff(y))))/.6745/np.sqrt(2))
    ids,props=find_peaks(y,prominence=max(8*noise,(y.max()-np.median(y))*.025),distance=5)
    ids=sorted(sorted(ids,key=lambda i:y[i],reverse=True)[:16])
    result=[]
    for i in ids:
        denominator=y[i-1]-2*y[i]+y[i+1]
        offset=.5*(y[i-1]-y[i+1])/denominator if denominator else 0
        result.append(i+1+float(np.clip(offset,-.5,.5)))
    return np.asarray(result)


CALIBRATION_MAX_EXPOSURE_MS = 16000.


def exposure_retry(frame, exposure_ms, attempt, maximum_ms=10000.):
    """Bounded retries. ADC clipping check only for explicitly known uint16 data."""
    y=np.asarray(frame['counts'],dtype=float)
    if y.shape!=(512,) or not np.all(np.isfinite(y)): raise ValueError('Invalid detector frame')
    local = is_local_winusb(frame)
    minimum_ms = 1.
    if local:
        spec = local_exposure(frame)
        # Longer lamp exposures mostly integrate dark signal; cap the automatic retry.
        minimum_ms, maximum_ms = spec.minimum_ms, min(spec.maximum_ms, CALIBRATION_MAX_EXPOSURE_MS)
        if not spec.accepts(exposure_ms):
            raise ValueError('Calibration exposure is outside the Local WinUSB recipe')
    if attempt>=4:return None
    if frame.get('winspec_datatype')==3 and y.max()>=62000:
        next_ms = exposure_ms / 4
        if local:
            next_ms = spec.floor(next_ms)
        return max(minimum_ms, next_ms) if exposure_ms > minimum_ms else None
    noise=max(1.,np.median(np.abs(np.diff(y)-np.median(np.diff(y))))/.6745)
    if (y.max()-np.median(y)<30*noise or len(peaks(y))<6) and exposure_ms<maximum_ms:
        next_ms = min(maximum_ms, exposure_ms * 4)
        return spec.floor(next_ms) if local else next_ms
    return None


def nominal_nm_per_pixel(center_nm, grooves):
    """Local |d lambda/d pixel| at the detector center for this SP-500i/512 x 50 um installation.

    Evaluated from the nominal grating-equation model (500 mm, 50 um, 17.2 deg
    included angle) at the frame's center wavelength. It only sizes the blind
    search window; it is not a calibration. Falls back to the 300 g/mm
    reference dispersion scaled by groove density beyond the model's limit.
    """
    from app.physical_wavelength_calibration import geometry_axis, _SP500I_OPTICS as optics
    focal = optics['focal_length_mm'] * 1e3 / optics['pixel_pitch_um']
    parameters = [focal, 256.5, np.radians(optics['included_angle_deg']) / 2, 0., 0.]
    try:
        slope = abs(float(geometry_axis(center_nm, 257.5, parameters, grooves)
                          - geometry_axis(center_nm, 255.5, parameters, grooves))) / 2
    except ValueError:
        slope = 0.
    return slope if np.isfinite(slope) and slope > 0 else .315 * 300 / grooves


SEED_SLOPE_WINDOW = (.8, 1.25)  # relative to the nominal; measured slopes are within ~3% of it


def match_frame(frame, reference, tolerance=.2):
    context=frame.get('context')
    if not valid_context(context):raise ValueError('Missing acquisition identity')
    y=np.asarray(frame['counts'],dtype=float)
    if frame.get('winspec_datatype')==3 and np.max(y)>=62000:raise ValueError('Saturated spectrum')
    p=peaks(y)
    if len(p)<6:raise ValueError('Insufficient isolated peaks (need at least 6)')
    # Split BEFORE searching: check peaks never select or refine a mapping.
    held=np.arange(1,len(p)-1,3)
    cp=p[held]; train=np.delete(p,held)
    if len(cp)<2 or len(train)<4:raise ValueError('Insufficient independent peaks')
    center=float(context['center_nm'])
    grating=str(context['grating']).strip()
    match=(re.search(r',\s*(\d+)\s*\]',grating)
           or re.fullmatch(r'(\d+)\s*(?:grooves|lines)\s*/\s*mm', grating, re.IGNORECASE))
    grooves=float(match.group(1)) if match else float(grating) if grating.isdigit() else None
    if not grooves or grooves<=0:raise ValueError('Cannot determine grating density for automatic search')
    # Broad search prior for this 512 x 50 um OMA installation; not a calibration.
    nominal=nominal_nm_per_pixel(center,grooves)
    ref=np.unique([float(w) for w,_,_ in reference if abs(float(w)-center)<nominal*512+80])
    if len(ref)<6:raise ValueError('Insufficient reference lines in range')
    def nearest(values):
        idx=np.searchsorted(ref,values).clip(1,len(ref)-1)
        idx-=np.abs(values-ref[idx-1])<np.abs(values-ref[idx])
        return idx,np.abs(values-ref[idx])
    ri,rj=np.triu_indices(len(ref),1)
    seeds=[]
    for i,j in itertools.combinations(range(len(train)),2):
        if train[j]-train[i]<80:continue
        for sign in (-1,1):
            slope=sign*(ref[rj]-ref[ri])/(train[j]-train[i])
            offset=(ref[rj] if sign<0 else ref[ri])-slope*train[i]
            ok=(np.abs(slope)>nominal*SEED_SLOPE_WINDOW[0])&(np.abs(slope)<nominal*SEED_SLOPE_WINDOW[1])&(np.abs(offset+slope*256.5-center)<65)
            if np.any(ok):seeds.append(np.column_stack((slope[ok],offset[ok])))
    if not seeds:raise ValueError('No reference pattern matches the grating search range')
    hypotheses=np.concatenate(seeds)
    candidates={}
    # Vectorized chunks keep memory bounded even with a dense reference source.
    for chunk in np.array_split(hypotheses,max(1,len(hypotheses)//4000+1)):
        prediction=chunk[:,0,None]*train+chunk[:,1,None]
        ids,error=nearest(prediction)
        score=(error<=tolerance).sum(axis=1)
        for k in np.where(score>=max(4,len(train)-2))[0]:
            use=error[k]<=tolerance
            key=tuple(np.where(use,ids[k],-1))
            if key in candidates or len(np.unique(ids[k,use]))!=use.sum():continue
            coef=np.polyfit(train[use],ref[ids[k,use]],1)
            residual=np.polyval(coef,train[use])-ref[ids[k,use]]
            if np.max(np.abs(residual))<=tolerance:
                candidates[key]=(int(use.sum()),float(np.sqrt(np.mean(residual**2))),coef,use,ids[k])
    ranked=sorted(candidates.values(),key=lambda r:(-r[0],r[1]))
    if not ranked:raise ValueError('No reference pattern passes fitting tolerance')
    best=ranked[0]
    for other in ranked[1:]:
        if other[0]<best[0]-1:break
        if np.max(np.abs(np.polyval(other[2],p)-np.polyval(best[2],p)))>tolerance*2:
            raise ValueError('Reference assignment ambiguous; no calibration enabled')
    cp=cp[(cp>=train[best[3]].min())&(cp<=train[best[3]].max())]
    ids,error=nearest(np.polyval(best[2],cp))
    if len(cp)<2 or np.max(error)>tolerance:raise ValueError('Independent peaks fail validation')
    r=fit_calibration(train[best[3]],ref[best[4][best[3]]],cp,ref[ids],context,1,tolerance)
    r.update(source='Automatic Ne/Ar pattern matching; held-out peaks',raw_counts=frame['counts'],
             captured_utc=frame.get('captured_utc'),temperature_guard=frame.get('temperature_guard'),
             matching_search={'nominal_nm_per_pixel':nominal,'center_offset_bound_nm':65})
    return r


def build_broad(frames, reference, tolerance=.2, cancelled=lambda:False, progress=lambda text:None):
    anchors=[]; checks=[]; rejected=[]
    for frame in frames:
        if cancelled():raise ValueError('Calibration cancelled')
        center=float(frame['context']['center_nm']); progress('Matching Ne/Ar at %g nm' % center)
        requested = float(frame.get('requested_center_nm', round(center)))
        role = requested % 100
        if role not in (0, 50):
            continue
        try:
            record = match_frame(frame,reference,tolerance)
        except ValueError as exc:
            rejected.append({'center_nm': center, 'requested_center_nm': requested, 'reason': str(exc)})
        else:
            (anchors if role == 0 else checks).append(dict(record, requested_center_nm=requested))
    # Never discard a known failed check to manufacture a passing interval.
    record=fit_broad_calibration(anchors,checks,tolerance)
    record['automatic_report']={'rejected_centers':rejected,'captured_centers':[f['context']['center_nm'] for f in frames],
                                'matching':'independent peak and center checks; ambiguous matches rejected'}
    return record
