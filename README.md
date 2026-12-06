# Equalyzer

A QGIS plugin that splits polygons into equal parts, into parts of a given
area, or into parking bays, and squares the corners of hand-drawn polygons
with one key. In the Netherlands it also fetches the parking areas of the
BGT in the map view, ready to be divided. It works in QGIS 3.16 and later
and in QGIS 4, and in projected as well as geographic coordinate systems.

![Three parking strips divided by Equalyzer](docs/parking-bays.png)

*Three strips as Equalyzer divides them. The orientation and the number of
bays come from the strips themselves; where the ends of a strip are
slanted, the bays follow them.*

## The toolbar

| | Button | What it does |
|---|---|---|
| <img src="icon_area.png" width="28" alt=""> | **Split into Equal Areas** | cuts off parts of a target area, the remainder last |
| <img src="icon_count.png" width="28" alt=""> | **Split into Equal Parts** | cuts a polygon into a number of parts of exactly equal area |
| <img src="icon_bays.png" width="28" alt=""> | **Split into Parking Bays** | divides parking strips into bays, perpendicular or parallel |
| <img src="icon_square.png" width="28" alt=""> | **Square Corners** (Q) | gives the selected polygons right angles |
| <img src="icon_bgt.png" width="28" alt=""> | **Fetch BGT Parking Areas** | puts the BGT parking areas in the map view into your layer (Netherlands) |

The same actions are under *Plugins ▸ Equalyzer*.

## Features

- **Parking bays in one click.** Select one strip or many, or draw a line
  over a single strip. Equalyzer works out whether it holds perpendicular or
  parallel bays and how many, then cuts it across its own axis, following
  slanted ends and bends where the strip has them.
- **BGT parking areas (Netherlands).** One click puts the parking areas of
  the Dutch BGT in the map view into your layer, current versions only,
  selected and ready to be divided.
- **Square corners with one key.** Press **Q** and the selected polygons get
  right angles, the way the Q key works in JOSM.
- **Exactly equal parts.** Cut positions are solved in closed form from the
  polygon's area profile, so parts are equal to within rounding, not
  approximately.
- **Parts of a given area.** Repeated parts of a target size plus a
  remainder.
- **Attributes carried over.** Every part gets all attributes of the polygon
  it came from.
- **Replace in place.** In parking-bay mode the strip can be replaced by its
  bays in its own layer, as one undoable edit that you save yourself.
- **Any coordinate system.** Layers in degrees, Web Mercator or feet are
  measured and cut in metres, so bays are square on the ground.

## Requirements

- QGIS 3.16 or later, or QGIS 4. Developed and tested on QGIS 4.2.
- A polygon layer. Parking-bay mode assumes bay sizes in metres; the layer
  itself may be in any CRS.
- For *Fetch BGT Parking Areas*: internet access to `api.pdok.nl`. The
  request goes through QGIS's own network settings, so a proxy set under
  *Settings ▸ Options ▸ Network* is used.

## Installation

