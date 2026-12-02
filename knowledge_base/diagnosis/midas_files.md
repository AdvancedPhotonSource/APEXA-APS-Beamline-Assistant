# MIDAS files: what reads and writes each one (for diagnosing failed runs)

Source: MIDAS checkout at commit `13b091e2`. Citations are `path:line` relative to the
MIDAS root unless prefixed `APEXA:`. Only behaviour the code shows is stated here. Where
the source did not settle a question, this file says "not determined from source".

## Which file answers which question

| Question | Look at | Note |
|---|---|---|
| Is the raw signal there? | `*.MIDAS.zip` → `exchange/data` (frames, Z, Y) | The caked `*.zarr.zip` has **no** raw frames |
| Was a dark subtracted, and which one? | `*.MIDAS.zip` → `exchange/dark` | All zeros if no dark was found, or if the GE/TIFF path already subtracted it (see §1) |
| Did the geometry straighten the rings? | caked `*.zarr.zip` → `IntegrationResult/FrameNr_N` (nRBins, nEtaBins) | Straight rings show up as constant R across the eta columns |
| What R / 2θ / η / Q does each cake bin map to? | caked `REtaMap` (5, nRBins, nEtaBins) | Index 0 is R in **pixels** (bin centre, RMin + (j+0.5)·RBinSize). Index 1 is 2θ in degrees |
| What was the 1-D result? | `<zipname minus .zip>_lineout.xy` in the result dir | 2θ in degrees (or Q), one block per frame, all in one file |
| Which pixels feed which bin? | `Map.bin` / `nMap.bin` in the result dir | Reused if they already exist. No check that they match the current geometry |
| Did calibration converge, and with what geometry? | `refined_MIDAS_params*.txt`, `<raw>.corr.csv`, APEXA `APEXA_calibration.json` | |
| FF: did peak search find spots? | `LayerNr_N/InputAll.csv` | Rejected spots are written as rows of zeros (with their SpotID kept) |
| FF: did indexing find grains? | `LayerNr_N/Output/IndexBest.bin`, column 14 (nMatches) | The file is pre-sized and zero-filled, so its size proves nothing |
| FF: final grains? | `LayerNr_N/Grains.csv` | 9 `%` header lines, then one row per grain |

**Zarr key syntax:** entry names inside every MIDAS zip have **no leading slash** (for
example `exchange/data/0.0.0`, `analysis/process/analysis_parameters/SkipFrame/0`). The C
readers find them by substring match on the zip entry name
(`FF_HEDM/src/IntegratorZarrOMP.c:1088,1192`). `zarr` 2.18.7 also accepts
`'/exchange/data'`, but `zipfile.namelist()` and `unzip -l` will not match it. Write keys
without the slash.

---

## 1. `<input>.analysis.MIDAS.zip` — converted INPUT (raw frames + parameters)

- **Writer:** `utils/ffGenerateZipRefactor.py`. The name is built at `:930-936`:
  `<resultFolder>/<dataFN basename>.analysis.MIDAS.zip`. If no `-dataFN` was given, or
  `LayerNr>1`, the name is `<FileStem>_<fNr zero-padded>.MIDAS.zip` instead. The last
  stdout line is `OutputZipName <path>` (`:991`), which `integrator.py` parses
  (`FF_HEDM/workflows/integrator.py:345-349`). An existing file is moved to `.old` (`:939`).
- **Called by:** `integrator.py` `generate_zip` (`:293-358`); FF `ff_MIDAS.py`
  `generateZip` (`FF_HEDM/workflows/ff_MIDAS.py:459`, which writes into `LayerNr_N/`).
  With `-convertFiles 0`, integrator.py looks for an existing
  `<result_dir>/<name>.analysis.MIDAS.zip` (`integrator.py:976-978,1483-1485`).
- **Role:** INTERMEDIATE. This is the **input** to IntegratorZarrOMP, DetectorMapper and
  PeaksFitting.
