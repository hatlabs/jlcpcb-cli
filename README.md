# jlcpcb-cli

Command-line interface to JLCPCB order data. Retrieves order history, PCB/SMT/3DP order details, cost breakdowns, and personal parts inventory via JLCPCB's web API, and submits a board's PCB and assembly order from a project config up to an assembly draft.

No official API keys needed — this tool uses browser-based login for authentication and direct HTTP requests for data access.

## Installation

```bash
uv tool install --with-executables-from playwright "jlcpcb-cli[login] @ git+https://github.com/hatlabs/jlcpcb-cli.git"
playwright install chromium
```

Add `pdf` to the extras (`jlcpcb-cli[login,pdf]`) for `billing --download`.

Or for development:

```bash
git clone https://github.com/hatlabs/jlcpcb-cli.git
cd jlcpcb-cli
uv sync --extra dev
uv run playwright install chromium
```

## Authentication

Login via Google/Apple/password in a real Chrome window:

```bash
jlcpcb-cli login
```

Only JLCPCB's cookies (jlcpcb.com and its subdomains) are saved, to `~/.jlcpcb-cli/browser-cookies.json`, readable by you only. Each cookie is sent only to the hosts its domain covers. Re-run `login` when the session expires.

Before the fix for [issue 15](https://github.com/hatlabs/jlcpcb-cli/issues/15), `jlcpcb-cli` saved every cookie of the login browser profile (`~/.jlcpcb-cli/chrome-profile`) and sent all of them to jlcpcb.com with every command. With such a saved file, the first command removes other sites' cookies from it. Any site you were signed in to inside that profile, such as Google or Apple through JLCPCB's sign-in buttons, had its session cookies sent: sign out of that site in the profile, or remove that browser from the account's device list, to revoke those sessions.

Playwright is only needed for `login`; the `login` extra installs it.

## Usage

### List order batches

```bash
jlcpcb-cli --json orders list
jlcpcb-cli --json orders list --limit 5 --page 2
jlcpcb-cli --json orders list --status shipped
jlcpcb-cli --json orders list --search "Y41"
```

Status filters: `all`, `shipped`, `production`, `cancelled`, `unpaid`, `review`

### Get order details

```bash
jlcpcb-cli --json orders get W2025122821367552
```

Returns detailed information for all orders in a batch, including:
- **PCB orders**: Layer count, dimensions, surface finish, copper weight, impedance control, cost breakdown
- **SMT orders**: BOM/coordinate files, assembly costs, patch side
- **3DP orders**: Status, dates, costs

### Assembly BOM

```bash
jlcpcb-cli --json orders bom W2026082015506207
```

Returns `{"batchNum", "smtOrders": [...]}`, one entry per SMT order in the batch. Each entry carries `orderCode`, `quantity` (boards assembled), `assemblySide`, `suppliedByJlcpcbTotal`, and `components`.

Each component row gives the LCSC part number, manufacturer part, designators, `placements` (placements over the whole order, not per board), `unitsUsed` (including the `lossUnits` allowance), and the unit price JLCPCB charged.

The units are split across `unitsFromPreorder` (your Parts Manager stock), `unitsFromJlcpcb` (sourced by JLCPCB for this order), `unitsFree`, and `unitsUnattributed` for whatever the other three do not account for. On a real 172-row order, five rows carried unattributed units. `unitPrice` and `totalMoney` cover the `unitsFromJlcpcb` units only, so a row supplied entirely from pre-ordered stock costs 0 here. `suppliedByJlcpcbTotal` is the sum of `totalMoney` over the rows.

The endpoint also reports a `totalPrice` per SMT order. It is not exposed: on one order it equalled `suppliedByJlcpcbTotal` and on another it exceeded it by 277 EUR, and nothing in the response accounts for the difference.

### Inventory usage

```bash
jlcpcb-cli --json orders usage W2026082015506207
```

Shows the Parts Manager stock each SMT order consumed: per component, the quantity drawn, the settled unit price, and the `POB` pre-order batch and presale order it came from. `totalFromInventory` is the component cost that sits in those pre-order batches rather than in this order's invoice.

All money in both commands is in USD, reported as `currency` on each SMT order. Neither endpoint returns a currency field; the web UI labels these same figures "Unit Price(USD)" on an account whose every other page renders EUR. Multiply by the batch's `exchangeRate` from `billing invoice` to get the invoiced amount in your settlement currency: on W2026082015506207 a `totalFromInventory` of 4654.66 times a rate of 0.8555 gives 3982.06, the `presaleMoney` on that invoice, to the cent.

`consigned` lists stock you shipped to JLCPCB yourself. No observed order has returned a row, so those rows pass through with JLCPCB's own field names and are not counted in `totalFromInventory`.

### Parts inventory

```bash
jlcpcb-cli --json parts inventory
jlcpcb-cli --json parts inventory --search "resistor" --limit 10
```

Lists components stored at JLCPCB (your personal inventory).

### Parts order history

```bash
jlcpcb-cli --json parts list-orders
jlcpcb-cli --json parts get-order POB0202603031859897
```

### Billing history

```bash
jlcpcb-cli billing list
jlcpcb-cli billing list --search W2026031901374275
jlcpcb-cli billing get W2026031901374275
jlcpcb-cli billing invoice W2026031901374275
jlcpcb-cli billing invoice W2026031901374275 --download .
jlcpcb-cli billing invoice POB0202603031859897
```

- `billing list` — Paginated payment history with Pay/Supplement/Refund transactions per batch
- `billing get` — Full receipt/credit note detail for each transaction in a batch
- `billing invoice` — Commercial invoice data (dispatches to correct endpoint by batch prefix)
- `--download DIR` — Save PDF + JSON files to the given directory (requires the `pdf` extra)

## Submitting an order

`jlcpcb-cli submit` takes a board's KiKit outputs and a `jlcpcb.toml` in the KiCad project and runs JLCPCB's PCB and assembly order steps on your account up to an assembly draft: it uploads the gerbers, sets the PCB options, quotes the order, makes the draft, uploads the BOM and CPL, and runs JLCPCB's BOM matching, stock check and price quote. You finish the order from the draft in your browser.

```bash
jlcpcb-cli submit                                # jlcpcb.toml in the working directory
jlcpcb-cli submit --config boards/HALSPA/jlcpcb.toml
```

A run takes several minutes, gerber detection alone about two. Each step is printed to stderr as it starts, after the config's warnings. The draft step names the draft's URL before making the draft, so an interrupted run still leaves the URL on screen. Warnings the run itself finds are printed at the end, before the last line. Every run makes a new draft on the account; old drafts can be ignored or deleted. If the session has expired, the run stops before uploading anything: run `jlcpcb-cli login` and submit again.

Before making the draft, the run quotes the order with the draft's options and services, as the order form does. The quote names the order type, example or batch, and the form sets the Electrical Test by it. With `pcb.electrical_test` left out, a 2-layer board takes the test the form sets: Flying Probe Fully Test on an example order, and Flying Probe Random Test on a batch order unless the board has castellated holes and is ordered with both sides of 20 mm or more. A 1-layer board keeps Flying Probe Fully Test unless the order rules it out, as a batch order of a board ordered with a side under 20 mm does; it then takes Not Test, the test the form leaves. The quote also forces some left-out service options, which hold such a value only where JLCPCB's default differs from the table's: `"Superb Quality"` and `pcb.paper_between_pcbs = true` are switched off on an example order and on a board ordered with a side under 50 mm, and the inspection reports the order is not offered are dropped. Once the quoted total reaches JLCPCB's production file threshold, a left-out `pcb.confirm_production_file` takes `true`, with `pcb.production_file_auto_confirm = false`, as the form sets it; with the production file confirmed in the config, a left-out `pcb.production_file_auto_confirm` takes `false`. When a forced value changes what the run quotes, the run quotes the order again with it, up to three quotes in all. If the last quote would still change it, the run exits 1 without a draft, naming the last two order types and the value each sets. The draft takes three things from the last quote: the order type, the total (the boards' price plus any assembly amounts the quote gives) and each service's fee. The `price` in the report comes from a later quote of the draft itself.

During JLCPCB's New Year production period the form also sends, with the quote and the draft, whether the order matches JLCPCB's holiday order limits. The run does not, so check the order's build time in the browser before paying.

### The config

The config names the board's `.kicad_pcb`, KiKit's gerber zip, BOM and CPL, and the order options. An option with a default in the table below may be left out and then takes that default, which the report lists under `defaultedOptions`, or the value the quoted order or the board's finish forces, which it lists under `forcedOptions`; every other option is required. Paths are relative to the config file. An unknown key, a value the order form does not offer, a missing required option, or a combination of options the form does not allow is an error naming the key. This is the HALSPA board's config, a 4-layer board assembled on both sides, which leaves out every option that has a default:

```toml
[board]
kicad_pcb = "HALSPA.kicad_pcb"

[files]
gerbers = "assembly-panel/gerbers.zip"
bom = "assembly-panel/bom.csv"
cpl = "assembly-panel/pos.csv"

[pcb]
layers = 4
base_material = "FR-4"
thickness = 1.6
quantity = 5
product_type = "Industrial/Consumer electronics"
different_design = 1
delivery_format = "Single PCB"
color = "Green"
silkscreen = "White"
surface_finish = "HASL(with lead)"
outer_copper_weight = 1
inner_copper_weight = 0.5
via_covering = "Plugged"
mark_on_pcb = "Remove Mark"
castellated_holes = false
specify_stackup = false
material_type = "FR4 TG135"
gold_fingers = false
via_plating_method = "Not Specified"
min_via_hole = "0.3mm/(0.4/0.45mm)"
board_outline_tolerance = "±0.2mm(Regular)"
press_fit_holes = "No"
edge_plating = false
ul_marking = "No"
silkscreen_technology = "Ink-jet Printing Silkscreen"

[pcba]
type = "Standard"
side = "Both Sides"
quantity = 5
fiducials = "Added by Customer"
confirm_parts_placement = false
solder_paste = "High temp."
conformal_coating = "No"
special_stencil = "No"
depanel = false
```

At 4 or more layers the gerber zip must also hold KiCad's Gerber job file (`.gbrjob`), which KiCad's gerber export writes when its job file option is on and which KiKit's output includes. The draft sends the copper files the job file lists, in its layer order from L1 (top), as JLCPCB's layer sequence, by the names gerber detection gives them. A zip without exactly one job file, a job file that is not JSON or lacks its `FilesAttributes` list, copper layers not numbered from 1 without gaps or repeats, or a copper file named for two layers or missing from the zip is an error naming `files.gerbers`, and a copper count other than `pcb.layers` is one naming `pcb.layers`; either stops the run before anything is uploaded. A copper file that gerber detection does not list exactly once stops the run before the draft.

`pcb.remark` goes out with every order made from the config, and `jlcpcb.toml` is usually committed with the board: keep personal data out of it.

These are the options, with the order form's label for each. An option that does not apply to the board must be left out; the draft then sends what the form sends, except that below 4 layers `pcb.specify_stackup` sends `"no"` where the form sends null.

| Key | Form label | Values | Required or default | Applies when |
|-----|------------|--------|---------------------|--------------|
| `pcb.layers` | Layers | a whole number, which must match the layer count gerber detection finds | required | always |
| `pcb.base_material` | Base Material | `"FR-4"` | required | always |
| `pcb.thickness` | PCB Thickness | `0.6`, `0.8`, `1.0`, `1.2`, `1.6`, `2.0` (mm), those JLCPCB's thickness list offers for the layer count; not `0.6` while JLCPCB's holiday restrictions are on | required | always |
| `pcb.quantity` | PCB Qty | one of the form's quantities, from `5` to `70000`; `40`, `60`, `70`, `80`, `90`, `110`, `120`, `140`, `160`, `175`, `180`, `220`, `240`, `270`, `280`, `320`, `360`, `550` and `650` only from 6 layers; at most JLCPCB's assembly maximum | required | always |
| `pcb.product_type` | Product Type | `"Industrial/Consumer electronics"`, `"Aerospace"`, `"Medical"`; from 2 layers `"Aerospace"` and `"Medical"` need `pcb.kelvin_test = true` | required | always |
| `pcb.different_design` | Different Design | `1` to `50`; above 1 needs `delivery_format = "Panel by Customer"` with 1 column and 1 row | required | always |
| `pcb.delivery_format` | Delivery Format | `"Single PCB"`, `"Panel by Customer"`, whose panel must be within JLCPCB's assembly panel limits | required | always |
| `pcb.panel_columns` | Delivery Format, Column | a whole number of at least 1 | required | `delivery_format` is `"Panel by Customer"` |
| `pcb.panel_rows` | Delivery Format, Row | a whole number of at least 1 | required | `delivery_format` is `"Panel by Customer"` |
| `pcb.color` | PCB Color | `"Green"`, `"Purple"`, `"Red"`, `"Yellow"`, `"Blue"`, `"White"`, `"Black"`; not `"Yellow"` while JLCPCB's holiday restrictions are on | required | always |
| `pcb.silkscreen` | Silkscreen | `"White"`, `"Black"`: black on a white mask, white on any other | required | always |
| `pcb.surface_finish` | Surface Finish | `"HASL(with lead)"`, `"LeadFree HASL"`, `"ENIG"`, `"OSP"` | required | always |
| `pcb.gold_thickness` | Gold Thickness | `'1 U"'`, `'2 U"'` (only while JLCPCB's gold thickness switch is on) | required | `surface_finish` is `"ENIG"` |
| `pcb.outer_copper_weight` | Outer Copper Weight | `1`, `2` (oz); on 2-layer boards also `2.5` at 1.6 mm, and `3.5` and `4.5` at 0.6 to 2.0 mm, which need the heavy copper permission; not `2.5` at 1.6 mm, nor `3.5` at 2.0 mm, while JLCPCB restricts heavy copper; a weight from JLCPCB's copper size limit up only on a board under its size | required | always |
| `pcb.inner_copper_weight` | Inner Copper Weight | `0.5`, `1`, `2` (oz); a weight from JLCPCB's copper size limit up only on a board under its size | required | `layers` is 4 or more |
| `pcb.via_covering` | Via Covering | `"Tented"`, `"Untented"`, `"Epoxy Filled & Untented"`, `"Plugged"`, `"Epoxy Filled & Capped"`, `"Copper paste Filled & Capped"`, as the layer count and thickness allow; neither capped covering with 2.5 oz or more outer copper; any but `"Tented"` needs the via covering permission | required | always |
| `pcb.mark_on_pcb` | Mark on PCB | `"Remove Mark"` | required | always |
| `pcb.castellated_holes` | Castellated Holes | `true` (a board with both sides of 10 mm or more), `false` | required | always |
| `pcb.castellated_hole_edges` | Castellated Holes, Edges | `1` to `4` | required | `castellated_holes` is `true` |
| `pcb.specify_stackup` | Specify Stackup | `true` (JLCPCB's stackup list must offer a stackup), `false` (JLCPCB's stackup list, when not empty, must hold a default stackup free on example orders) | required | `layers` is 4 or more |
| `pcb.layer_stackup` | Layer Stackup | the name of a stackup JLCPCB's stackup list offers the board, such as `"JLC04161H-7628"`; a special stackup not with Economic PCBA | required | `specify_stackup` is `true` |
| `pcb.impedance_control` | Impedance Control | `"No requirement"`, `"±10% (±5Ω if value≤50Ω)"` (not with `pcb.layer_stackup = "No requirement"`); either needs the impedance tolerance permission | required | `specify_stackup` is `true` |
| `pcb.impedance_test_report` | Impedance Test Report | `true`, `false` | `false` | `impedance_control` is `"±10% (±5Ω if value≤50Ω)"`; with `"No requirement"` the draft sends No, as the form does |
| `pcb.material_type` | Material Type | the label of a material JLCPCB's material list offers the board, such as `"FR4 TG135"`, whose brand the list offers at the board's thickness and layer count; needs the plate brand permission. Not a generic material with UL marking; only TG155 and TG170 with a min via hole other than `"0.3mm/(0.4/0.45mm)"`; TG155 or higher for Aerospace and Medical from 4 layers; not TG155 on a 2-layer 2.0 mm board of 2.5 oz or more outer copper; not a material the layer stackup does not take | required | always |
| `pcb.gold_fingers` | Gold Fingers | `true`, `false` | required | always |
| `pcb.gold_finger_chamfer` | Gold Fingers, chamfer | `"No"`, `"30°"` and `"45°"` (a board of at least JLCPCB's chamfer minimum) | required | `gold_fingers` is `true` |
| `pcb.via_plating_method` | Via Plating Method | `"Not Specified"`, `"Conductive Adhesive"`, `"Horizontal Electroless Copper Plating"`; only `"Horizontal Electroless Copper Plating"` with `"Epoxy Filled & Capped"` or `"Copper paste Filled & Capped"` vias, and only `"Conductive Adhesive"` with 2.5 oz or more outer copper | required | `layers` is 2 or 4 |
| `pcb.min_via_hole` | Min via hole size/diameter | `"0.3mm/(0.4/0.45mm)"`, `"0.25mm/(0.35/0.4mm)"`, `"0.2mm/(0.3/0.35mm)"`, `"0.15mm/(0.25/0.3mm)"`, `"0.1mm/(0.2/0.25mm)"` (1.0 mm or thinner, not with HASL); any but `"0.3mm/(0.4/0.45mm)"` needs `pcb.kelvin_test = true`, and on 2 layers `"Plugged"` or `"Epoxy Filled & Capped"` vias | required | `layers` is 2 or more |
| `pcb.board_outline_tolerance` | Board Outline Tolerance | `"±0.2mm(Regular)"`, `"±0.1mm(Precision)"` (not with Economic PCBA; a board ordered with both sides of 50 mm or more) | required | `layers` is 2 or more |
| `pcb.press_fit_holes` | Press-Fit Hole | `"No"`, `"Yes (Tolerance +/-0.05mm)"` (ENIG only) | required | `layers` is 3 or more; below, the draft sends `"No"`, as the form does |
| `pcb.edge_plating` | Edge Plating | `true` (2 layers or more, ENIG only, not with Economic PCBA), `false` | required | always |
| `pcb.ul_marking` | UL Marking | `"No"`, `"Yes (Any Position)"` (needs the UL marking permission) | required | always |
| `pcb.silkscreen_technology` | Silkscreen Technology | `"Ink-jet Printing Silkscreen"`, `"High-precision Printing Silkscreen"` (2 layers or more) | required | always |
| `pcb.x_out` | X-out board | `"Accept"`, `"Not Accept"` | required | `delivery_format` is `"Panel by Customer"` |
| `pcb.electrical_test` | Electrical Test | `"Not Test"` (1 layer), `"Flying Probe Random Test"` (1 layer, or a 2-layer batch order; with castellated holes, only a 2-layer batch order of a board ordered with a side under 20 mm), `"Flying Probe Fully Test"` (on a batch order below 4 layers, a board ordered with both sides of 20 mm or more), `"E-Test Fixture"` (while JLCPCB's E-Test Fixture switch is on; a batch order whose board area times `pcb.quantity` is above JLCPCB's test rack area) | `"Flying Probe Fully Test"`, also on 1 layer, where the form starts at Not Test; on 2 layers a batch order forces `"Flying Probe Random Test"`, unless the board has castellated holes and is ordered with both sides of 20 mm or more; on 1 layer a batch order of a board ordered with a side under 20 mm forces `"Not Test"`, which on Purple solder mask fails the run asking for a test | always |
| `pcb.confirm_production_file` | Confirm Production file | `true`, `false` (while the quoted total is under JLCPCB's production file threshold) | `false`, or `true` with Impedance Control ±10%, as the form's click on ±10% sets it; `true` once the quoted total reaches the threshold | always |
| `pcb.production_file_auto_confirm` | Confirm Production file, "Do not confirm automatically" box | `true` (box clear: confirm automatically; while the quoted total is under JLCPCB's production file threshold), `false` (box ticked) | `true`, or `false` with Impedance Control ±10%, as the form's click on ±10% sets it; `false` once the quoted total reaches the threshold | `confirm_production_file` is `true` |
| `pcb.kelvin_test` | 4-Wire Kelvin Test | `true`, `false` (not with a min via other than 0.3 mm, nor from 2 layers with `pcb.product_type` `"Aerospace"` or `"Medical"`) | `false` | `layers` is 2 or more |
| `pcb.paper_between_pcbs` | Paper between PCBs | `true` (needs the Paper between PCBs permission; not with Economic PCBA; a batch order of a board ordered with both sides of 50 mm or more), `false` (not with `"Superb Quality"`) | `false` | always |
| `pcb.appearance_quality` | Appearance Quality | `"IPC Class 2 Standard"`, `"Superb Quality"` (needs `pcb.paper_between_pcbs = true` and the Paper between PCBs permission; a batch order of a board ordered with both sides of 50 mm or more) | `"IPC Class 2 Standard"` | always |
| `pcb.package_box` | Package Box | `"With JLCPCB logo"`, `"Blank box"` | `"With JLCPCB logo"` | always |
| `pcb.inspection_report` | Inspection Report | a list of reports, each at most once: `"Final Inspection Report"`, `"Reliability Test Report"`, `"Electrical Test Report"`, `"Microsection Analysis Report"`, `"ROHS Test Report"`, `"Nickel Corrosion Test Report"`, `"SEM Inspection Report"`, `"Ionic Contamination Test Report"`; `[]` for none. Any report needs the inspection report permission. On 1 layer only the Final Inspection, Reliability Test and Electrical Test Reports; the ROHS Test Report not with `"HASL(with lead)"`; the Nickel Corrosion Test Report only with ENIG; the Electrical Test Report only with `"Flying Probe Fully Test"` or `"E-Test Fixture"`; with 2.5 oz or more outer copper not the ROHS, Nickel Corrosion, SEM or Ionic Contamination reports. For fewer boards than JLCPCB's inspection report minimum, not the Reliability Test Report, nor from 2 layers the Microsection Analysis, Nickel Corrosion, SEM or Ionic Contamination reports; the Ionic Contamination Test Report only on a board ordered with both sides of 50 mm or more | `[]` | always |
| `pcb.remark` | PCB Remark | text of at most 200 characters, an emoji counting 2 | `""` | always |
| `pcba.type` | PCBA Type | `"Economic"` (not with `pcb.surface_finish = "OSP"`, the Precision outline, Edge Plating or Paper between PCBs; a board and quantity JLCPCB's Economic list takes), `"Standard"` (needs the Standard PCBA permission; a board, edge rails included, within JLCPCB's Standard maximum) | required | always |
| `pcba.side` | Assembly Side | `"Top Side"`, `"Bottom Side"`, `"Both Sides"` (Standard only; needs the permission for assembly on both sides) | required | always |
| `pcba.quantity` | PCBA Qty | a whole number up to `pcb.quantity` | required | always |
| `pcba.tooling_holes` | Tooling Holes | `"Added by JLCPCB"`, `"Added by Customer"` | required | `type` is `"Economic"` |
| `pcba.fiducials` | Edge Rails/Fiducials | `"Added by JLCPCB"` (adds edge rails), `"Added by Customer"` | required | `type` is `"Standard"` |
| `pcba.confirm_parts_placement` | Confirm Parts Placement | `true` (needs the Confirm Parts Placement permission), `false` | required | always |
| `pcba.parts_placement_auto_confirm` | Confirm Parts Placement, "Do not confirm automatically" box | `true` (box clear: confirm automatically), `false` (box ticked) | `true` | `confirm_parts_placement` is `true` |
| `pcba.stencil_storage` | Stencil Storage | `true` (Standard only; needs the stencil and fixture storage permission), `false` | `false` | always |
| `pcba.fixture_storage` | Fixture Storage | `true` (Standard only; needs the stencil and fixture storage permission), `false` | `false` | always |
| `pcba.solder_paste` | Solder Paste | `"High temp."`, `"Medium temp."`, `"Low temp."` | required | always |
| `pcba.conformal_coating` | Conformal Coating (cleaning included) | `"No"`, `"Single Side（50-200um）"`, `"Double Sides（50-200um）"`, `"Customized Thickness"` (the two sides' parentheses are U+FF08 and U+FF09, as JLCPCB's list writes them) | required | always |
| `pcba.conformal_coating_remark` | Conformal Coating's remark | text of at most 500 characters, an emoji counting 2 | required | `conformal_coating` is `"Single Side（50-200um）"`, `"Double Sides（50-200um）"` or `"Customized Thickness"` |
| `pcba.special_stencil` | Special stencil | `"No"`, `"Step stencil"`, `"Add openings for unpopulated pads"`, `"Nano-coated stencil"`, `"User-specified stencil file(Gerber)"` (needs a file uploaded with it: order in the browser) | required | always |
| `pcba.depanel` | Depanel boards & edge rail before delivery | `true`, `false` | required | always |
| `pcba.bake_components` | Bake Components | `true`, `false` | JLCPCB's default for the PCBA type | always |
| `pcba.bake_components_remark` | Bake Components' remark | text of at most 500 characters, an emoji counting 2 | required | `bake_components` is `true` |
| `pcba.photo_confirmation` | Photo Confirmation | `true`, `false` | JLCPCB's default for the PCBA type | always |
| `pcba.board_cleaning` | Board Cleaning | `"No"`, `"Dry-ice cleaning"`, `"Caution for Special Parts"`, `"Solvent‑based Cleaning"` (its hyphen is U+2011, as JLCPCB's list writes it) | JLCPCB's default for the PCBA type | always |
| `pcba.board_cleaning_remark` | Board Cleaning's remark | text of at most 500 characters, an emoji counting 2 | required | `board_cleaning` is `"Caution for Special Parts"` |
| `pcba.packaging` | Packaging | `"Antistatic bubble film"`, `"Cardboard packaging"`, `"ESD+Cardboard"` | JLCPCB's default for the PCBA type | always |
| `pcba.flying_probe_test` | Flying Probe Test | `"No"`, `"Yes(Other Design)"`, `"Yes(Easy EDA Design)"` | JLCPCB's default for the PCBA type | always |
| `pcba.nitrogen_reflow` | Nitrogen reflow soldering | `"No"`, `"Yes (for Standard)"`, `"Yes (for Economic)"` | JLCPCB's default for the PCBA type | always |
| `pcba.function_test` | Function test | `true` (needs a file uploaded with it: order in the browser), `false` | JLCPCB's default for the PCBA type | always |
| `pcba.remark` | Assembly remark | text of at most 500 characters, an emoji counting 2; `""` for none | `""` | always |

`pcb.impedance_control`, `pcb.impedance_test_report` and the options from `pcb.via_plating_method` to `pcb.inspection_report`, except `pcb.electrical_test` and `pcb.production_file_auto_confirm`, choose services of the order form, and their text values are the English labels the form shows for the service's options. Before uploading, the run matches them against JLCPCB's service list, as JLCPCB's limits below describe. A service option left out takes the option the service list marks as the default, which is the table's default unless JLCPCB has changed it; with Impedance Control ±10%, a left-out `pcb.confirm_production_file` takes `true` whatever the list marks. Where JLCPCB's default differs from the table's, the run takes it as if the config stated it: the rules between options and the account permissions judge it, and an option that applies only with it, such as `pcb.production_file_auto_confirm` with `pcb.confirm_production_file = true`, applies at its own default. A rule it breaks fails the run naming the key and saying that JLCPCB's default for it has changed, so state a value for it. The report still lists it under `defaultedOptions`, with JLCPCB's value, unless the order forced another.

The options from `pcba.solder_paste` to `pcba.remark` are the form's PCBA advanced options, which come from JLCPCB's PCBA advanced list. Every run needs the PCBA advanced options permission, since four of them are required. Their text values are the English labels the list gives the option's choices, written as the list writes them, and `true` and `false` choose an option's Yes and No. The list decides which PCBA type and assembly sides each choice suits. A left-out option takes the choice the list marks as the default for the PCBA type, as the form does, which the report lists under `defaultedOptions`. With Economic PCBA, Nitrogen reflow soldering takes "Yes (for Economic)", the only choice the list offers Economic today; that is its default, not a changed one. A left-out option whose default does not suit the order is left out of the draft with a warning, as the form disables it. A choice that takes a remark needs the option's `_remark` key; `pcba.remark` is the Assembly remark, sent as its Yes choice with the text as the remark, or as No when empty. A choice that needs a file uploaded with it stops the run before uploading: order such a board in the browser. The draft sends one entry for each item of the list, in the list's order, with its choice and the remark of a choice that takes one. The quote, the BOM analysis and the price request carry the same entries as the draft.

`pcb.specify_stackup` takes over Specify Stackup, which the earlier boolean `pcb.impedance_control` set, and `pcb.impedance_control` now chooses the form's Impedance Control. A config that still sets `pcb.impedance_control` to `true` or `false` fails with the error that lists the key's choices and where the key applies: rename the key to `pcb.specify_stackup` on a board of 4 or more layers, and with `true` also set `pcb.layer_stackup` and `pcb.impedance_control`; delete it on any other board.

The form also rules out some combinations, such as HASL from 6 layers or `"Not Test"` on Purple solder mask; the config is checked against them, and the error names the value to set. The values and these rules come from JLCPCB's PCB quote form bundle `efabb27055d0124497bc.js` (served today as `eb056c46b8b576222a28.js`); a rule JLCPCB adds later is not checked.

### JLCPCB's limits

Some limits come from JLCPCB at run time, as the order form reads them. After the session check and before uploading anything, `submit` reads the limits that do not depend on the board's size and checks the config against them. After gerber detection it checks the board's size, and asks JLCPCB's order limit check about the order, before making the draft. Either check names every problem it finds with the key at fault, and the run exits 1 without a draft.

Before uploading, the run also reads JLCPCB's service list and builds from it the services the draft sends, as the order form does: an entry for each FR-4 service the form sends the board, in the list's order, with the list's names for the service and option. The config's service options are matched by their labels against the options the list offers. Where the form sends them, Blind Slots goes at No, Countersink Hole at No on a board of 2 or more layers and 0.6 mm or thicker, and Backdrill at No on a board of 4 or more layers thicker than 0.6 mm; Need 2D Barcode always goes as its "不增加" (Don't Add) option, and the Material Type and plate brand services go at the options the material list's entry names, as below. The 2D barcode's QR Code Print Type and 2D Barcode Size and the Humidity Indicator Card are not sent. With `pcb.specify_stackup = true` Impedance Control and the Impedance Test Report are sent, the report at No unless Impedance Control is ±10%, as the form does; otherwise neither is. The draft also carries `advancedOptionsActive`, the list of chosen service options that the order form builds when it saves the form before a login; a logged-in form sends an empty list. The form restores a reloaded form's options from that list, or from the service list's defaults when it is empty. The quote sends the same services, by the ids the list gives them, but Need 2D Barcode: the form's quote includes its "不增加" option, and the CLI's quote leaves it out, which JLCPCB's quote accepts.

The run stops before uploading, with an error naming each key or service at fault, if the list does not offer a label the CLI sends (the error says the CLI's label table is out of date and lists the labels the list offers), if it lacks a service the CLI chooses an option of, or if a left-out service option's service marks no option, or more than one, as the default. A missing Blind Slots, Countersink Hole, Backdrill or Need 2D Barcode is left out with a warning, as is a Need 2D Barcode without its "不增加" option. An FR-4 service the CLI does not know is sent at the option the list marks as its default, with a warning; one that marks no default, or more than one, stops the run. After the order limit check the run quotes the order. If the quote fails, or its answer carries an error message or lacks the order type, the price or the service fees, or names an order type other than example or batch, the run exits 1 without a draft.

Before uploading, the run also asks for JLCPCB's PCBA advanced options permission and then reads the PCBA advanced list, once. Without the permission the form shows no PCBA advanced options, and the run stops naming the four required ones: order such a board in the browser. The run matches each option against the list and stops before uploading, naming the key at fault, on:

- a label the list does not offer for the option (the error says the CLI's label table is out of date and lists the labels the list offers), or an item missing from the list that the config states;
- on an FR-4 board with `pcb.surface_finish = "HASL(with lead)"`, a stated choice other than the one the finish forces, as below;
- a stated choice that another option's choice rules out, as below; the error names both options and their choices;
- a left-out option whose default another option's choice rules out; the error names the other option's choice and the choices left to state;
- a stated choice the list offers only for the other PCBA type, or not for assembly on both sides, or that the list's FR-4 limit disables; the error names the PCBA type or sides the choice needs, or says FR-4 boards are not offered it;
- a choice that needs a file uploaded with it;
- a choice that takes a remark without its `_remark` key, or a remark for a choice that takes none;
- a left-out option whose item marks no default for the PCBA type, unless the form disables the item for the order, or whose default the CLI has no value for;
- a choice that takes a remark where the CLI's table expects none, or the other way round.

An item missing from the list that the config leaves out is left out of the draft with a warning. An item the CLI does not know is sent at the choice the list marks as its default, with a warning, or left out with a warning where the form disables it; one with no default for the PCBA type, or whose default takes a remark or a file, stops the run.

On an FR-4 board with `pcb.surface_finish = "HASL(with lead)"`, JLCPCB's assembly limits name a PCBA advanced choice the finish forces, today Solder Paste's "High temp.": the form chooses it and disables the item's other choices. `pcba.solder_paste` is required, so the config states it, and a stated other choice stops the run before uploading, naming the choice forced. An option that may be left out would take the forced choice when left out, which the report lists under `forcedOptions` where it differs from the list's default. A list without the item forces nothing; an item without the choice stops the run before uploading.

JLCPCB's list marks choices that another option's choice rules out, some only for orders of a range of boards, which the run judges by `pcba.quantity`. Today Packaging's "Antistatic bubble film" cannot be combined with Solder Paste's "Medium temp." or "Low temp.", and Flying Probe Test's "No" cannot be combined with a Conformal Coating other than "No". The run judges each option at its stated, default or forced choice, as the form does; a stated choice the form does not offer for the order, which stops the run by itself, rules out nothing. The form clears a choice that is ruled out, even a default, and does not submit until another is chosen, so the run stops before uploading instead. A choice the board's finish forces is never ruled out. An item the CLI does not know whose default is ruled out stops the run.

The material and the stackup come from two more lists, which JLCPCB serves for the board's parameters. Before uploading, the run asks for the stackup list on a board of 4 or more layers and for the material list as for an example order, as the form does before its first quote. With `pcb.specify_stackup = true` it matches `pcb.layer_stackup` against the stackup names, and the draft and the quote send that stackup's code. It matches `pcb.material_type` against the material labels; the draft and the quote send the label, the entry's brand, and the Material Type and plate brand services at the options the entry names. A name or label the list does not offer stops the run, listing those it offers; for the material, the listing leaves out labels the form disables with the config's other options or does not quote at the board's thickness and layer count. An empty stackup list with `pcb.specify_stackup = true` stops the run naming `false`. With `pcb.specify_stackup = false`, a stackup list that is not empty and holds no default stackup free for an example order stops the run naming `true`: the form would specify a stackup itself. The form judges the list only when it fetches it, before its first quote, so a quote's order type does not change this.

Some of what the form offers depends on the order type and total, which only the quote names. Before uploading, the run judges the thickness as for an example order, as the form does before its first quote. After the last quote, it checks the options, those the order forced included, against that quote and the board ordered, and the run exits 1 without a draft, naming the value to set, on:

- a thickness the thickness list does not offer for the order type;
- below 4 layers, an Electrical Test the form does not offer the order, unless it is the test the form itself leaves: `"Flying Probe Random Test"` on a 2-layer example order, `"Flying Probe Random Test"` with castellated holes except on a 2-layer batch order of a board ordered with a side under 20 mm, where the form leaves it, and `"Flying Probe Fully Test"` on a batch order of a board ordered with a side under 20 mm;
- a left-out Electrical Test when the config's other options rule out the test the form leaves: `"Not Test"` on Purple solder mask, for a 1-layer batch order of a board ordered with a side under 20 mm;
- Economic PCBA on a batch order of more than one design (`pcb.different_design` above 1);
- `"E-Test Fixture"` on an example order, or on a batch order whose board area times `pcb.quantity` is not above JLCPCB's test rack area. The board area is the size ordered, in m², rounded to four decimals as the form rounds it;
- `"Superb Quality"` or `pcb.paper_between_pcbs = true` on an example order, or on a board ordered with a side under 50 mm;
- the Ionic Contamination Test Report on a board ordered with a side under 50 mm;
- a stated option that JLCPCB's service list offers only for other order types; the error lists the options it offers for this order type;
- a material the material list does not offer for the order type. When a quote names an order type other than example, the run asks for that order type's material list, as the form does on a change of order type, and matches the material again; an entry that changes the request is quoted again;
- `pcb.confirm_production_file = false`, or `pcb.production_file_auto_confirm = true`, once the quoted total reaches JLCPCB's production file threshold; the error names the threshold and the total.

The Precision outline on a board ordered with a side under 50 mm fails with the size checks after detection, before the quote.

These account permissions decide what the form offers. Each is read only on a run whose config needs it, a left-out option at a default JLCPCB changed included, and a permission the account lacks stops the run before uploading, naming the key and the value to set.

- The via covering permission: any via covering but Tented.
- The heavy copper permission: outer copper of 2.5 oz or more.
- The impedance tolerance permission: `pcb.impedance_control` at either choice, so every run with `pcb.specify_stackup = true`. Without it the form hides Impedance Control, a path the CLI does not build, so such an account orders a board with a specified stackup in the browser.
- The Paper between PCBs permission: `"Superb Quality"` or `pcb.paper_between_pcbs = true`. It is asked in one call with the heavy copper or impedance tolerance permission when both are needed.
- The UL marking permission, JLCPCB's UL whitelist: any UL marking but No.
- The plate brand permission: every run, since `pcb.material_type` is required. Without it the form offers Material Type only as a service, which the CLI does not build, so such an account orders in the browser.
- The inspection report permission: any inspection report.
- The Standard PCBA permission.
- The permission for assembly on both sides.
- The Confirm Parts Placement permission.
- The stencil and fixture storage permission: either storage option.
- The PCBA advanced options permission: every run, as above.

These are read on every run, except that the Economic list is read only for Economic, the assembly panel limits only for Panel by Customer, and the stackup list only from 4 layers:

- The server values, in one call:
  - the heavy copper restriction, a switch: no 2.5 oz at 1.6 mm, nor 3.5 oz at 2.0 mm, on 2-layer boards while it is on;
  - the E-Test Fixture switch and the test rack area: with `"E-Test Fixture"` the run stops before uploading while the switch is off, and the area is the one the order's board area times `pcb.quantity` must exceed;
  - the production file threshold, the quoted total from which the form confirms the production file;
  - the inspection report minimum, the fewest boards some inspection reports need: the Reliability Test Report, and from 2 layers the Microsection Analysis, Nickel Corrosion, SEM and Ionic Contamination reports. A stated report among them on an order of fewer boards stops the run before uploading; a left-out list drops them after the quote, as the form does.

  Where the server sets no threshold or minimum, or a minimum of 0, the form applies none and neither does the run. A value that is not a number stops the run before uploading.

- The holiday restrictions: no thickness of 0.6 mm or less and no Yellow solder mask while they are on.
- The gold thickness switch: `'2 U"'` only while it is on.
- The thickness list: the thicknesses offered for each layer count and order type.
- The assembly limits: the most boards JLCPCB assembles in one order, compared with `pcb.quantity`, and the PCBA advanced choice HASL(with lead) forces on FR-4 boards.
- The Economic list: the boards, options and quantities Economic PCBA takes, including their size.
- The size limits: the smallest board JLCPCB makes, the largest board JLCPCB assembles (Economic's maximum, which the form applies to either PCBA type), the largest board Standard PCBA takes, the smallest board a gold finger chamfer takes, the assembly panel limits, and the copper size limit, from which outer and inner copper weights need a board with both sides under a given size.
- The order limit check: if JLCPCB refuses assembly for the order, or Economic for an Economic order, the run fails with JLCPCB's tip; its other tips become warnings.
- The service list: JLCPCB's services and their options, with their names, labels, ids and defaults.
- The PCBA advanced list: the PCBA advanced options and their choices, with their codes, labels and defaults, the PCBA type and sides each choice suits, the choices the FR-4 limit disables, whether a choice takes a remark or a file, and the choices of other options that rule it out.
- The material list: the materials offered for the board and an order type, with their brands and the thicknesses and layer counts each brand is offered for. It is read for an example order, and again for each other order type a quote names.
- The stackup list: the stackups offered for the board, with their codes, whether each is a default and carries a fee on example orders, whether it is a special stackup, and the materials it does not take.

Assembly also needs both sides of at least 10 mm. The largest PCB JLCPCB makes is not checked: the form leaves that to a server check the CLI does not make.

With Standard PCBA and `pcba.fiducials = "Added by JLCPCB"`, the draft orders the board with JLCPCB's edge rails, as the form does: each side under 70 mm grows by two rails of at least 5 mm each, to at least 70 mm; a board with both sides of 70 mm or more grows by 10 mm on its shorter side. The report gives the size ordered as `orderedSize`, and the size checks after detection judge that size, except those the form makes as PCBA is switched on, before the rails: the 10 mm assembly minimum, the largest board JLCPCB assembles and the assembly panel limits judge the board as detected.

### Exit codes

| Code | Meaning | stdout |
|------|---------|--------|
| 0 | The draft is ready: no BOM problems, price quoted | the report |
| 3 | The draft's BOM has problems | the report |
| 1 | Any other failure | the report from the draft step on, with the step that failed and its error; nothing before the draft step, and nothing when the run is interrupted (Ctrl-C), whose draft URL is already on stderr |
| 2 | Usage error: an unknown option, or a config file that does not exist | nothing |

On exit 1 the error also goes to stderr, after the warnings the run added. If JLCPCB refuses the draft for a combination of PCBA advanced options (code 5500), one its list did not mark, the draft step fails with JLCPCB's message, the options of the items it names, and the PCBA advanced options the config sets off JLCPCB's defaults, stated or forced: change one of them and run `submit` again. If JLCPCB refuses a request (HTTP 403, or an answer that is not JSON), the CLI does not retry it: finish the submission in the browser rather than running `submit` again, starting the order there if the run stopped before the draft. A run that stops at the draft, the BOM upload, the CPL upload or the BOM analysis leaves a draft that may lack its PCBA advanced options, since JLCPCB stores them only with the BOM analysis: where the config sets any of them off its default, a warning names them, an interrupted run included, and the order is to be started again rather than finished from that draft; the error line of a refused request says so too.

### The report

The JSON report on stdout holds:

- `config`, `board`: the config file and the board it names.
- `files`: the gerbers, BOM and CPL, each with its path, size, modification time and SHA-256.
- `defaultedOptions`: each option the config left out, with the default sent for it, for a service option the one JLCPCB's service list marks and for a PCBA advanced option the one its list marks for the PCBA type, unless the order forced another value. With Impedance Control ±10%, `pcb.confirm_production_file` is `true` and `pcb.production_file_auto_confirm` `false`, as the form's click on ±10% sets them.
- `forcedOptions`: each option the config left out that the last quote or the board's finish forced to a value other than its default, with the value sent: below 4 layers `pcb.electrical_test`, by the order type; `pcb.appearance_quality`, `pcb.paper_between_pcbs` and `pcb.inspection_report`, where JLCPCB's default holds a value the order is not offered; and `pcb.confirm_production_file` and `pcb.production_file_auto_confirm`, once the quoted total reaches JLCPCB's production file threshold; and on an FR-4 board with HASL(with lead), the PCBA advanced option the finish forces, where its choice differs from the list's default. A forced `pcb.production_file_auto_confirm` did not apply to the config when its production file was not confirmed.
- `warnings`: outputs older than the board or its schematic, unsaved KiCad edits to either, tips from JLCPCB's order limit check that do not stop the order, fields JLCPCB stores that the CLI does not know (its order form may have changed), stored fields and services that could not be checked against what was sent and belong to no option that changes the board, services JLCPCB stores that the draft did not send, services of JLCPCB's service list the CLI does not know and sent at their default, PCBA advanced items JLCPCB stores that the draft did not send, items of the PCBA advanced list the CLI does not know and sent at their default, PCBA advanced options the draft leaves out because their default does not suit the order or the list lacks them, Blind Slots, Countersink Hole, Backdrill and Need 2D Barcode when the list lacks them and the draft leaves them out, the layer sequence sent, which the read-back cannot check, the stackup code sent, which the read-back returns null, a PCB build time in the draft other than JLCPCB's default for the board, and, when making the draft failed (`step` is `draft`), that the draft at `draftUrl` may not exist.
- `detected`: the layer count and size gerber detection found. The size is that of the gerbers, so for a KiKit panel it is the panel's.
- `layerSequence`: at 4 or more layers, the layer sequence the draft sent: gerber detection's name of each copper file, L1 (top) first. JLCPCB returns the layer sequence in no read, so the read-back cannot check it and adds a warning saying so.
- `orderedSize`: the size the draft orders, `lengthMm` and `widthMm`: the detected size, enlarged by JLCPCB's edge rails when they apply.
- `draftUrl`: the draft's `smt-order` URL.
- `storedOptions`: for each option the config set, that took its default or that the order forced, the fields JLCPCB stored, read back after setting them, for a service option the service's stored entries, and for a PCBA advanced option, its `_remark` key and `pcba.remark` the stored entry of its item. A stored value that differs from the one sent fails the run. So does a stored field that could not be checked against what was sent, if its option changes the board or what is delivered: every required option except `pcba.confirm_parts_placement` and the `_remark` keys. Services are read back by their code and compared on the names of their options, which JLCPCB stores as sent; Inspection Report's reports compare as a set. The read-back may return the plate brand null, which passes: the Material Type and plate brand services check the material. It returns the stackup code null, which passes with a warning. A service stored with another option fails the run, as does a read-back without services. A service the draft sent that the read-back lacks fails the run if its option is required, and is a warning for the other options and for the services the draft sends without an option. PCBA advanced items are read back by their code from the read-back's `smtPersonalService`. An item stored with another choice (compared by the choice's code) or another remark (a null or empty remark being none) fails the run, as does a read-back without the items. An item the draft sent that the read-back lacks fails the run for `pcba.solder_paste`, `pcba.conformal_coating`, `pcba.special_stencil` and `pcba.depanel`, and is a warning for the others.
- `bom`: JLCPCB's line counts and the `problems`: lines that are unmatched, have no part selected, are matched to a part other than the BOM's LCSC number, are short of stock, or have a status the CLI does not know, and CPL designators the BOM does not list ("not in the BOM"), which JLCPCB will not assemble. There is no override: mark a part to leave unplaced as DNP, or leave it out of both the BOM and the CPL, in KiCad. For a shortage, replace the part or order it into Parts Manager and wait for it to arrive.
- `price`: the PCB, assembly and total price in USD (`currency`; the browser converts them to your account's currency), the PCB build time the draft took, and the PCB and assembly build-time options JLCPCB offers for the board, with their prices.
- `step`, `error`: on exit 1, the step that failed and its error.

### Finishing the order in the browser

1. Open `draftUrl` in a browser signed in to the same JLCPCB account. The draft opens at BOM matching.
2. Review the BOM matching, then the component placements.
3. Go on to Quote & Order, which asks for a product description with an HS code, and choose the build time there.
4. Add the order to the cart, and check out and pay from the cart.

The PCB quote page does not load a draft: going back from the draft to it shows the form's own values, and a draft made there carries those instead of the config's. Change `jlcpcb.toml` and run `submit` again instead.

The CLI never adds to the cart, checks out or pays, and never edits placements. The build time is chosen at Quote & Order. An order that needs an option the config does not cover (a base material other than FR-4, Panel by JLCPCB, or service options other than those the CLI sends) is made in the browser from the start.

## Order Structure

JLCPCB groups orders into **batches** (prefixed `W`). A batch may contain multiple orders (e.g., PCB + SMT assembly for the same board). Each order has a type:

| Type | Description |
|------|-------------|
| `pcb` | PCB manufacturing |
| `smt` | SMT assembly |
| `3dp` | 3D printing (JLC3DP) |

## Requirements

- Python 3.14+
- Playwright (only for `jlcpcb-cli login`): the `login` extra
- WeasyPrint (only for `--download` PDF generation): the `pdf` extra
  - Requires system libraries: `brew install pango` (macOS) or `apt install libpango-1.0-0` (Debian/Ubuntu)
