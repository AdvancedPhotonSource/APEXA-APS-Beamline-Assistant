# BCDI — what a reconstruction can and cannot determine

## Fixed (by the instrument)
- Energy, detector, pixel size (Lambda/ASI 55 µm, BSE 7.8 µm in cohere's tables).
- Detector position (20-ID: DetX/DetY/DetZ; 1-ID: vff_r/vff_eta/detdist).
- Rocking axis and step (20-ID samRy from the h5; 1-ID aero from the spec file).

## Configured (by the run)
- ROI and binning (config_prep), intensity threshold (config_data).
- Algorithm sequence, shrink-wrap, GA generations, seeds (config_rec).
- Multi-peak weighting and adaptive thresholds (config_mp).

## Intrinsic (properties of the crystal)
- Shape and density of one grain; the displacement field projected on each
  measured g. A single reflection gives one displacement component; the full
  strain tensor needs at least three non-coplanar reflections (multi-peak).

## Derived
- Strain (from the displacement gradient), lattice rotation, facets.
- Real-space voxel size: from wavelength, detector distance, pixel size and array
  size. A wrong detector distance rescales every length and strain without error.

## Cannot determine
- An absolute phase offset or a rigid translation (both are degenerate).
- Which of object and twin is right from the error alone: the twin has the same
  error. Use the support shape against the FF grain, or a second reflection.
- Anything outside the measured rocking range.