- **Layout** (zarr v2 in a ZipStore; Blosc zstd, clevel 1, bitshuffle, `:29`):
  - `exchange/data` (nFrames, NrPixelsZ, NrPixelsY), chunks `(1, Z, Y)`, so there is one
    zip entry per frame, `exchange/data/<f>.0.0` (`:471`, `:715`). The dtype comes from the
    source HDF5 (`:395`). For GE/TIFF/CBF it is uint32 if `PixelValue==4`, else uint16
    (GE default 2) (`:609`).
  - `exchange/dark`, `exchange/bright` (nDark, Z, Y). `bright` is a **copy of dark**, not a
    flat field (`:519-520`, `:757-758`).
  - `exchange/mask` (1, Z, Y), only when `MaskFN` is in the params (`:970-976`).
  - `measurement/process/scan_parameters/{start,step,datatype}`.
    `start = OmegaStart − SkipFrame·OmegaStep` (`:311-315`). `datatype` is a byte string,
    e.g. `uint16` (`:980`).
  - `analysis/process/analysis_parameters/<Key>`: every parameter-file key, typed by the
    FORCE_* sets (`:193-309`). Renames: `OmegaStep→step`, `px→PixelSize`,
    `LatticeConstant→LatticeParameter` (`:225-227`).
  - For HDF5 input, every other top-level HDF5 group or dataset is copied verbatim, except
    `instrument/measurement/exchange/analysis` and arrays over 256 MiB (`:445-463`).
- **Dark handling (most common silent issue):**
  - *HDF5 input:* the dark is read from `-darkFN` at `darkLoc` (then at the dataset's
    basename), else from `darkLoc` inside the data file. If neither is found it prints
    "No dark data found. Using temporary zeros" and writes **zeros (10, Z, Y)** as
    `exchange/dark` (`:484-509`). The data is written raw, not dark-subtracted, unless
    `preProcThresh != -1` (`:549`).
  - *GE/TIFF/CBF input:* if a dark file exists, or `preProcThresh != -1`, the data is
    **dark-subtracted at conversion time** (clipped at 0, and pixels below
    dark_mean + thresh are set to 0, `:112-122`). `exchange/dark` is then written as
    **zeros** (`:746-749`). With no dark file, the dark is also zeros (`:754-755`). So an
    all-zero `exchange/dark` does not by itself tell you whether a dark was applied.
- **SkipFrame:**
  - The converter drops the first `SkipFrame` frames only from files 2 onwards of a
    multi-file scan. **File 1 is written complete** (`:468`, `:529`, `:711`, `:789`).
  - The consumers drop the first `SkipFrame` frames of `exchange/data` *and* of
    `exchange/dark` (IntegratorZarrOMP `:1329-1331,1416`; PeaksFitting
    `FF_HEDM/src/PeaksFittingOMPZarrRefactor.c:2486-2489`).
  - For GE, if `HeadSize > 8192` and SkipFrame is 0, SkipFrame is derived as
    `(HeadSize−8192)/(bytesPerPx·Y·Z)` (`:893-905`).

## 2. IntegratorZarrOMP outputs (`FF_HEDM/src/IntegratorZarrOMP.c`)

- **Invocation:** `IntegratorZarrOMP <zip> <nCPUs> [PeakParamsFN]`, run by integrator.py
  with `cwd=result_dir` (`integrator.py:877-887`). All geometry and binning is read from
  the zip's `analysis_parameters` (`:933-1070`), not from the text param file.
- **Defaults when a key is missing:**
  - `Wavelength` falls back silently to **0.172978 Å** (`:651`). This affects `REtaMap`
    Q and `InstrumentParameters/Lam`.
  - Other defaults: `Normalize=1` (`:634`), `OmegaSumFrames=1` (`:1269`),
    `SaveIndividualFrames=1` (`:649`).
- **Dark:** `AverageDark` is the mean of `exchange/dark` frames `[SkipFrame, nDarks)`
  (`:1416-1453`). It starts as calloc zeros (`:1372`), so a missing dark, or
  `nDarks ≤ SkipFrame`, gives a **zero dark with no warning**. A dark chunk that fails to
  decompress is zeroed (`:1444-1446`). Each frame is `Image = raw − AverageDark` (`:1667`).