**From a release (recommended).** Download `Equalyzer-<version>.zip` from the
[Releases](https://github.com/jeroenrijsdijk/Equalyzer/releases) page. In
QGIS choose *Plugins ▸ Manage and Install Plugins ▸ Install from ZIP* and
select the file.

**From the repository ZIP.** *Code ▸ Download ZIP* on GitHub gives a folder
named `Equalyzer-main`. Unzip it, rename the folder to `Equalyzer`, zip it
again and install that. Without the rename it still works, but a later
update installs next to it instead of over it.

**From git.** Clone into the plugins folder of your QGIS profile. To find
that folder, choose *Settings ▸ User Profiles ▸ Open Active Profile Folder*
and go into `python/plugins`:

    cd "<profile folder>/python/plugins"
    git clone https://github.com/jeroenrijsdijk/Equalyzer.git

Restart QGIS and tick Equalyzer under *Plugins ▸ Manage and Install
Plugins ▸ Installed*.

QGIS 3 and QGIS 4 keep their plugins in separate profile folders. If you use
both, install Equalyzer in each; otherwise one of them keeps running an older
copy. The *Equalyzer* toolbar should show five buttons (see *The toolbar*);
fewer means an older copy.

## Parking bays

1. Make the parking layer active. Select the strips to divide, or select
   nothing.
2. Press **Split into Parking Bays**. With nothing selected, draw a line
   over the strip you mean; the strip is picked and selected for you.
3. Check the plan and press **Create bays**.

After that the tool you were digitising with is active again, and so is
the parking layer, so you can draw the next strip right away.

### How the bays are worked out

A bay is 5.00 m along the car and 2.50 m across it. The short side of a
strip says which of the two runs along its length:

| Strip depth | Bays | Cut every |
|---|---|---|
| 1.7–3.0 m | parallel, head to tail (langsparkeren) | 5.00 m |
| about 5.0 m (4.0–6.0 m) | perpendicular, side by side (haaksparkeren) | 2.50 m |
| about 10 m (8.0–12.0 m) | two perpendicular rows, nose to nose (kop-aan-kop) | 2.50 m per row |
| anything else | not decided; you choose the orientation | |

The length alone cannot decide this, because a multiple of 5 is also a
multiple of 2.5. Parallel strips may be as narrow as 1.7 m because the BGT
draws them from about 1.8 m kerb to kerb.

A double row is first cut in two along the middle of the block; each half
is then planned as a strip of its own, slanted ends included, so the two
rows need not hold the same number of bays. Only a clean block counts as a
double row: a ragged area 8 to 12 m deep (filling less than 90 % of its
outline) is more likely a small car park and is left to you, unless you
set *Orientation* to perpendicular.

The number of bays follows from the length, but not by plain rounding: a
bay shorter than the minimum is worse than a roomy one. Both neighbouring
counts are tried and the ones whose bays land between the minimum and 1.5
times the nominal size win; the nominal size decides between two that
qualify.

| Strip | Result |
|---|---|
| 17.86 × 2.40 m | 3 bays of 5.95 m, not 4 of 4.47 m |
| 14.40 × 2.40 m | 3 bays of 4.80 m, exactly the minimum |
| 14.20 × 2.40 m | 2 bays of 7.10 m, because 3 would be 4.73 m |
| 17.50 × 5.00 m | 7 bays of 2.50 m |
| 16.50 × 5.00 m | 6 bays of 2.75 m, because 7 would be 2.36 m |

The strip is then divided into that many parts of equal area, so a few
centimetres of drawing slack are spread over all bays instead of left as a
sliver at one end. The length is measured along the middle of the strip
(area ÷ depth), so slanted ends do not squeeze in an extra bay.

### Strips with slanted ends

![A parallelogram strip divided into seven slanted bays](docs/slanted-ends.png)

A perpendicular strip whose two ends are straight, parallel and slanted, a
parallelogram, is divided the way such strips are painted: every bay is the
same parallelogram, with its dividers parallel to the ends.

The width that has to fit a car is the distance between two dividers,
measured square to them, not the stretch of kerb a bay takes up. The bays
are therefore counted on the strip's length square to the ends. A strip
with 20 m of kerb, 5 m deep and ends 30° from square is 20 × cos 30° =
17.32 m across the dividers: 7 bays of 2.47 m, each 5.77 m long along the
divider. Counted along the kerb it would have been 8 bays, only 2.17 m
wide between the dividers.

- Ends that are slanted but not parallel cannot both be followed; such a
  strip is cut square to the kerb and the dialog says so.
- Parallel bays (langsparkeren) are always cut square to the kerb; the
  slanted ends stay with the first and last bay.
- Rounded or ragged ends are not followed; an end counts as straight when
  one edge spans at least 80 % of the depth.
- Angled parking (schuinparkeren) drawn as a parallelogram is handled the
  same way. Below 4 m of kerb-to-kerb depth the dialog cannot tell it from
  parallel parking; set *Orientation* to perpendicular for those strips.

### Curved strips

![A curved strip divided before and after 2.4.0](docs/curved-strip.png)

The depth of a straight strip is its narrowest width. On a curved strip that
width includes the bulge of the bend: a strip 38 m long and 4.4 m deep that
turns 17° measures 5.8 m that way, so its length came out a quarter short
and it got 12 bays of 3.2 m instead of 15 of 2.53 m.

A strip whose narrowest width is clearly more than its real depth is
therefore measured along its two long sides:

- The **depth** is the typical distance between the two sides, so neither
  the bend nor a kerb radius at a corner counts in it; the **length** is
  the area divided by that depth, as for a straight strip.
- The **dividers** each join the two sides at the same fraction of their
  length. On a bend they point at the centre of the bend, so every bay is
  square to the kerb where it stands; the fractions are chosen so that all
  bays have the same area.
- A kink of up to about 45° is followed the same way, and so is a straight
  strip that gets deeper towards one end.

The plan says so: `38.0 x 4.4 m -> 15 perpendicular bays of 2.53 x 4.40 m,
following the curve (17°)`. Straight strips, also with rounded corners or
ends that are a few degrees off square, are measured and cut as before.
What looks like a curve but is not, such as a zigzag outline, a wedge, or a
rounded corner on one side only, is left to the straight measurement.

### The dialog

| Field | Default | Meaning |
|---|---|---|
| Bay length (along the car) | 5.00 m | nominal bay length |
| Shortest acceptable length | 4.80 m | parallel bays are never cut shorter than this if a roomier count exists |
| Bay width (across the car) | 2.50 m | nominal bay width |
| Narrowest acceptable width | 2.40 m | the same for perpendicular bays |
| Orientation | Automatic | force parallel or perpendicular for all selected strips, for instance when the depth is ambiguous |
| What to do with the result | Collect in Split Parts | or replace the strip in its own layer |

Below the fields the dialog lists the plan per strip, such as
`17.86 x 2.40 m -> 3 parallel bays of 5.95 x 2.40 m` or
`20.0 x 5.0 m -> 7 perpendicular bays of 2.47 x 5.77 m, along the slanted
ends (30°)`, and flags:

- bays that come out more than 15 % off the nominal size, or a length for
  which no number of bays respects the minimum;
- a depth that fits no row of bays, with the depths that would;
- slanted ends that are not parallel;
- a curved double row, which is left to you;
- a strip that fills less than 90 % of its bounding rectangle (or, with
  slanted ends that are followed, of its bounding parallelogram) and is not
  a curve Equalyzer can follow, which means a sharp corner or a ragged
  outline.

All values are remembered between sessions.

## BGT parking areas (Netherlands)

The BGT (Basisregistratie Grootschalige Topografie) draws every parking
strip as a road part with function *parkeervlak*. **Fetch BGT Parking
Areas** gets those for the map view from PDOK and puts them into the active
layer:

1. Make your parking layer active and zoom to a street or neighbourhood.
2. Press **Fetch BGT Parking Areas**. The new areas are added and selected.
3. Delete what you do not need, and divide the rest with *Split into
   Parking Bays*, for instance with *Replace in own layer*.

What it takes care of:

- **Current versions only.** Without a date PDOK also returns ended
  versions of an area, lying on top of the current one; in a test street
  in Spijkenisse that was nearly a third of everything. The request asks for the
  state of today, and anything ended that still comes back is dropped.
- **RD New.** Areas are fetched in EPSG:28992, the BGT's own coordinates,
  and transformed only if your layer uses another CRS.
- **Lighter outlines.** A BGT outline has a point wherever a neighbouring
  object meets it, often over a hundred for a plain strip. Points within
  1 cm of a straight line are dropped; the shape stays the same.
- **No doubles.** If your layer has a text field `lokaal_id`, areas whose
  id is already there are skipped. Bays cut from an area inherit its id,
  so a street you have done is not fetched again.
- **Your layer stays as it is.** Text fields whose name matches a BGT
  property (`lokaal_id`, `functie`, `fysiek_voorkomen`, `bronhouder`, ...)
  are filled in; no fields are added. Everything goes into the edit buffer
  as one step: Ctrl+Z takes it back, and saving is up to you.
- **Large views in pieces.** The view is fetched in tiles of 400 × 400 m;
  a tile PDOK finds too heavy is asked for again in quarters. At most about
  6.5 km² is fetched at once; zoom in for more.

The data come from PDOK under CC0. The BGT covers the Netherlands only;
elsewhere the button says so and does nothing.

## Square corners

Select one or more polygons and press **Square Corners**, or **Q**. Only the
selected polygons change. A strip you drew by hand gets right angles, and
can go straight on to *Split into Parking Bays*.

- It uses QGIS's own *Orthogonalize*: corners within 15° of a right angle,
  or of a straight line, are squared. Corners further off are left as they
  are, so the slanted ends of a parallelogram strip stay slanted.
- The right angles are right on the ground, also for a layer in degrees or
  Web Mercator; see *Coordinate systems*.
- The change goes into the layer's edit buffer as one step: **Ctrl+Z**
  takes it back, *Save Layer Edits* keeps it. Edit mode is switched on if
  it was off; Equalyzer never saves the layer.
- Only the selected polygons move. A neighbour that shared their corners
  does not move along, so check for gaps or overlaps where polygons touch.
- The 15° can be changed with the `squareTolerance` setting, for instance
  from the Python console:
  `QSettings().setValue("Equalyzer/squareTolerance", 10)`.

**The Q shortcut.** At startup Equalyzer only takes Q when nothing else in
QGIS uses it. If Q is taken, the button has no shortcut and its tooltip says
so. Either way you can set or change it under *Settings ▸ Keyboard
Shortcuts*; search for *Square Corners*. Like every single-key shortcut, Q
does nothing while you type in a text field.

## Equal parts and equal areas

**Split into Equal Parts** cuts a polygon into a number of parts of exactly
equal area. **Split into Equal Areas** cuts off parts of a target area,
with the remainder as the last part.

1. Select one or more polygons, or select nothing and let the direction
   line pick one.
2. Start the action and set *Number of parts* or *Target area per part*.
3. **Draw Direction Line…**: click two points. Cuts run parallel to this
   line. It snaps to vertices.
4. Optionally **Pick Starting Side…**: click inside the polygon on the side
   where numbering should start. Without it, numbering starts at the left
   or bottom.
5. **Preview** shows the parts on the map with their areas, **Apply**
   creates them.

*Precision* (1–5) only matters for concave polygons that straight cuts would
break into separate pieces; see *How the splitting works*. Higher values
give more even parts and take longer.

![Equal parts in the original plugin](screencapture.gif)

*The animation shows the original version of the plugin; the dialog has
changed since, the principle has not.*

## Picking a polygon with the line

When nothing is selected, the polygon the line runs through over the
greatest length is picked and selected in the layer, so you see what was
chosen before anything happens. Ties go to the smaller polygon. Redrawing
the line over another polygon picks that one instead. If the line crosses
nothing, the polygon under its first point is used. An existing selection
always wins, which is how you split several polygons at once.

While you draw, Equalyzer switches vertex snapping on for its own line only;
your snapping settings are back as they were once the line is drawn.

## Output

Parts go to a temporary layer named `Split Parts – <source layer>`. Later
splits of the same source layer are added to the same layer, so a session's
work stays together. The layer is recognised by a hidden property, so
renaming it is fine. Use *Make Permanent* on it to keep it outside the
project.

| Field | Content |
|---|---|
| `source_fid` | feature id of the polygon the part came from |
| `part_id` | 1, 2, 3 … per source polygon |
| `area_val` | area in the project's area unit |
| `area_txt` | the same as text, used for the labels |
| all source fields | copied from the source polygon |

A source field whose name clashes with one of the first four gets a `src_`
prefix. The source layer's primary key (such as a GeoPackage `fid`) is not
copied; `source_fid` holds it.

### Replacing the strip in its own layer

In parking-bay mode, *Replace the original in this layer with the bays*
writes the bays into the strip's own layer and removes the strip:

- the bays get all of the strip's attributes, except fields the data
  provider fills itself, such as a GeoPackage `fid`;
- they are converted to the layer's geometry type (single or multi, with Z
  or M if the layer has them);
