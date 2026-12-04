"""
Live check of the BGT download, through QGIS's own network stack.

Run it from the QGIS Python console (Plugins > Python Console):

    exec(open(r'<path to plugin folder>/tests/qgis_console_bgt.py').read())

It fetches the parking areas of a block of Spijkenisse centre (about
420 x 440 m) from PDOK, nothing is added to any layer, and prints what came
back and what the bay logic makes of it. On 4 December 2026 this gave 102
areas, 98 of which got bays.
"""

import collections
import time

try:
    from Equalyzer import bgt
    from Equalyzer.parking import plan_strip
except ImportError:                      # plugin folder has another name
    import importlib
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bgt = importlib.import_module("bgt")
    plan_strip = importlib.import_module("parking").plan_strip

BOX = (81800.0, 428690.0, 82220.0, 429130.0)     # RD New


def run():
    started = time.time()
    features, stats = bgt.fetch(BOX, bgt.qgis_get)
    seconds = time.time() - started
    print(f"{len(features)} current parking areas in {seconds:.1f} s; {stats}")

    kinds = collections.Counter()
    bays = 0
    for feature in features:
        geom = bgt.geometry_of(feature)
        plan = plan_strip(geom).plan if geom is not None else None
        if plan is None or not plan.ok:
            kinds["left to you"] += 1
            continue
        kinds["two rows" if plan.rows == 2 else plan.orientation] += 1
        bays += plan.count
    print(f"bay plans: {dict(kinds)}; {bays} bays in total")


run()