- **Frames:** `nFrames = shape[0] − SkipFrame`. Output frame `i=0` is raw zip frame
  `SkipFrame` (`:1329-1331`). Omega is `omeStart + i·omeStep`, after
  `omeStart += SkipFrame·omeStep` (`:1402,1621-1624`).
- **Bins:**
  - `nRBins = ceil((RMax−RMin)/RBinSize)` and `nEtaBins = ceil((EtaMax−EtaMin)/EtaBinSize)`
    (`:1469-1471`).
  - R bin edges are `RMin + j·RBinSize`, in **pixels** (`FF_HEDM/src/ImageUtils.c:113-116`).
  - Q-mode (QBinSize, QMin, QMax and Lam all > 0): the R edges are computed from uniform
    Q steps, but stay in pixels (`:1478-1490`).
- **Intensity per bin:**
  - Each bin is the bilinear-interpolated sum over its Map.bin pixels × `frac`. With
    `Normalize==1` the sum is divided by the summed `areaWeight` (`:1710-1750`).
  - Bins flagged in `maskMap.bin` are set to **NaN** (`:1766-1767`).
  - `Map.bin` stores raw (untransformed) pixel coordinates, so ImTransOpt is applied in the
    mapper, not to the image (`:1450`).

### 2a. `<result>/<zip basename>.caked.hdf` — INTERMEDIATE (HDF5)
- Created at frame 0 as `<ResultFolder from zarr>/<zip name>.caked.hdf` (`:1676`); integrator.py
  expects exactly `f"{zip_file}.caked.hdf"` (`integrator.py:891`). Kept after conversion; same keys as 2b.

### 2b. Caked `*.zarr.zip` — OUTPUT (HDF5 → zarr, then enriched)
- **Name** (`integrator.py:360-377`): `-outName X` → `X.zarr.zip`; default `-shortNames 1`
  (`:1209`) → `short_pipeline_stem(hdf) + ".zarr.zip"`, stripping trailing `.zarr .zip .midas
  .analysis .caked .hdf5 .hdf .h5 .tiff .tif` (`:158-182`); `-shortNames 0` → legacy
  `<input>.analysis.MIDAS.zip.caked.hdf.zarr.zip`.
  - **Trap:** `LaB6_000005.ge5` → input zip `LaB6_000005.ge5.analysis.MIDAS.zip` → output
    `LaB6_000005.ge5.zarr.zip`. The short name *looks like* "the converted input", but it
    is the integrator's caked **output**. Raw frames are in the `.analysis.MIDAS.zip`.
  - An existing output is moved to `.old` (`:399-404`).
- **Conversion:** fsspec + `Hdf5ToZarr(...).translate()` into a ZipStore (`:409-413`).
  Whether the HDF5 attributes (Header/Units/omega) survive as zarr attrs is not determined
  from MIDAS source.
- **Keys written by the C code** (all float64; written with H5LT double):

| key | shape | meaning (source) |
|---|---|---|
| `REtaMap` | (5, nRBins, nEtaBins) | [0] R bin centre in px, [1] 2θ° = atan(R·px/Lsd), [2] η bin centre°, [3] summed areaWeight of the bin (frame 0), [4] Q Å⁻¹. Attrs: Header `Radius,2Theta,Eta,BinArea,Q`, Units `Pixels,Degrees,Degrees,Pixels,InvAngstrom` (`:1755-1762,2073-2082`) |
| `IntegrationResult/FrameNr_<i>` | (nRBins, nEtaBins) | cake of post-skip frame i. Attr `omega`. Only if `SaveIndividualFrames==1` (`:2086-2092`) |
| `OmegaSumFrame/LastFrameNumber_<i>` | (nRBins, nEtaBins) | sum of cakes over each `OmegaSumFrames` block ending at post-skip frame i. Attrs `Number Of Frames Summed`, `FirstOme`, `LastOme`, `Temperature`, `Pressure`, `I`, `I0` (`:2093-2131`) |
| `Omegas` | (nFrames,) | degrees. Only if scan `start` is present (`:2134-2138`), which the converter always writes |
| `SumFrames` | (nRBins, nEtaBins) | only if `SumImages==1` (`:2139-2150`) |
| `InstrumentParameters/{Polariz,Lam,SH_L,U,V,W,X,Y,Z,Distance}` | (1,) | `Distance` = Lsd as read (µm, the MIDAS param unit). U…Z are GSAS-II profile defaults unless set (`:2152-2168`) |

  The axis order is **(R, η)**: rows are R bins and columns are η bins; e.g.
  (6022, 72) = 6022 R bins × 72 η bins.