- a strip that holds only one bay is left as it is;
- Equalyzer never saves the layer. The change goes into the edit buffer as
  one step: **Ctrl+Z** takes the whole split back, **Save Layer Edits**
  keeps it. Edit mode is switched on if it was off.

## Coordinate systems

Angles and distances only mean something in coordinates that are ground
metres. In degrees they are not: at 52° north a degree of longitude covers
62 % of the ground distance of a degree of latitude, so a right angle in the
coordinates is not a right angle on the ground. Web Mercator (EPSG:3857)
keeps angles but stretches lengths by 1/cos(latitude), 1.6 times in the
Netherlands, and a CRS in feet measures bays in the wrong unit.

Equalyzer therefore compares a short segment's length in the coordinates
with its length on the ellipsoid. If they differ by more than half a
percent, each feature is transformed into the UTM zone of the data, measured
and cut there, and transformed back; a direction you drew is converted with
it. Projected metric systems such as RD New (EPSG:28992) and UTM pass the
check and are used as they are.

Areas follow the project's ellipsoid setting (*Project ▸ Properties ▸
General*). When that is *None* but the layer's coordinates are not ground
metres, an ellipsoid is used anyway, so labels never show square degrees or
inflated Mercator areas.

## How the splitting works

After rotating the polygon so the cuts are horizontal, the width of a
cross-section is linear between consecutive vertex heights. The area below
a cut is therefore piecewise quadratic, and every cut position is one
closed-form solve instead of a search. Parts are produced by intersecting
the polygon with band polygons, which tile the plane, so the parts always
add up to the original. If areas are measured on the ellipsoid, the cuts
are refined with a few Newton steps using dA/dy = width(y), keeping the best
result.

