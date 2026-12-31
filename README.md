# lab-commons

Project-agnostic shared infrastructure for the consumer-a / consumer-c / consumer-b
family of labs. Extracted because the same utils layer had drifted into **six
near-identical, silently-diverging copies** across those repos (see
`finding-shared-lab-infra-extraction.md` in consumer-a's memory).

## The two-tier rule

**Tier 1 ? project-agnostic infrastructure.** No single lab's solver, winding,
optimizer, or vendor vocabulary belongs here. Generic ownership does not imply
an eager package facade or a mandatory installation dependency.

**Tier 2 ? shared-domain vocabulary.** The plotting vocabulary is NumPy data, with
separate renderer adapters. A product's domain terms are its own; a value carries its unit
and crosses once at `lab_commons.quantity`.

The package root imports nothing. Use the defining module, such as
`from lab_commons.log import get_logger`, rather than root symbol re-exports.
The base installation is the standard library alone. Select capabilities explicitly:

| Extra | Modules | Additional dependencies |
|---|---|---|
| none | `html` report identities and document delivery | Standard library only |
| `units` | `units`, `em` | NumPy, Pint, Pydantic |
| `paths` | `paths` | platformdirs |
| `io` | `file_io` | tomlkit |
| `structured` | `structured` | structlog, colorama on Windows |
| `viz` | the plotting vocabulary (`viz`) | NumPy |
| `viz-mpl` | the matplotlib renderer adapter, beside `viz` | matplotlib |

## What's here (v1)

- `lab_commons.log` — a named, `propagate=False` stdlib logger factory plus
  `log` / `log_decorator` / `timer` free-function helpers.
- `lab_commons.paths` — app-agnostic path resolution and per-run output directories.
  Home-root precedence per app: `<APP>_HOME` env -> auto-detected source checkout ->
  platformdirs. Everything is parameterized by `app_name`; nothing is hardcoded to any
  one project.
- `lab_commons.structured` — structlog/JSON structured output layered on the SAME named
  logger `log.py` produces (purely additive, v1 stays unchanged), secret redaction by
  field-KEY pattern (license keys / tokens / fingerprints / secrets / passwords are
  hashed, never logged in the clear), and a two-phase `bootstrap()` -> `bind_run_dir()`
  transport (console-only before the run directory is known, then a JSONL file sink).
- `lab_commons.file_io` — TOML read/write (`read_toml`, `save_toml`), plus filesystem
  presence helpers (`check_path`, `list_files_in_dir`).
- `lab_commons.html` — explicit case/report identity, portable filenames, UTF-8 HTML
  documents and atomic delivery; safe JSON data blocks, escaped nested key/value
  tables and report-relative asset URLs. No business model or plotting dependency.
- `lab_commons.exceptions` — the generic subset of exception classes/decorators
  (`ParameterException`, `QuantityException`, `deprecated`, `not_implemented`).
  Project-specific exceptions (a vendor-solver name, an error-code catalog) stay in
  each consumer's own tree.
- `lab_commons.quantity` (**tier 1**, the `units` extra) — the family unit door: a value carries
  its unit (`"0.5 mm"`) and crosses here once -- `parse` (config dimensions), `parse_si` (any
  dimension to SI), `to_si` / `from_si` (the IR codec boundary: affine, gauge, dB), `display`,
  `registry()` (the one pint application registry). Pint is imported on first use only.
- `lab_commons.overrides` — `--set SECTION.KEY=VALUE`, one grammar for every CLI.
- `lab_commons.retired` — retired names as data rows, refused by name with their replacement.
- `lab_commons.table` — csv and xlsx export from typed columns (standard library only).
- `lab_commons.ccompile` — gated compilation of user C (trust, confined includes, scrubbed
  environment, content-keyed cache) for gcc, clang and MSVC.
- `lab_commons.viz` (**tier 2, opt-in**) — the family's ONE plotting vocabulary, and the two
  adapters that draw it. The vocabulary imports **no plotting library at all**: a figure is
  declared as data (`Series`, `Bars`, `Patch`, `Circle`, `Segment`, `Label`, `Contours`, `Vectors`,
  `Colorbar`, `Ticks`, one `Style` — the single source of the figure size, typeface and palette —
  and the three shapes a scalar over a plane can be: `Field` for a continuum drawn as a surface,
  `Samples` for points that carry values, `Grid` for a masked rectilinear array) and handed to an
  adapter. A CANVAS is a `Figure` (`frame`/`frame_3d`/`save`/`show`/`close`) and a COORDINATE SYSTEM
  is a `Frame` (its projection, its axes, every draw verb), so one picture can hold a panel grid, a
  polar frame or a second y scale over the first — `panel_rects(nrows, ncols)` is the panel
  arithmetic, gaps included, so a grid's labels do not land on the panel below. A THIRD AXIS IS A
  SECOND PROTOCOL rather than a third projection: `Frame3D` (`figure.frame_3d()`) has verbs a plane
  frame does not (a camera, a box aspect, a z label) and lacks verbs it has, a trace in space is
  still a `Series` carrying a `z`, and `Mesh` is the one shape nothing else holds — a vertex set AND
  the faces that index it, which is how meshed data arrives; its `placement` stands one shape at many
  places, each still a body of its own. `NullRenderer` is the default,
  so a solver batch describes its figures on a box where no plotting library is installed and draws
  nothing. A backend is an adapter whose own import is the opt-in — `from
  lab_commons.viz.mpl import MplRenderer` (`lab-commons[viz,viz-mpl]`) draws static figures, and
  `lab_commons.viz.scene` records the same description as a JSON scene document that interactive
  viewers draw for themselves. What a 3D frame draws is rendered by `lab_commons.viz.depth`, a depth
  raster in NumPy alone: every pixel shows the body nearest to it, whatever crosses or encloses what,
  and the matplotlib frame puts that picture inside its axes. A producer that wants the bare picture of
  an assembly calls `depth.render` itself, with no plotting library installed. A figure that cannot be drawn by a backend raises with the reason,
  never a silent substitution.

- `lab_commons.proc` (**tier 1**) — what a BOX is doing: `system_memory()` (the one home for
  `GlobalMemoryStatusEx` / `/proc/meminfo`), `working_set_bytes(pid)`,
  `peak_working_set_bytes(pid)`, `pid_alive(pid)`,
  `process_tree(pid)` and `kill_process_tree(pid)`. stdlib `ctypes` only, never `psutil` — an
  optional dependency makes a ceiling that silently stops being enforced on some machines, which
  is worse than no ceiling because it is believed. Unreadable is always distinct from zero.
- `lab_commons.desktop` (**tier 1**) — one door to a host's GUI windows, for every tool driven through
  one: list them (pid, title, rect, enabled, responding), capture one as PNG, read its accessibility
  tree (each control with an id and its parent's), and press / set / close an EXACTLY labeled control
  or one named by id, refused unless the window's pid is one the
  caller owns. Facts only (which window means a stall is the caller's), no coordinate clicks or keys;
  a host that cannot do a verb refuses it by name (`error.reason`). Win32 + UI Automation, X11, macOS;
  `python -m lab_commons.desktop --help`, and the module docstring for each backend's reach.
- `lab_commons.resources` — the ONE resource path: kinds (`KINDS`), `Claim`, the `Provider` plug and the
  engine whose `admits` is the only caller of the admission rule; providers live beside what they measure
  (`lab_commons.box.providers`, `lab_commons.hpc.provider`).
- `lab_commons.dimensions` (**tier 1**, a leaf) -- the DIMENSIONS a Slurm plan, `lab_commons.width.fits` and the box
  read: one name per resource -- `gpu`, `npu`, `vram_gb` among them -- and the device requirements
  (`PRECISIONS`, `EXCLUSIVE`).
- `lab_commons.box` (**tier 1**) — the ONE ledger per machine: a run DECLARES cores, memory, a wall and
  tool seats, is admitted by the one rule (`compute.admission.admit`) on the MEASURED room
  (`box.supply.room`: free now, less what held claims have not taken yet, less the `[reserve]` margin),
  and runs inside a kernel limit sized to its claim. Seats (an environment, a license) are claims too. GPUs and
  NPUs are lent by device on a measured reading and named to the child once: `docs-src/devices.md`. The tools
  the machine file declares (its `[capabilities]` names, validated, no probe) are `box.machine.declared()`.
- `lab_commons.outcomes` (**tier 1**, standard library only, imports no other subpackage) -- the ONE
  task-outcome vocabulary: `Status` in two families (DECIDED / RETRYABLE), `Evidence`, `Cell`, `Identity`,
  `Expectation`, an append-only fsynced `Record` with DECIDED finality, and `Conclusion`.
- **consumer-a** — the origin of this code; re-points `core/utils/{config,logger}.py`
  at this package (see that repo's `plan-lab-commons-standalone.md` for the swap runbook).
- **consumer-c** — consumes the runtime package, and dev-lab as its `dev` group (shared rules registry,
  deny rules and agent guard, famconfig-rendered config, `dev_lab.dev.verify`).
- **consumer-b** — consumes the runtime package (logging, paths, file_io, exceptions, units, em) and
  dev-lab the same way. Its forks (Hairpinexample-org, consumer-b-webui) do NOT depend on
  lab-commons.

## Case-owned HTML reports

The business adapter supplies the canonical case name; this module never guesses
identity from a directory, title, machine dimensions or current time. A primary
report is `<case>.html`; a distinct report kind is `<case>--<kind>.html`. The `--`
separator is reserved and neither component may start or end with a hyphen,
so its boundary is unambiguous. It cannot appear in a case or kind name: `case.geometry`
as a primary identity therefore cannot overwrite the `geometry` report of `case`.
Unsafe, ambiguous or overlong names are rejected rather than silently slugged or truncated.
Case is preserved; applications must keep their case identities distinct under the
target filesystem's case rules and use separate run directories for independent runs.

```python
from lab_commons.html import ReportIdentity, html_document, key_value_table, write_html_report

identity = ReportIdentity('example_case')
document = html_document('Example report', key_value_table({'configuration': {'slots': 72}}))
path = write_html_report(run_directory, identity, document)
```

The caller resolves `run_directory` using its existing artifact policy. The writer
owns only validated naming and atomic UTF-8/LF delivery. Generic figure exports,
documentation `index.html`, and Markdown reports are separate mechanisms.

`body_html`, CSS and JavaScript are trusted producer code, not user values. Titles
are escaped; `json_data={'report-data': payload}` embeds strict, script-safe JSON;
`key_value_table` escapes keys and values while retaining nested parent paths.
`relative_asset_url` percent-encodes an asset path confined to the report directory.
Chart selection, themes, domain units, section ordering and offline asset packaging
remain the consuming application's responsibility.

## Installing (git URL)

Not yet published to PyPI. Consumers depend on it by git URL and track the latest
`main` (`<forge-host>/<owner>` is what your `origin` remote names) — the family takes the
newest version of every dependency, so drift is closed by
upgrading, not by pinning:

```toml
dependencies = [
    "lab-commons @ git+https://<forge-host>/<owner>/lab-commons.git",
]
```

## Anti-drift guard

Each consumer is expected to carry a test that reds if a local re-implementation of a
lab-commons module reappears in its own tree (a re-fork), per this repo's origin plan
("a check the code must consult", not a policy nobody reads).