- **Added by integrator.py** (`_enrich_zarr_with_metadata`, `:682-781`):
  - `measurement/process/scan_parameters/*` (without datatype/start/step).
  - Every other top-level group of the **input** zip, e.g. `NDArray`, `misc`, `instrument`.
    Excluded are `exchange`, `analysis`, `processed`, `measurement` and the
    integrator-owned keys (`:741-745`). Arrays with first dim = nFrames are averaged in
    OmegaSumFrames chunks.
  - Root attrs `midas_version`, `midas_git_commit` (`utils/version.py:64-74`).
  - `processed/bright/{r_vals,eta_vals,lineout,cake}` if a bright file was given
    (`:662-680`).
  - Because `exchange` is excluded on purpose (`:733-737`), **the caked zarr never has
    `exchange/data`**. Its absence is expected and does not mean the file is unreadable.

### 2c. `<prefix>_lineout.xy` / `<prefix>_lineout.bin` — OUTPUT (written to the cwd = result dir)
- `prefix` = basename of the zip with its **last** extension removed (`:1503-1511`), e.g.
  `X.ge5.analysis.MIDAS_lineout.xy`.
- `.xy`: header `# 2theta_deg  intensity` (or `# Q_invA  intensity`), then 2θ° =
  atan(Rcentre·px/Lsd) and intensity per R bin (`:1520-1528,1849-1861`). **One block per
  frame is appended to the same file; the header is written once.** NaN bins are skipped.
- Intensity is the **mean over η of the bins that are non-zero and non-NaN** (`:1830-1843`);
  a bin that is exactly 0 counts as "no data".
- `.bin`: nRBins float64 values per frame, appended, with no header (`:1844-1847`).
- Peak fitting (optional): `<prefix>_caked_peaks.h5` (`:2178-2192`).

## 3. `Map.bin`, `nMap.bin`, `maskMap.bin` — INTERMEDIATE (pixel → bin map)
- **Writer:** `FF_HEDM/src/DetectorMapper.c:836-878`. Written to `resultFolder` (or the
  cwd), with a parameter header (`map_header_compute`: Lsd, BC, tilts, p0-p6, RhoD,
  R/Eta bins, NrPixels, TransOpt, qMode, λ).
- **Map.bin entries:** `struct MapPixelData {float y, z; double frac; float deltaR,
  areaWeight}` (`FF_HEDM/src/MapperCore.h:19-25`). `nMap.bin` holds (count, offset) int
  pairs per (R, η) bin. `maskMap.bin` holds int flags per bin.
- **Reuse trap:** integrator.py runs DetectorMapper **only if Map.bin or nMap.bin is
  missing** (`integrator.py:1489-1509`), even with `-mapDetector 1`; `check_map_header` only
  checks a header exists (`utils/map_header.py:112-125`). IntegratorZarrOMP prints the header
  but no comparison to current parameters was found (`IntegratorZarrOMP.c:111-121`). A
  Map.bin from an earlier geometry is silently reused — compare its printed header.

## 4. Calibration files
- `refined_MIDAS_params_<stem>.txt`: written by `utils/AutoCalibrateZarr.py:4080-4084`
  (or the `--output` name). It holds the final Lsd, BC, tx/ty/tz, p0-p3, RhoD, Wavelength,
  px, SpaceGroup, LatticeConstant and more. This is an OUTPUT, and it feeds integration.
- `refined_MIDAS_params_v2.txt`: written by APEXA, not MIDAS
  (`APEXA: midas_comprehensive_server.py:7208-7212`). The v2 `paramstest_v2.txt`
  (`APEXA: _calibrate_runner.py:742`) is merged back onto the full template, because
  upstream drops `MaskFile`, `RMin/RMax`, `RBinSize` and others.