When a straight cut would leave a part in separate pieces, such as a
U-shape cut across its arms, that polygon is handed to a connected
partitioner instead. Its parts are close to equal rather than exact, and
the result message says so. Drawing the direction line along the arms
usually avoids it.

For parking strips the axis is the direction in which the strip is
narrowest, found on its convex hull. The minimum-width strip around a
convex shape always lies flush with one of its edges, so trying every hull
edge is enough; for a parking strip that edge is the kerb. The ends are the
hull edges on either side that span most of the depth; when both are
straight and within 3° of each other, the cuts follow them.

## Settings

Stored with QGIS's own settings, under `Equalyzer/`:

| Key | Content |
|---|---|
| `bayLength`, `bayWidth` | nominal bay size |
| `minBayLength`, `minBayWidth` | minimum bay size |
| `bayOutput` | `collect` or `replace` |
| `squareTolerance` | how far off square a corner may be and still be squared, in degrees (default 15) |
| `precision` | precision for concave polygons, 1–5 |
| `dialogGeometry` | size and position of the dialog |
| `debug` | log every step, see *Diagnostics* |

## Tips

**Keep BGT areas from coming in twice.** Give your parking layer a text
field `lokaal_id` before you fetch from the BGT. *Fetch BGT Parking Areas*
then skips areas that are already there, and the bays cut from an area
inherit its id, so a street you have done is not fetched again. Without the
field, fetching two overlapping views adds the shared strips twice, and
after splitting every bay lies twice on top of itself.

