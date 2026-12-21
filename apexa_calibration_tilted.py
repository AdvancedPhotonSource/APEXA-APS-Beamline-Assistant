"""Typed adapter for MIDAS's single-panel, ring-gated calibration workflow.

Executed only inside the owned calibration worker. No benchmark references or
acquisition-specific constants enter this adapter.
"""
from pathlib import Path
import json
import math


def template_calibrant(v1):
    """Carry the actual lattice into seeding, fitting and the gate.

    A custom name prevents upstream from replacing explicitly supplied lattice
    values with its registered material defaults during parameter construction.
    """
    values = [float(x) for x in v1.LatticeConstant]
    if len(values) != 6 or not all(math.isfinite(x) and x > 0 for x in values):
        raise ValueError('Template requires six positive finite lattice parameters')
    return dict(zip(('a', 'b', 'c', 'alpha', 'beta', 'gamma'), values),
                sg=int(v1.SpaceGroup), name='APEXA_template_phase')


def validate_request(args, v1):
    if (args.panel_ny or args.panel_nz or len(args.calibrant) > 1
            or len(getattr(v1, 'Phases', None) or []) > 1):
        raise ValueError('The tilted pipeline requires one panel and one calibrant phase')
    if not math.isclose(float(v1.pxY), float(v1.pxZ), rel_tol=1e-12):
        raise ValueError('The tilted pipeline currently requires square detector pixels')
    if args.refine_distortion != 'full' or args.tol_tilts_deg or args.lsd_tol_um:
        raise ValueError('The tilted pipeline uses MIDAS built-in refinement settings; '
                         'use four-stage for explicit distortion or parameter-bound overrides')
    if args.device not in ('', 'cpu'):
        raise ValueError('This MIDAS tilted pipeline executes on CPU; request device=cpu')
    if args.ignore_gate:
        raise ValueError('The tilted pipeline retains the ring gate verdict; it cannot be bypassed')


#: A seed this good is a measurement of the distance, not a guess: enough rings,
#: each fitted to a fraction of a pixel.
STRONG_SEED_MIN_RINGS = 5
STRONG_SEED_MAX_RMS_PX = 0.5
#: Beyond this relative disagreement a hint is not "the same distance, roughly".
#: (mpe_dec26, 1-ID-C: the 1100 mm stage position against a 989 mm seed (11%)
#: drove the fit into a false basin at 1166 mm; the true distance was ~1005 mm.)
HINT_SEED_MAX_REL = 0.05


def choose_initial_lsd(hint_um, seed, *, trust_seed=False):
    """(lsd_um to pass upstream or None for the seed, reason or None).

    Upstream replaces the data-derived seed distance by any hint, unconditionally.
    A hint is often a stage position or a remembered number, while a seed that
    fits several rings to a fraction of a pixel measures the distance (up to the
    wavelength). When the two disagree by more than HINT_SEED_MAX_REL, the strong
    seed is used and the hint is reported as ignored, with both numbers."""
    if not hint_um or hint_um <= 0:
        return None, None
    if trust_seed:
        return None, 'caller requested trust_seed_lsd; the hint was not tested'
    if seed is None:
        return float(hint_um), None
    n = int(getattr(seed, 'n', 0) or 0)
    rms = float(getattr(seed, 'rms', float('inf')) or float('inf'))
    s_lsd = float(getattr(seed, 'Lsd_um', 0) or 0)
    if not (s_lsd > 0 and n >= STRONG_SEED_MIN_RINGS and rms <= STRONG_SEED_MAX_RMS_PX):
        return float(hint_um), None
    rel = abs(s_lsd - hint_um) / hint_um
    if rel <= HINT_SEED_MAX_REL:
        return float(hint_um), None
    return None, (f'the hint {hint_um / 1e3:.1f} mm disagrees by {100 * rel:.0f}% with the seed '
                  f'{s_lsd / 1e3:.1f} mm, which fits {n} rings at {rms:.2f} px RMS: the seed was '
                  'used (a hint is often a stage position, not the sample-detector distance; '
                  'if the seed is wrong, check the wavelength, since ring radii scale with '
                  'distance x wavelength)')


def _quick_seed(prepared, v1, cal, bad_mask):
    """The same seeder upstream runs first (~20 s), to judge the hint before the fit."""
    try:
        import numpy as np
        from midas_calibrate_v2.seed.auto_seed import make_seed
        img = np.where(bad_mask, 0, prepared) if bad_mask is not None else prepared
        return make_seed(img, wavelength_A=float(v1.Wavelength), px_um=float(v1.pxY),
                         calibrant=cal, use_diplib=False)
    except Exception:
        return None