- `<rawFN>.corr.csv`: written to the cwd by `FF_HEDM/src/CalibrantIntegratorOMP.c:1771-1801`.
  - Line 1 is a header row, line 2 the fitted values: `Lsd,ybcFit,zbcFit,ty,tz,p0..p3,
    MeanStrain,StdStrain,tx,p4..p14,Wavelength,Parallax`. Strain is stored as a fraction;
    the stdout copy is ×1e6 µε.
  - Then a `%Eta Strain RadFit …` per-bin table (16+ columns). Strain is signed
    `1 − R_fit/R_ideal`.

## 5. FF-HEDM layer directory `LayerNr_<N>/` (`ff_MIDAS.py:921-981`)
The directory is named `LayerNr_<N>/`, or `analysis_<stem>` when a single input file is
given (`:961-970`). The workflow creates `midas_log/`, `Output/` and `Temp/`. The stages
below run in order; each consumes the previous stage's files.

| file | writer (stage) | role | layout / key fact |
|---|---|---|---|
| `*.MIDAS.zip` | ffGenerateZipRefactor (`ff_MIDAS.py:1027`) | INTERMEDIATE | §1 |
| `hkls.csv` | GetHKLListZarr / `midas_hkls` (`:1067-1071`) | INTERMEDIATE | theoretical rings |
| `Temp/AllPeaks_PS.bin`, `AllPeaks_PX.bin` | PeaksFittingOMPZarrRefactor (`:603`; out folder `PeaksFittingOMPZarrRefactor.c:2666`) | INTERMEDIATE | header int32 nFrames, int32 nPeaks[f], int64 offset[f]; then N_PEAK_COLS doubles per peak (`PeaksFittingConsolidatedIO.h:4-12`). Replaces the old per-frame `_PS.csv` files |
| `Result_StartNr_<s>_EndNr_<e>.csv`, `MergeMap.csv` | MergeOverlappingPeaksAllZarr (`:1188-1191`; `.c:626,680`) | INTERMEDIATE | merged peaks |
| `Radius_StartNr_<s>_EndNr_<e>.csv` | CalcRadiusAllZarr (`:1205-1208`; `.c:329`) | INTERMEDIATE | per-spot ring radius |
| `InputAll.csv`, `InputAllNoHeader.csv`, `InputAllExtraInfoFittingAll.csv`, `SpotsToIndex.csv`, `paramstest.txt` | FitSetupParamsAllZarr (`:1222-1225`; `.c:1509-1620`) | INTERMEDIATE | see below |
| `Spots.bin`, `ExtraInfo.bin`, `Data.bin`, `nData.bin` | SaveBinData (`:1280-1283`) | INTERMEDIATE | see below |
| `Output/IndexBest.bin`, `Output/IndexBestFull.bin` | IndexerOMP (`:696-703`; `.c:2263-2281`) | INTERMEDIATE | see below |
| `Results/…`, `FitBest.bin`, `OrientPosFit.bin`, `Key.bin` | FitPosOrStrainsOMP (`:813-824`) | INTERMEDIATE | per-grain refinement. Layout not extracted here |
| `Grains.csv`, `SpotMatrix.csv` | ProcessGrains (`:1340-1346`; `.c:1096-1123`) | OUTPUT | see below |

- **InputAll.csv** (`FitSetupParamsAllZarr.c:1533-1574`):
  - Header `%YLab ZLab Omega GrainRadius SpotID RingNumber Eta Ttheta`, 8 columns.
  - Spots that fail the filters are written as `0 0 0 0 <SpotID> 0 0 0`. Zero rows are
    rejections, not corruption. If *every* row is zero, every spot was rejected.
  - `InputAllExtraInfoFittingAll.csv` adds 10 more columns: OmegaIni, YOrig, ZOrig
    (with and without detector correction), IntegratedIntensity, RawSumIntensity,
    maskTouched, FitRMSE.