**Find bays that lie twice.** Set the layer's fill to 50 % opacity: doubled
bays show darker. To select them all, use *Select by Expression* with

    count($id, group_by := geom_to_wkt($geometry, 3)) > 1

which selects both copies of every bay that has an exact twin. To remove
only the extra copies, switch on editing, select with

    $id <> minimum($id, group_by := geom_to_wkt($geometry, 3))

and delete the selection. Of each group the bay with the lowest id stays;
it is one step, so Ctrl+Z takes it back. These expressions find exact
copies, the kind that comes from adding something twice. For polygons that
are almost but not quite equal, *Processing ▸ Delete duplicate geometries*
is more lenient; it writes a new layer instead of changing yours.

## Known limitations

- Angled parking in a strip that is not a parallelogram, for instance with
  square ends, is not recognised: it is cut square to the kerb every 2.5 m.
- A strip is followed round a bend or a kink of up to about 45° at one
  point; a sharper corner (an L-shaped strip) is not, so split it at the
  corner. Two rows nose to nose along a curve are not divided
  automatically either: split them along the middle first.
- A short curved strip, less than about three times as long as it is deep,
  is measured straight. The bend hardly matters there.
- The metric work frame uses UTM, which is undefined beyond 84° north or
  south; there the layer's own coordinates are used.

