# Changelog

<!-- version list -->

## v0.5.0 (2026-12-15)

### Bug Fixes

- Oe-status labels measure_sense as the active function's; field texts
  ([`6752b92`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/6752b920a3e87cfd8f19b7ba87a4ac362b41450b))

- Review of instrument status (brief 24)
  ([`531eded`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/531eded14537f9d9f0d5230c2c3cafd3d6a43664))

### Build System

- **deps**: Require keithley2460-ophyd 0.4 (instrument status)
  ([`a207ddb`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/a207ddbc0253d0b76401a84dbdb3e66147f54dd2))

### Features

- Instrument baseline in every run, status via count, oe-status
  ([`b92744c`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/b92744cfdc65764d21f79e62d0851a7cc8b647fc))


## v0.4.0 (2026-12-04)

### Build System

- Require keithley2460-ophyd 0.3 (LOAD line, trigger-gated steps)
  ([`50c8158`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/50c8158902046032929f01ec916037c931341292))

### Documentation

- DB-9 pins in the wiring table (START is pin 8)
  ([`ae64d4c`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/ae64d4c57f2cd26c26b243222a3bba9c3ef2fcab))

### Features

- One START trigger per pulse, START edge in the session
  ([`4d514e7`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/4d514e737e1f4aeaea638fedfa39816b7b954681))


## v0.3.0 (2026-11-26)

### Features

- A launcher for the event-timeline dashboard of a session's local Tiled
  ([`088dc91`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/088dc91eb46895844cf8e99a26d6bae963e7040c))


## v0.2.1 (2026-11-23)

### Bug Fixes

- **builders**: Limit CV holds to the current of their CC step
  ([`918ce76`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/918ce76fb82ebd77f8d7e6e6a411a75b61458cef))

- **queueserver**: Validation flags a CV hold that ends at once
  ([`00be539`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/00be5399bd8c406a6920435353158b31a28daf48))

### Build System

- **deps**: Require keithley2460-ophyd 0.2.0 (CV hold current limit)
  ([`9672359`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/96723598fe3fa76b6fa12c0cdeb74c9c4172a6cc))


## v0.2.0 (2026-11-17)

### Bug Fixes

- **tiled**: Apply the review of the Tiled store
  ([`ca8c6c1`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/ca8c6c17af5e8b9072bdf989db73a79d5d0aec0d))

### Continuous Integration

- Say what GitHub does with checks of a workflow-token PR
  ([`90bd2d7`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/90bd2d730bef49a84f6ca156a47adb35353bab9f))

- Start CI on the release branch for the release PR
  ([`66ec031`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/66ec03128c2c61474192830c26ecd626b7d26c9d))

### Features

- **session**: Name the set-up in every run's start document
  ([`49fe036`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/49fe036e9b40808566d0ab1daac1af4f3f8df16e))

- **tiled**: Rows reach the store within flush_s; SQLite tables for parallel readers
  ([`0cad81d`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/0cad81d9d0ea5cfbdd1f9f7181dcd3e70b7ed5d8))

### Testing

- **queueserver**: Pause the abort test only once the run has opened
  ([`b9f9bd6`](https://github.com/BAMresearch/electrochemistry_bluesky/commit/b9f9bd6a2eb90f6a1b572624092fa41e3afeb6ea))


## v0.1.0 (2026-11-16)

- Initial Release

Initial public release, extracted from an internal development repository and
built on `keithley2460-ophyd`:

- Protocol builders, Excel run sheets (`oe-template`, `oe-validate`) and the
  `RunRequest` that carries sample ID, notes and the run-sheet row.
- `run_sequence` plan, QueueServer startup and permissions (`oe-enqueue`,
  `oe-archive-retained`), HDF5 run files (v2 layout; v1 still readable),
  live plot, viewer, `oe-recover-run`, notebooks (`oe-new-run`, `oe-new-viewer`).
- Synthetic-cell simulator and `SimulatedSequenceBackend`.
- Optional Tiled store (`tiled` extra, session `[tiled]` table): a local
  persistent store in `data_dir/tiled` or an existing server; `oe-tiled`.
- Run-sheet directions are `charge` and `discharge`; a session's optional
  `[directions]` table adds a lab's own words for them (e.g. `sodiation`).