- **SpotsToIndex.csv:** one SpotID per line, with no header (`:1524-1528`). These are the
  indexing seeds. An empty file means nothing gets indexed.
- **Spots.bin / ExtraInfo.bin** (`SaveBinData.c:196-202`): 9 and 16 float64 values per
  spot respectively.
- **Data.bin / nData.bin** (`SaveBinData.c:238-322`): `nData.bin` holds int32
  (count, offset) pairs per (ring, η-bin, ω-bin). `Data.bin` holds int32 row indices into
  `Spots.bin`.
- **IndexBest.bin** (`IndexerOMP.c:1613-1629`):
  - 15 float64 values per SpotsToIndex row: [0] mean internal angle, [1-9] orientation
    matrix (row-major), [10-12] position, [13] nTheoretical spots, [14] nMatches
    (`:1906-1916,2059-2066`).
  - The file is **ftruncate-pre-sized and zero-filled** at block 0 (`:2276-2281`). A seed
    with no accepted solution returns before writing (`:1969-1974`), so its slot stays all
    zeros. Count rows with column 14 > 0; the file size tells you nothing.
  - `IndexBestFull.bin` holds MAX_N_HKLS (5000) × 2 float64 values per row (`:60,1633-1646`).
- **Grains.csv** (`ProcessGrains.c:1106-1123`): 9 `%` header lines (NumGrains, BeamCenter,
  BeamThickness, GlobalPosition, NumPhases, PhaseInfo, SpaceGroup, Lattice Parameter,
  column header).
  - The columns are tab-separated: `GrainID O11..O33 X Y Z a b c alpha beta gamma
    DiffPos DiffOme DiffAngle GrainRadius Confidence eFab11..33 eKen11..33
    RMSErrorStrain PhaseNr Eul0 Eul1 Eul2`.
  - `%NumGrains 0` with no data rows means the run produced no grains.
- The pip `midas_pipeline` uses the same `LayerNr_<N>/` and `Grains.csv` names
  (`packages/midas_pipeline/midas_pipeline/config.py:868`, `results.py:254`). Its
  per-stage writers were not audited here.

## 6. APEXA manifests (APEXA repo; the single source to cite for "what ran")

| file | writer | contents |
|---|---|---|
| `APEXA_calibration.json` | `APEXA: midas_comprehensive_server.py:6000-6031` | the whole tool payload for every terminal state (success, error, timeout) + `written_at`, `elapsed_s` |
| `APEXA_integration.json` | `APEXA: midas_comprehensive_server.py:4680-4697` | `status`, `input_image`, `calibration_file`, `result_folder`, `lineout_xy`, `lineout_data_rows`, `zarr_zip` (the **caked output**, newest `*.zarr.zip`, `:4636`), `native_fallback_reason` |
| `APEXA_integration_series.json` | `APEXA: midas_comprehensive_server.py:5490-5523` | `output_root`, `grid`, `xye_dir`, `fxye_dir`, per-file `results`, `postcondition` verdicts |

`APEXA: apexa_lib.py:200-210` `read_manifest` accepts the JSON file or its directory.
The native (PyTorch) integrate path writes `<image name>.caked.hdf.zarr.zip` with the same
top-level keys, but **`InstrumentParameters/Distance` is in mm** (Lsd/1000), and
`Polariz`/U-Z are fixed placeholders. The lineout is written as
`<image name>.analysis.MIDAS_lineout.xy` (`APEXA: apexa_midas_native.py:486-531,734-736`).
This differs from the C path, where `Distance` is Lsd as read.

## Not determined from source
- Whether HDF5 attrs on caked datasets (Header/Units/omega) survive `Hdf5ToZarr` into the zarr.zip.
- Whether zarr v3 (vs 2.18.7, tested) accepts a leading `/` on keys.
- Column meanings of `Spots.bin` (9) / `ExtraInfo.bin` (16), `N_PEAK_COLS` order in
  `AllPeaks_PS.bin`, and `FitBest.bin`/`OrientPosFit.bin`/`Key.bin` layouts (not extracted).
- Where a top-level `NDArray` group originates before the input zip (integrator.py only forwards it).