## Development

    Equalyzer/
    ├── __init__.py            QGIS entry point
    ├── polygon_splitter.py    plugin, dialogs, map tools, apply path
    ├── equal_parts.py         exact equal-area slicer
    ├── parking.py             strip axis and bay planning
    ├── bgt.py                 fetching BGT parking areas from PDOK
    ├── metadata.txt           plugin metadata and changelog
    ├── icon_*.png             toolbar icons
    ├── docs/                  images for this README
    └── tests/                 unit tests and QGIS stubs
        └── data/              real BGT parking areas used by the tests

`equal_parts.py`, `parking.py` and `bgt.py` have pure-Python cores that are
tested without QGIS; `bgt.py` takes the HTTP call as an argument, so its
tests run against a stand-in for PDOK. Everything that depends on a QGIS
version sits in one compatibility block at the top of `polygon_splitter.py`.

### Tests

    pip install shapely PyQt6
    python -m unittest discover -s tests -v

Run this from the plugin folder. Shapely serves as ground truth; QGIS is not
needed. `test_engine.py` imports the plugin itself against a stubbed QGIS
and needs PyQt6 or PyQt5; without either it is skipped. `test_bgt.py` runs
the BGT download against a stand-in for PDOK (`fake_pdok.py`) that serves
ten real parking areas from Spijkenisse, `tests/data/bgt_parkeervlakken.json`
(PDOK, CC0).

The stubs model the QGIS API as the plugin uses it, so they catch logic
errors but not differences between QGIS versions. Inside QGIS,
`tests/qgis_console_check.py` runs the real engine on synthetic polygons,
and `tests/qgis_console_bgt.py` fetches a block of Spijkenisse from PDOK
through QGIS's own network stack and prints what the bay logic makes of it;
the instructions are at the top of each file.

### Diagnostics

Every step of a split can be logged to the *Equalyzer* tab of the Log
Messages panel. Enable it from the QGIS Python console and reload the
plugin:

    from qgis.PyQt.QtCore import QSettings
    QSettings().setValue("Equalyzer/debug", True)

Errors always go to that panel with a full traceback.

### Making a release

Raise `version` in `metadata.txt`, add a changelog entry there, commit, and
build the ZIP with the folder name QGIS expects:

    git archive --format=zip --prefix=Equalyzer/ -o Equalyzer-<version>.zip HEAD

Attach that file to a GitHub release.

## Changelog

The changelog is kept in `metadata.txt`, so the QGIS plugin manager shows it
too.

## Issues and contact

Report problems at https://github.com/jeroenrijsdijk/Equalyzer/issues, or
mail Jay at jri@rvmk.nl. When a split goes wrong, the *Equalyzer* tab of the
Log Messages panel usually says why; please include it.

## Credits and licence

This is a fork of Equalyzer by Abel Koszeghy
(https://github.com/danzig666/Equalyzer), maintained by Jay. The fork
rewrote the splitting engine and added QGIS 4 support, parking-bay mode
(with slanted ends, double rows and curved strips), Square Corners and
fetching BGT parking areas. MIT licence, see `LICENSE`.

## In het kort

Equalyzer is een QGIS-plugin die vlakken in gelijke delen knipt, en
parkeerstroken in losse parkeervakken. Selecteer een strook of trek er een
lijn overheen, druk op *Split into Parking Bays*: de plugin ziet aan de
diepte of het om haaks- of langsparkeren gaat, bepaalt het aantal vakken
met een minimummaat (standaard 4,80 × 2,40 m) en knipt haaks op de strook,
of langs de schuine kopse kanten als de strook een parallellogram is. Een
strook met een bocht wordt langs de bocht gemeten en als een waaier
geknipt, met elke scheidingslijn haaks op de stoeprand.
De vakken nemen alle attributen van de strook over en kunnen de strook in de
eigen laag vervangen, als één stap die je met Ctrl+Z terugdraait. Met de
knop *Square Corners*, of de toets Q zoals in JOSM, krijgen de geselecteerde
vlakken eerst rechte hoeken. *Fetch BGT Parking Areas* haalt de
parkeervlakken uit de BGT voor het kaartbeeld op, alleen de huidige versies,
en zet ze geselecteerd in de actieve laag; geef die laag een tekstveld
`lokaal_id`, dan komt er niets dubbel in. Smalle langsparkeerstroken vanaf
1,7 m en blokken van twee rijen kop-aan-kop worden herkend. Werkt in
RD, in WGS84 en in Web Mercator.