def execute(args, v1, img, bad_mask, dark, *, caps, notes, scope, frame_selection,
            calibrate=None, seeder=None):
    import numpy as np
    validate_request(args, v1)
    if calibrate is None:
        from midas_calibrate_v2.pipelines.tilted import calibrate_tilted
        calibrate = calibrate_tilted
    cal = template_calibrant(v1)
    if dark is not None and (dark.shape != img.shape or not np.isfinite(dark).all()):
        raise ValueError('The dark must be finite and have the selected image shape')
    prepared = img if dark is None else img-dark
    hint = float(args.expected_lsd_um) if args.expected_lsd_um > 0 else 0.0
    pre_seed = None
    if hint and not args.trust_seed_lsd:
        pre_seed = (seeder or _quick_seed)(prepared, v1, cal, bad_mask)
    lsd_pass, hint_ignored = choose_initial_lsd(hint, pre_seed, trust_seed=args.trust_seed_lsd)
    result = calibrate(prepared, wavelength_A=float(v1.Wavelength), px_um=float(v1.pxY),
                       calibrant=cal, mask=bad_mask, nominal_tilt_deg=None,
                       lsd_um=lsd_pass, polish=True, fallback_pv=True, verbose=True)
    out = Path(args.output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    record = result.to_dict()
    (out/'solver_result.json').write_text(json.dumps(record, indent=2, allow_nan=False)+'\n')
    (out/'candidate_geometry.json').write_text(json.dumps(result.geometry, indent=2, allow_nan=False)+'\n')
    if result.verdict not in ('PASS', 'WARN', 'FAIL'):
        raise ValueError(f'Unknown MIDAS ring verdict: {result.verdict!r}')
    if any(not np.isfinite(float(v)) for v in result.geometry.values()):
        raise ValueError('MIDAS returned nonfinite candidate geometry')
    paramstest = None
    if result.verdict != 'FAIL':
        paramstest = str(out/'paramstest_v2.txt')
        result.write_paramstest(paramstest)
    mask_path = str(out/'calibration_mask.tif')
    result.write_mask(mask_path)
    gate = dict(record['gate'], kind='ring_position', passed=result.verdict == 'PASS',
                scope='image residuals and coverage; not independent absolute geometry truth')
    payload = {
        'status': {'PASS': 'success', 'WARN': 'warning', 'FAIL': 'error'}[result.verdict],
        'scientific_status': {'PASS': 'accepted', 'WARN': 'provisional', 'FAIL': 'rejected'}[result.verdict],
        'engine': f"canonical-v2:tilted ({caps['midas_calibrate_v2']})",
        'recipe': 'MIDAS single-panel calibrate_tilted; unchanged upstream ring-position gate',
        'capabilities': caps, 'image': str(Path(args.image).resolve()),
        'dark': (str(Path(args.dark).resolve()) if args.dark else
                 (f"{Path(args.image).resolve()}:{args.dark_loc}"
                  if getattr(args, 'dark_loc', '') else None)),
        'dark_location': getattr(args, 'dark_loc', '') or None,
        'template': str(Path(args.template).resolve()), 'output_dir': str(out),
        'paramstest_file': paramstest, 'solver_result': str(out/'solver_result.json'),
        'candidate_geometry': str(out/'candidate_geometry.json'),
        'mask_file': mask_path, 'mask_coordinates': 'MIDAS oriented image coordinates',
        'im_trans_applied': frame_selection['im_trans_applied'], 'frame_selection': frame_selection,
        'phase_provenance': {'fit_phase_source': 'template', 'effective_calibrant': cal,
                             'effective_wavelength_A': float(v1.Wavelength),
                             'effective_px_um': float(v1.pxY)},
        'lsd': {'hint_um': hint or None,
                'hint_used': lsd_pass is not None,
                'hint_ignored_reason': hint_ignored,
                'effective_initial_um': (lsd_pass if lsd_pass is not None
                                         else record.get('seed', {}).get('Lsd_um')),
                'seed_um': record.get('seed', {}).get('Lsd_um'),
                'fitted_um': result.geometry.get('Lsd')},
        'seed': record.get('seed', {}), 'gate': gate, 'scope_gate': scope,
        'notes': list(notes)+list(record.get('notes', [])), 'nothing_was_run': False,
    }
    if hint_ignored:
        payload['notes'].append(hint_ignored)
    if result.verdict != 'PASS':
        payload['error'] = f"MIDAS ring-position gate returned {result.verdict}; retain this decision"
        # The lever for THIS failure: a hint that overrode a seed far from it.
        s = record.get('seed', {}) or {}
        s_lsd = float(s.get('Lsd_um') or 0)
        if lsd_pass is not None and s_lsd > 0 and abs(s_lsd - lsd_pass) / lsd_pass > HINT_SEED_MAX_REL:
            payload['next_step'] = (
                f"the fit started from the hint {lsd_pass / 1e3:.1f} mm, but the seeder measured "
                f"{s_lsd / 1e3:.1f} mm ({100 * abs(s_lsd - lsd_pass) / lsd_pass:.0f}% apart): rerun "
                "with trust_seed_lsd=True, or with the true sample-detector distance as the hint "
                "(a stage position is not it)")
    return payload
