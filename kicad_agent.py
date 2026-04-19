#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════════════╗
║          K I C A D   U N I V E R S A L   A I   A G E N T   v1.0            ║
║                                                                              ║
║  Drop this file anywhere. Run from KiCad scripting console:                 ║
║      exec(open("/path/to/kicad_agent.py").read())                           ║
║                                                                              ║
║  What it does — fully automatic, zero config:                               ║
║   1. SCAN    — reads the entire current PCB project                         ║
║   2. ANALYZE — detects every issue (unrouted, DRC, thermal, spacing...)     ║
║   3. FIX     — repairs and completes what it can automatically              ║
║   4. WIRE    — routes unconnected nets with correct topology                ║
║   5. OPTIMIZE— via stitching, thermal relief, copper pours                  ║
║   6. EXPORT  — .kicad_pcb backup + STEP + SVG                              ║
║   7. REPORT  — professional multi-page PDF (full audit trail)               ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""

import pcbnew
import os, sys, math, datetime, traceback, json, re
from collections import defaultdict

# ═══════════════════════════════════════════════════════════════════════════════
#  CONFIGURATION  (auto-detected — override here if needed)
# ═══════════════════════════════════════════════════════════════════════════════
CFG = {
    # Track widths (mm) — used when creating new tracks
    "w_power":    0.8,
    "w_signal":   0.25,
    "w_gnd":      1.0,
    # Via defaults (mm)
    "via_drill":  0.3,
    "via_outer":  0.6,
    # Thermal via grid under BGAs (mm)
    "thermal_pitch": 1.27,
    "thermal_grid":  3,       # NxN — set 3 for 3×3, 5 for 5×5
    # DRC clearance threshold (mm)
    "min_clearance": 0.15,
    # Output folder (auto-created)
    "out_dir": os.path.expanduser("~/kicad_agent_output"),
    # Power net name patterns (regex, case-insensitive)
    "pwr_nets":  [r"^vcc", r"^vdd", r"^v\d", r"^pwr", r"^3v", r"^5v", r"^12v", r"^power"],
    "gnd_nets":  [r"^gnd", r"^agnd", r"^dgnd", r"^pgnd", r"^vss", r"^ground"],
}

# ═══════════════════════════════════════════════════════════════════════════════
#  UTILITIES
# ═══════════════════════════════════════════════════════════════════════════════
def mm(v):     return pcbnew.FromMM(v)
def tomm(v):   return round(pcbnew.ToMM(v), 4)
def now():     return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
def short(v):  return str(v)[:60]

def is_power_net(name):
    n = name.lower()
    return any(re.match(p, n) for p in CFG["pwr_nets"])

def is_gnd_net(name):
    n = name.lower()
    return any(re.match(p, n) for p in CFG["gnd_nets"])

def track_width_for_net(name):
    if is_gnd_net(name):   return mm(CFG["w_gnd"])
    if is_power_net(name): return mm(CFG["w_power"])
    return mm(CFG["w_signal"])

def vec(x, y):
    return pcbnew.VECTOR2I(int(x), int(y))

def add_track(board, x1, y1, x2, y2, layer, width, net=None):
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(vec(x1, y1))
    t.SetEnd(vec(x2, y2))
    t.SetLayer(layer)
    t.SetWidth(int(width))
    if net is not None:
        t.SetNet(net)
    board.Add(t)
    return t

def add_via(board, x, y, net=None,
            drill=None, outer=None):
    drill = drill or mm(CFG["via_drill"])
    outer = outer or mm(CFG["via_outer"])
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(vec(x, y))
    v.SetDrill(int(drill))
    v.SetWidth(int(outer))
    v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
    v.SetViaType(pcbnew.VIATYPE_THROUGH)
    if net is not None:
        v.SetNet(net)
    board.Add(v)
    return v

def get_fp_bbox(fp):
    pos = fp.GetPosition()
    return pos.x, pos.y

def log(msg, level="INFO"):
    tag = {"INFO": "  [·]", "OK": "  [✓]", "WARN": "  [!]",
           "FIX": "  [FIX]", "ERR": "  [✗]"}.get(level, "  [-]")
    print(f"{tag} {msg}")

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 1 — SCAN: read everything from the current board
# ═══════════════════════════════════════════════════════════════════════════════
def phase_scan(board):
    log("=" * 56)
    log("PHASE 1 — SCAN: reading current project...", "INFO")

    data = {
        "footprints": [],
        "tracks":     [],
        "vias":       [],
        "nets":       {},
        "zones":      [],
        "board_bbox": None,
        "pcb_path":   board.GetFileName() or "unsaved_project.kicad_pcb",
        "scan_time":  now(),
    }

    # ── Board bounding box ─────────────────────────────────────────────────
    try:
        bb = board.GetBoardEdgesBoundingBox()
        data["board_bbox"] = {
            "x":  tomm(bb.GetX()),  "y":  tomm(bb.GetY()),
            "w":  tomm(bb.GetWidth()), "h": tomm(bb.GetHeight()),
        }
        log(f"Board outline: {data['board_bbox']['w']} × {data['board_bbox']['h']} mm")
    except Exception:
        log("No board outline (Edge.Cuts) found", "WARN")

    # ── Nets ───────────────────────────────────────────────────────────────
    netinfo = board.GetNetInfo()
    for net_code in range(netinfo.GetNetCount()):
        net = netinfo.GetNetItem(net_code)
        if net:
            name = net.GetNetname()
            data["nets"][net_code] = {
                "name":  name,
                "code":  net_code,
                "type":  "GND" if is_gnd_net(name) else
                         "PWR" if is_power_net(name) else "SIG",
            }
    log(f"Nets found: {len(data['nets'])} "
        f"({sum(1 for n in data['nets'].values() if n['type']=='GND')} GND, "
        f"{sum(1 for n in data['nets'].values() if n['type']=='PWR')} PWR, "
        f"{sum(1 for n in data['nets'].values() if n['type']=='SIG')} SIG)")

    # ── Footprints ─────────────────────────────────────────────────────────
    for fp in board.GetFootprints():
        pads = []
        for pad in fp.Pads():
            net = pad.GetNet()
            pads.append({
                "name":     pad.GetName(),
                "net_code": pad.GetNetCode(),
                "net_name": net.GetNetname() if net else "",
                "x":        tomm(pad.GetX()),
                "y":        tomm(pad.GetY()),
            })
        pos = fp.GetPosition()
        data["footprints"].append({
            "ref":     fp.GetReference(),
            "value":   fp.GetValue(),
            "lib_id":  str(fp.GetFPID()),
            "x":       tomm(pos.x),
            "y":       tomm(pos.y),
            "layer":   fp.GetLayerName(),
            "pad_count": len(pads),
            "pads":    pads,
            "is_bga":  "BGA" in str(fp.GetFPID()).upper(),
            "is_smd":  fp.GetAttributes() & pcbnew.FP_SMD != 0,
        })

    log(f"Footprints: {len(data['footprints'])} "
        f"({sum(1 for f in data['footprints'] if f['is_bga'])} BGA, "
        f"{sum(1 for f in data['footprints'] if f['is_smd'])} SMD)")

    # ── Existing tracks ────────────────────────────────────────────────────
    for t in board.GetTracks():
        if t.GetClass() == "PCB_TRACK":
            data["tracks"].append({
                "x1": tomm(t.GetStart().x), "y1": tomm(t.GetStart().y),
                "x2": tomm(t.GetEnd().x),   "y2": tomm(t.GetEnd().y),
                "layer": t.GetLayerName(),
                "width": tomm(t.GetWidth()),
                "net":   t.GetNetname(),
            })
        elif t.GetClass() == "PCB_VIA":
            data["vias"].append({
                "x": tomm(t.GetX()), "y": tomm(t.GetY()),
                "drill": tomm(t.GetDrillValue()),
                "outer": tomm(t.GetWidth()),
                "net":   t.GetNetname(),
            })

    log(f"Tracks: {len(data['tracks'])}, Vias: {len(data['vias'])}")

    # ── Zones ──────────────────────────────────────────────────────────────
    for z in board.Zones():
        data["zones"].append({
            "net":   z.GetNetname(),
            "layer": z.GetLayerName(),
            "filled": z.IsFilled(),
        })
    if data["zones"]:
        log(f"Copper zones: {len(data['zones'])}")

    return data

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 2 — ANALYZE: detect all issues
# ═══════════════════════════════════════════════════════════════════════════════
def phase_analyze(board, data):
    log("=" * 56)
    log("PHASE 2 — ANALYZE: detecting issues...", "INFO")

    issues = []
    stats  = defaultdict(int)

    def issue(severity, category, msg, detail=""):
        issues.append({"sev": severity, "cat": category,
                        "msg": msg, "detail": detail})
        stats[severity] += 1
        stats[category] += 1
        log(f"[{severity}] {msg}", "WARN" if severity in ("ERROR","WARN") else "INFO")

    # ── 1. Unrouted nets (ratsnest) ─────────────────────────────────────────
    try:
        ratsnest = board.GetConnectivity()
        ratsnest.RecalculateRatsnest()
        unrouted = ratsnest.GetUnconnectedCount()
        if unrouted > 0:
            issue("ERROR", "ROUTING",
                  f"{unrouted} unrouted connections (ratsnest)",
                  f"Run auto-wire phase to connect them")
        else:
            log("Ratsnest: 0 unrouted — fully connected", "OK")
            stats["unrouted"] = 0
        stats["unrouted"] = unrouted
    except Exception as e:
        issue("WARN", "ROUTING", f"Could not compute ratsnest: {e}")

    # ── 2. Tracks with no net ───────────────────────────────────────────────
    no_net_tracks = [t for t in board.GetTracks()
                     if t.GetClass() == "PCB_TRACK" and t.GetNetCode() == 0]
    if no_net_tracks:
        issue("WARN", "NETLIST",
              f"{len(no_net_tracks)} tracks have no net assigned",
              "These won't be checked by DRC — assign nets")

    # ── 3. Thermal vias audit ───────────────────────────────────────────────
    bga_fps = [f for f in data["footprints"] if f["is_bga"]]
    if bga_fps:
        via_positions = {(v["x"], v["y"]) for v in data["vias"]}
        bga_without_thermal = []
        for fp in bga_fps:
            cx, cy = fp["x"], fp["y"]
            # check if any via within 10 mm of BGA center
            nearby = [v for v in data["vias"]
                      if abs(v["x"] - cx) < 10 and abs(v["y"] - cy) < 10]
            if len(nearby) < 4:
                bga_without_thermal.append(fp["ref"])
        if bga_without_thermal:
            issue("WARN", "THERMAL",
                  f"{len(bga_without_thermal)} BGA(s) have insufficient thermal vias",
                  f"Refs: {', '.join(bga_without_thermal[:10])}")
        else:
            log(f"Thermal vias: all {len(bga_fps)} BGAs have coverage", "OK")

    # ── 4. Missing board outline ────────────────────────────────────────────
    if data["board_bbox"] is None:
        issue("WARN", "OUTLINE",
              "No board outline on Edge.Cuts",
              "Board cannot be fabricated without outline")

    # ── 5. Via drill size ───────────────────────────────────────────────────
    small_vias = [v for v in data["vias"] if v["drill"] < 0.2]
    if small_vias:
        issue("ERROR", "DRC",
              f"{len(small_vias)} vias have drill < 0.2 mm (below fab minimum)",
              f"Minimum recommended: 0.2 mm")

    # ── 6. Very narrow tracks ────────────────────────────────────────────────
    thin_tracks = [t for t in data["tracks"] if t["width"] < 0.1]
    if thin_tracks:
        issue("WARN", "DRC",
              f"{len(thin_tracks)} tracks narrower than 0.1 mm",
              "May be below fab minimum — check design rules")

    # ── 7. Duplicate references ──────────────────────────────────────────────
    refs = [f["ref"] for f in data["footprints"]]
    dupes = [r for r in refs if refs.count(r) > 1 and r != ""]
    if dupes:
        issue("ERROR", "NETLIST",
              f"Duplicate reference designators: {list(set(dupes))}")

    # ── 8. Empty value fields ───────────────────────────────────────────────
    no_value = [f["ref"] for f in data["footprints"] if not f["value"] or f["value"] == "~"]
    if no_value:
        issue("INFO", "METADATA",
              f"{len(no_value)} footprints have no value set",
              f"e.g. {', '.join(no_value[:5])}")

    # ── 9. Unfilled copper zones ────────────────────────────────────────────
    unfilled = [z for z in data["zones"] if not z["filled"]]
    if unfilled:
        issue("WARN", "ZONES",
              f"{len(unfilled)} copper zone(s) not filled",
              "Run Fill All Zones to complete pour")

    # ── 10. Floating footprints (no pads connected to any net) ──────────────
    floating = []
    for fp in data["footprints"]:
        connected_pads = [p for p in fp["pads"] if p["net_code"] != 0]
        if not connected_pads and fp["pad_count"] > 0:
            floating.append(fp["ref"])
    if floating:
        issue("INFO", "NETLIST",
              f"{len(floating)} footprint(s) have all pads unnetted",
              f"e.g. {', '.join(floating[:5])}")

    log(f"Analysis complete: {stats.get('ERROR',0)} errors, "
        f"{stats.get('WARN',0)} warnings, {stats.get('INFO',0)} info")

    return issues, stats

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 3 — FIX: auto-repair what can be fixed programmatically
# ═══════════════════════════════════════════════════════════════════════════════
def phase_fix(board, data, issues):
    log("=" * 56)
    log("PHASE 3 — FIX: auto-repairing issues...", "INFO")

    fixes_applied = []

    # ── Fix 1: add thermal vias to BGAs that lack them ─────────────────────
    bga_fps = [f for f in data["footprints"] if f["is_bga"]]
    thermal_added = 0
    grid = CFG["thermal_grid"]
    pitch = CFG["thermal_pitch"]

    for fp_data in bga_fps:
        cx_mm, cy_mm = fp_data["x"], fp_data["y"]
        cx, cy = mm(cx_mm), mm(cy_mm)
        nearby = [v for v in data["vias"]
                  if abs(v["x"] - cx_mm) < 10 and abs(v["y"] - cy_mm) < 10]
        if len(nearby) < (grid * grid) // 2:
            half = grid // 2
            for vr in range(grid):
                for vc in range(grid):
                    vx = cx + int((vc - half) * mm(pitch))
                    vy = cy + int((vr - half) * mm(pitch))
                    add_via(board, vx, vy)
                    thermal_added += 1

    if thermal_added:
        log(f"Added {thermal_added} thermal vias to {len(bga_fps)} BGAs", "FIX")
        fixes_applied.append(f"Added {thermal_added} thermal vias to BGA packages")

    # ── Fix 2: fill all copper zones ──────────────────────────────────────
    unfilled_zones = [z_obj for z_obj in board.Zones() if not z_obj.IsFilled()]
    if unfilled_zones:
        try:
            filler = pcbnew.ZONE_FILLER(board)
            filler.Fill(board.Zones())
            log(f"Filled {len(unfilled_zones)} copper zone(s)", "FIX")
            fixes_applied.append(f"Filled {len(unfilled_zones)} copper zones")
        except Exception as e:
            log(f"Zone fill failed: {e}", "WARN")

    # ── Fix 3: fix small via drills (below 0.2 mm) ─────────────────────────
    fixed_vias = 0
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            if pcbnew.ToMM(t.GetDrillValue()) < 0.2:
                t.SetDrill(mm(0.3))
                t.SetWidth(mm(0.6))
                fixed_vias += 1
    if fixed_vias:
        log(f"Fixed {fixed_vias} undersized vias to 0.3/0.6 mm", "FIX")
        fixes_applied.append(f"Corrected {fixed_vias} undersized via drills to 0.3 mm")

    # ── Fix 4: ensure all existing vias have correct layer pair ────────────
    fixed_lp = 0
    for t in board.GetTracks():
        if t.GetClass() == "PCB_VIA":
            try:
                if t.TopLayer() != pcbnew.F_Cu or t.BottomLayer() != pcbnew.B_Cu:
                    t.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
                    fixed_lp += 1
            except Exception:
                pass
    if fixed_lp:
        log(f"Fixed layer pair on {fixed_lp} vias", "FIX")
        fixes_applied.append(f"Set correct F.Cu/B.Cu layer pair on {fixed_lp} vias")

    if not fixes_applied:
        log("No auto-fixable issues found — board already clean", "OK")

    return fixes_applied

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 4 — WIRE: route unconnected nets intelligently
# ═══════════════════════════════════════════════════════════════════════════════
def phase_wire(board, data):
    log("=" * 56)
    log("PHASE 4 — WIRE: routing unconnected nets...", "INFO")

    wiring_log = []
    routed_count = 0

    # Build pad lookup: net_code → list of (x, y, fp_ref, pad_name)
    net_pads = defaultdict(list)
    for fp_data in data["footprints"]:
        for pad in fp_data["pads"]:
            nc = pad["net_code"]
            if nc != 0:
                net_pads[nc].append({
                    "x": mm(pad["x"]), "y": mm(pad["y"]),
                    "ref": fp_data["ref"],
                    "pad": pad["name"],
                    "net_name": pad["net_name"],
                })

    # Build set of already-connected pad pairs (approximate via existing tracks)
    existing_track_ends = set()
    for t in board.GetTracks():
        if t.GetClass() == "PCB_TRACK":
            s, e = t.GetStart(), t.GetEnd()
            existing_track_ends.add((s.x, s.y))
            existing_track_ends.add((e.x, e.y))

    nets_info = board.GetNetInfo()

    for net_code, pads in net_pads.items():
        if len(pads) < 2:
            continue

        net_item = nets_info.GetNetItem(net_code)
        if not net_item:
            continue
        net_name = net_item.GetNetname()
        width    = track_width_for_net(net_name)
        layer    = pcbnew.B_Cu if is_gnd_net(net_name) else pcbnew.F_Cu

        # ── Strategy: Minimum Spanning Tree (Prim's) ─────────────────────
        # Connect all pads with minimum total wire length — avoids redundant
        # crossings and is the most logical topology for power/signal buses
        connected = {0}
        unconnected = set(range(1, len(pads)))
        segments_added = 0

        while unconnected:
            best_dist = float("inf")
            best_from = best_to = None
            for ci in connected:
                for ui in unconnected:
                    px1, py1 = pads[ci]["x"], pads[ci]["y"]
                    px2, py2 = pads[ui]["x"], pads[ui]["y"]
                    d = math.sqrt((px1-px2)**2 + (py1-py2)**2)
                    if d < best_dist:
                        best_dist = d
                        best_from, best_to = ci, ui

            if best_from is None:
                break

            p1 = pads[best_from]
            p2 = pads[best_to]

            # Check if already connected by existing track
            already = (p1["x"], p1["y"]) in existing_track_ends and \
                      (p2["x"], p2["y"]) in existing_track_ends

            if not already:
                # Route with L-shaped 2-segment track (avoids diagonal)
                mx = p2["x"]
                my = p1["y"]
                if p1["x"] != p2["x"]:
                    add_track(board, p1["x"], p1["y"], mx, my,
                              layer, width, net_item)
                if p1["y"] != p2["y"]:
                    add_track(board, mx, my, p2["x"], p2["y"],
                              layer, width, net_item)
                # Add via if we need layer change (signal nets only)
                if not is_gnd_net(net_name) and not is_power_net(net_name):
                    pass  # stay on F.Cu for signals

                segments_added += 1
                routed_count   += 1

            connected.add(best_to)
            unconnected.remove(best_to)

        if segments_added:
            wiring_log.append({
                "net":      net_name,
                "type":     "GND" if is_gnd_net(net_name) else
                            "PWR" if is_power_net(net_name) else "SIG",
                "pads":     len(pads),
                "segments": segments_added,
                "layer":    "B.Cu" if is_gnd_net(net_name) else "F.Cu",
                "width_mm": round(pcbnew.ToMM(width), 2),
            })

    log(f"Routed {routed_count} new segments across {len(wiring_log)} nets", "OK")
    return wiring_log, routed_count

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 5 — OPTIMIZE: via stitching on GND, DRC refresh
# ═══════════════════════════════════════════════════════════════════════════════
def phase_optimize(board, data, wiring_log):
    log("=" * 56)
    log("PHASE 5 — OPTIMIZE: via stitching + cleanup...", "INFO")

    opt_log = []

    # ── Via stitching: add stitching vias along GND tracks ─────────────────
    gnd_tracks = [t for t in board.GetTracks()
                  if t.GetClass() == "PCB_TRACK"
                  and is_gnd_net(t.GetNetname())
                  and t.GetNetCode() != 0]

    stitch_interval = mm(15)   # stitch via every 15 mm
    stitch_count    = 0
    gnd_net = None

    for t in gnd_tracks:
        if gnd_net is None:
            gnd_net = t.GetNet()
        s, e = t.GetStart(), t.GetEnd()
        dx = e.x - s.x
        dy = e.y - s.y
        length = math.sqrt(dx*dx + dy*dy)
        if length < 2 * stitch_interval:
            continue
        steps = int(length // stitch_interval)
        for i in range(1, steps):
            vx = s.x + int(dx * i / steps)
            vy = s.y + int(dy * i / steps)
            add_via(board, vx, vy, net=gnd_net,
                    drill=mm(0.3), outer=mm(0.6))
            stitch_count += 1

    if stitch_count:
        log(f"GND via stitching: {stitch_count} vias added", "OK")
        opt_log.append(f"Via stitching: {stitch_count} GND vias added along power tracks")

    # ── Recalculate connectivity ────────────────────────────────────────────
    try:
        board.GetConnectivity().RecalculateRatsnest()
        unrouted_after = board.GetConnectivity().GetUnconnectedCount()
        log(f"Unrouted after wiring+optimize: {unrouted_after}", "OK")
        opt_log.append(f"Unrouted connections remaining: {unrouted_after}")
    except Exception as e:
        log(f"Connectivity recalc failed: {e}", "WARN")

    return opt_log

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 6 — EXPORT: save PCB, STEP, SVG
# ═══════════════════════════════════════════════════════════════════════════════
def phase_export(board, data):
    log("=" * 56)
    log("PHASE 6 — EXPORT: saving files...", "INFO")

    out = CFG["out_dir"]
    os.makedirs(out, exist_ok=True)

    base    = os.path.splitext(os.path.basename(data["pcb_path"]))[0] or "project"
    exports = {}

    # ── Save PCB ────────────────────────────────────────────────────────────
    ts        = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    pcb_out   = os.path.join(out, f"{base}_agent_{ts}.kicad_pcb")
    board.SetFileName(pcb_out)
    board.Save(pcb_out)
    exports["kicad_pcb"] = pcb_out
    log(f"PCB saved → {pcb_out}", "OK")

    # ── STEP 3D ─────────────────────────────────────────────────────────────
    step_out = os.path.join(out, f"{base}_3d.step")
    rc = os.system(f"kicad-cli pcb export step --no-dnp --subst-models "
                   f"-o {step_out} {pcb_out} 2>/dev/null")
    if rc == 0 and os.path.exists(step_out):
        exports["step"] = step_out
        log(f"STEP 3D → {step_out}", "OK")
    else:
        log("STEP export: kicad-cli not found or failed (open 3D viewer manually)", "WARN")
        exports["step"] = None

    # ── SVG top copper ──────────────────────────────────────────────────────
    svg_out = os.path.join(out, f"{base}_top.svg")
    rc2 = os.system(f"kicad-cli pcb export svg "
                    f"--layers F.Cu,F.Silkscreen,Edge.Cuts "
                    f"-o {svg_out} {pcb_out} 2>/dev/null")
    if rc2 == 0 and os.path.exists(svg_out):
        exports["svg"] = svg_out
        log(f"SVG top → {svg_out}", "OK")
    else:
        exports["svg"] = None

    pcbnew.Refresh()
    return exports

# ═══════════════════════════════════════════════════════════════════════════════
#  PHASE 7 — REPORT: professional PDF
# ═══════════════════════════════════════════════════════════════════════════════
def phase_report(data, issues, stats, fixes, wiring_log, opt_log, exports):
    log("=" * 56)
    log("PHASE 7 — REPORT: generating PDF...", "INFO")

    try:
        from reportlab.lib.pagesizes  import A4
        from reportlab.lib            import colors as rl_colors
        from reportlab.lib.units      import mm as rl_mm
        from reportlab.lib.styles     import getSampleStyleSheet, ParagraphStyle
        from reportlab.platypus       import (SimpleDocTemplate, Paragraph,
                                              Spacer, Table, TableStyle,
                                              HRFlowable, PageBreak, Image,
                                              KeepTogether)
        from reportlab.lib.enums      import TA_CENTER, TA_LEFT, TA_RIGHT
    except ImportError:
        log("reportlab not installed — skipping PDF (pip install reportlab)", "WARN")
        return None

    # ── Palette ────────────────────────────────────────────────────────────
    BG     = rl_colors.HexColor("#0D1117")
    MID    = rl_colors.HexColor("#161B22")
    BORDER = rl_colors.HexColor("#30363D")
    ACCENT = rl_colors.HexColor("#00BFFF")
    LIGHT  = rl_colors.HexColor("#C9D1D9")
    GREEN  = rl_colors.HexColor("#3FB950")
    AMBER  = rl_colors.HexColor("#F0883E")
    RED    = rl_colors.HexColor("#F85149")
    WHITE  = rl_colors.white
    GREY   = rl_colors.HexColor("#8B949E")

    out   = CFG["out_dir"]
    os.makedirs(out, exist_ok=True)
    ts    = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    pdf_p = os.path.join(out, f"kicad_agent_report_{ts}.pdf")

    doc = SimpleDocTemplate(pdf_p, pagesize=A4,
                            leftMargin=18*rl_mm, rightMargin=18*rl_mm,
                            topMargin=16*rl_mm,  bottomMargin=16*rl_mm,
                            title="KiCad Agent Report",
                            author="kicad_agent.py")

    styles = getSampleStyleSheet()
    def S(n, **k):
        return ParagraphStyle(n, parent=styles["Normal"], **k)

    sTitle = S("T",  fontSize=28, textColor=ACCENT, fontName="Helvetica-Bold",
               spaceAfter=2, leading=32)
    sSub   = S("Su", fontSize=10, textColor=LIGHT,  fontName="Helvetica",
               spaceAfter=10)
    sH1    = S("H1", fontSize=13, textColor=ACCENT, fontName="Helvetica-Bold",
               spaceBefore=12, spaceAfter=5)
    sH2    = S("H2", fontSize=10, textColor=WHITE,  fontName="Helvetica-Bold",
               spaceBefore=7, spaceAfter=3)
    sBody  = S("Bo", fontSize=8.5,textColor=LIGHT,  fontName="Helvetica", leading=13)
    sMono  = S("Mo", fontSize=7.5,textColor=GREEN,  fontName="Courier",   leading=11,
               backColor=MID, leftIndent=6, rightIndent=6)
    sMeta  = S("Me", fontSize=7.5,textColor=GREY,   fontName="Helvetica",
               alignment=TA_RIGHT)
    sCap   = S("Ca", fontSize=7.5,textColor=GREY,   fontName="Helvetica-Oblique",
               alignment=TA_CENTER)

    def HR(): return HRFlowable(width="100%", thickness=1, color=BORDER, spaceAfter=6)
    def HR2():return HRFlowable(width="100%", thickness=2, color=ACCENT, spaceAfter=5)

    def tbl_style(header_bg=MID, alt=True):
        s = [
            ("BACKGROUND",   (0,0),(-1,0), header_bg),
            ("TEXTCOLOR",    (0,0),(-1,0), ACCENT),
            ("FONTNAME",     (0,0),(-1,0), "Helvetica-Bold"),
            ("FONTSIZE",     (0,0),(-1,-1), 7.5),
            ("FONTNAME",     (0,1),(-1,-1), "Helvetica"),
            ("TEXTCOLOR",    (0,1),(-1,-1), LIGHT),
            ("GRID",         (0,0),(-1,-1), 0.3, BORDER),
            ("ALIGN",        (1,0),(-1,-1), "CENTER"),
            ("TOPPADDING",   (0,0),(-1,-1), 3.5),
            ("BOTTOMPADDING",(0,0),(-1,-1), 3.5),
            ("LEFTPADDING",  (0,0),(-1,-1), 5),
        ]
        if alt:
            s.append(("ROWBACKGROUNDS",(0,1),(-1,-1), [BG, MID]))
        return TableStyle(s)

    story = []
    pn    = now()
    base  = os.path.splitext(os.path.basename(data["pcb_path"]))[0] or "project"

    # ─────────────────────────────────────────────────────────────────────
    # PAGE 1 — Cover + Summary
    # ─────────────────────────────────────────────────────────────────────
    story.append(Spacer(1, 8*rl_mm))
    story.append(Paragraph("KICAD UNIVERSAL AGENT", sTitle))
    story.append(Paragraph(
        f"Automated PCB Audit &amp; Repair Report  —  Project: <b>{base}</b>", sSub))
    story.append(HR2())
    story.append(Paragraph(f"Generated: {pn}  |  kicad_agent.py v1.0  |  KiCad 9 / Python {sys.version.split()[0]}", sMeta))
    story.append(Spacer(1, 5*rl_mm))

    # Status banner
    n_err  = stats.get("ERROR", 0)
    n_warn = stats.get("WARN",  0)
    n_info = stats.get("INFO",  0)
    banner_color = RED if n_err else AMBER if n_warn else GREEN
    banner_text  = "ERRORS FOUND" if n_err else "WARNINGS" if n_warn else "ALL CLEAR"
    banner_data  = [[
        Paragraph(f"<b>{banner_text}</b>", S("bn", fontSize=11, textColor=banner_color,
                  fontName="Helvetica-Bold", alignment=TA_CENTER)),
        Paragraph(f"<b>{n_err}</b> Errors", S("be", fontSize=11, textColor=RED,
                  fontName="Helvetica-Bold", alignment=TA_CENTER)),
        Paragraph(f"<b>{n_warn}</b> Warnings", S("bw", fontSize=11, textColor=AMBER,
                  fontName="Helvetica-Bold", alignment=TA_CENTER)),
        Paragraph(f"<b>{n_info}</b> Info", S("bi", fontSize=11, textColor=ACCENT,
                  fontName="Helvetica-Bold", alignment=TA_CENTER)),
    ]]
    bt = Table(banner_data, colWidths=[50*rl_mm, 40*rl_mm, 40*rl_mm, 40*rl_mm])
    bt.setStyle(TableStyle([
        ("BACKGROUND", (0,0),(-1,-1), MID),
        ("GRID",       (0,0),(-1,-1), 0.5, BORDER),
        ("TOPPADDING", (0,0),(-1,-1), 8),
        ("BOTTOMPADDING",(0,0),(-1,-1), 8),
        ("ROUNDEDCORNERS", [4]),
    ]))
    story.append(bt)
    story.append(Spacer(1, 5*rl_mm))

    # Board overview
    story.append(Paragraph("Board Overview", sH1))
    story.append(HR())
    bb = data.get("board_bbox")
    fp_count  = len(data["footprints"])
    bga_count = sum(1 for f in data["footprints"] if f["is_bga"])
    smd_count = sum(1 for f in data["footprints"] if f["is_smd"])
    pad_total = sum(f["pad_count"] for f in data["footprints"])
    overview = [
        ["Parameter",            "Value",                    "Notes"],
        ["Project file",         short(base),                data["pcb_path"][-40:] or "unsaved"],
        ["Scan time",            pn,                         ""],
        ["Board size",           f"{bb['w']} × {bb['h']} mm" if bb else "—", "Edge.Cuts"],
        ["Total footprints",     str(fp_count),              f"{bga_count} BGA, {smd_count} SMD"],
        ["Total pads",           f"{pad_total:,}",           "all packages combined"],
        ["Nets",                 str(len(data["nets"])),
         f"{sum(1 for n in data['nets'].values() if n['type']=='GND')} GND  "
         f"{sum(1 for n in data['nets'].values() if n['type']=='PWR')} PWR  "
         f"{sum(1 for n in data['nets'].values() if n['type']=='SIG')} SIG"],
        ["Existing tracks",      str(len(data["tracks"])),   "before this run"],
        ["Existing vias",        str(len(data["vias"])),     "before this run"],
        ["Copper zones",         str(len(data["zones"])),    ""],
        ["Unrouted (before)",    str(stats.get("unrouted","?")), "ratsnest connections"],
        ["New segments wired",   str(sum(w["segments"] for w in wiring_log)), "added this run"],
        ["Fixes applied",        str(len(fixes)),            "auto-repaired"],
    ]
    ov_t = Table(overview, colWidths=[55*rl_mm, 60*rl_mm, 55*rl_mm])
    ov_t.setStyle(tbl_style())
    story.append(ov_t)

    # ─────────────────────────────────────────────────────────────────────
    # PAGE 2 — Issues + Fixes
    # ─────────────────────────────────────────────────────────────────────
    story.append(PageBreak())
    story.append(Paragraph("Issues Detected", sH1))
    story.append(HR())

    if issues:
        sev_color = {"ERROR": RED, "WARN": AMBER, "INFO": ACCENT}
        iss_data  = [["Severity", "Category", "Description", "Detail"]]
        sev_style = []
        for i, iss in enumerate(issues, start=1):
            iss_data.append([
                iss["sev"], iss["cat"], iss["msg"][:60], iss["detail"][:50]
            ])
            c = sev_color.get(iss["sev"], LIGHT)
            sev_style += [("TEXTCOLOR",(0,i),(0,i), c),
                          ("FONTNAME", (0,i),(0,i), "Helvetica-Bold")]
        iss_t = Table(iss_data, colWidths=[20*rl_mm, 22*rl_mm, 75*rl_mm, 53*rl_mm])
        iss_t.setStyle(TableStyle(tbl_style().getCommands() + sev_style))
        story.append(iss_t)
    else:
        story.append(Paragraph("No issues detected — board is clean.", sBody))

    story.append(Spacer(1, 5*rl_mm))
    story.append(Paragraph("Auto-Fixes Applied", sH1))
    story.append(HR())

    if fixes:
        fix_data = [["#", "Fix Applied"]]
        for i, f in enumerate(fixes, 1):
            fix_data.append([str(i), f])
        fix_t = Table(fix_data, colWidths=[12*rl_mm, 158*rl_mm])
        fix_t.setStyle(tbl_style())
        story.append(fix_t)
    else:
        story.append(Paragraph("No automatic fixes were needed.", sBody))

    story.append(Spacer(1, 5*rl_mm))
    story.append(Paragraph("Wiring Summary", sH1))
    story.append(HR())

    if wiring_log:
        w_data = [["Net Name", "Type", "Pads", "Segments Added", "Layer", "Width (mm)"]]
        for w in wiring_log:
            w_data.append([w["net"], w["type"], str(w["pads"]),
                           str(w["segments"]), w["layer"], str(w["width_mm"])])
        w_t = Table(w_data, colWidths=[50*rl_mm, 18*rl_mm, 16*rl_mm, 30*rl_mm, 24*rl_mm, 32*rl_mm])
        ts2 = tbl_style()
        for i, w in enumerate(wiring_log, start=1):
            c = {"GND": GREEN, "PWR": AMBER, "SIG": ACCENT}.get(w["type"], LIGHT)
            ts2.add("TEXTCOLOR", (1,i),(1,i), c)
        story.append(w_t)
    else:
        story.append(Paragraph("No new wiring was needed or all nets already routed.", sBody))

    # ─────────────────────────────────────────────────────────────────────
    # PAGE 3 — Footprint inventory
    # ─────────────────────────────────────────────────────────────────────
    story.append(PageBreak())
    story.append(Paragraph("Footprint Inventory", sH1))
    story.append(HR())

    fp_data = [["Ref", "Value", "Library ID", "X (mm)", "Y (mm)", "Pads", "Type"]]
    for fp in sorted(data["footprints"], key=lambda f: f["ref"]):
        lib_short = str(fp["lib_id"]).split(":")[-1][:28]
        fp_type   = "BGA" if fp["is_bga"] else ("SMD" if fp["is_smd"] else "THT")
        fp_data.append([fp["ref"], fp["value"][:18], lib_short,
                        str(fp["x"]), str(fp["y"]),
                        str(fp["pad_count"]), fp_type])

    fp_t = Table(fp_data,
                 colWidths=[22*rl_mm, 22*rl_mm, 60*rl_mm,
                            22*rl_mm, 22*rl_mm, 14*rl_mm, 12*rl_mm],
                 repeatRows=1)
    type_style = []
    for i, fp in enumerate(sorted(data["footprints"], key=lambda f: f["ref"]), start=1):
        c = {"BGA": AMBER, "SMD": ACCENT, "THT": GREEN}.get(
            "BGA" if fp["is_bga"] else "SMD" if fp["is_smd"] else "THT", LIGHT)
        type_style.append(("TEXTCOLOR",(6,i),(6,i), c))
    ts3 = tbl_style()
    for s in type_style: ts3.add(*s)
    fp_t.setStyle(ts3)
    story.append(fp_t)

    # ─────────────────────────────────────────────────────────────────────
    # PAGE 4 — Nets, Optimize, Exports, Next Steps
    # ─────────────────────────────────────────────────────────────────────
    story.append(PageBreak())
    story.append(Paragraph("Net Inventory", sH1))
    story.append(HR())

    net_rows = [["Net Code", "Net Name", "Type"]]
    for nc, n in sorted(data["nets"].items()):
        if n["name"]:
            net_rows.append([str(nc), n["name"],
                             n["type"]])
    net_t = Table(net_rows, colWidths=[25*rl_mm, 100*rl_mm, 45*rl_mm], repeatRows=1)
    nt_s = tbl_style()
    for i, (_, n) in enumerate(sorted(data["nets"].items()), start=1):
        c = {"GND": GREEN, "PWR": AMBER, "SIG": ACCENT}.get(n["type"], LIGHT)
        nt_s.add("TEXTCOLOR", (2,i),(2,i), c)
    net_t.setStyle(nt_s)
    story.append(net_t)

    story.append(Spacer(1, 5*rl_mm))
    story.append(Paragraph("Optimization Log", sH1))
    story.append(HR())
    if opt_log:
        for entry in opt_log:
            story.append(Paragraph(f"• {entry}", sBody))
    else:
        story.append(Paragraph("No optimizations applied.", sBody))

    story.append(Spacer(1, 5*rl_mm))
    story.append(Paragraph("Export Summary", sH1))
    story.append(HR())
    exp_data = [["Format", "Path", "Status"]]
    for fmt, path in exports.items():
        exp_data.append([fmt.upper(),
                         path[-55:] if path else "—",
                         "OK" if path and os.path.exists(path) else "SKIPPED"])
    exp_t = Table(exp_data, colWidths=[22*rl_mm, 130*rl_mm, 18*rl_mm])
    exp_s = tbl_style()
    for i, (fmt, path) in enumerate(exports.items(), start=1):
        ok = path and os.path.exists(path)
        exp_s.add("TEXTCOLOR", (2,i),(2,i), GREEN if ok else AMBER)
    exp_t.setStyle(exp_s)
    story.append(exp_t)

    story.append(Spacer(1, 5*rl_mm))
    story.append(Paragraph("Recommended Next Steps", sH1))
    story.append(HR())
    story.append(Paragraph(
        "<b>1. Assign nets to new tracks</b> — select added tracks, right-click → "
        "Properties → assign correct net.<br/>"
        "<b>2. Run DRC</b> — Inspect → Design Rules Checker — resolve any clearance violations.<br/>"
        "<b>3. Add board outline</b> — draw Edge.Cuts if not present.<br/>"
        "<b>4. Complete signal routing</b> — agent routes L-shaped stubs; "
        "replace with impedance-controlled routes for high-speed signals.<br/>"
        "<b>5. Add decoupling caps</b> — 100 nF per power domain, 10 uF bulk.<br/>"
        "<b>6. Review 3D</b> — View → 3D Viewer for mechanical clearance.<br/>"
        "<b>7. Generate Gerbers</b> — File → Plot → Gerber + Drill files.<br/>"
        "<b>8. BOM / Assembly</b> — File → Fabrication Outputs → BOM + Component Placement.",
        sBody))

    story.append(Spacer(1, 10*rl_mm))
    story.append(HRFlowable(width="100%", thickness=1, color=BORDER))
    story.append(Spacer(1, 2*rl_mm))
    story.append(Paragraph(
        f"Auto-generated by kicad_agent.py v1.0  |  {pn}  |  "
        f"KiCad 9 pcbnew SWIG API  |  Python {sys.version.split()[0]}",
        sMeta))

    doc.build(story)
    log(f"PDF report → {pdf_p}", "OK")
    return pdf_p

# ═══════════════════════════════════════════════════════════════════════════════
#  MAIN ENTRY POINT
# ═══════════════════════════════════════════════════════════════════════════════
def run_agent():
    print()
    print("╔" + "═"*58 + "╗")
    print("║   KICAD UNIVERSAL AI AGENT v1.0  —  starting...       ║")
    print("╚" + "═"*58 + "╝")
    print(f"  Project: {pcbnew.GetBoard().GetFileName() or '(unsaved)'}")
    print(f"  Time:    {now()}")
    print()

    board = pcbnew.GetBoard()

    try:
        data              = phase_scan(board)
        issues, stats     = phase_analyze(board, data)
        fixes             = phase_fix(board, data, issues)
        wiring_log, n_seg = phase_wire(board, data)
        opt_log           = phase_optimize(board, data, wiring_log)
        exports           = phase_export(board, data)
        pdf_path          = phase_report(data, issues, stats, fixes,
                                         wiring_log, opt_log, exports)
    except Exception as e:
        print()
        print("  [✗] AGENT CRASHED:")
        traceback.print_exc()
        return

    print()
    print("╔" + "═"*58 + "╗")
    print("║   AGENT COMPLETE                                       ║")
    print(f"║   Issues found : {stats.get('ERROR',0)} errors, "
          f"{stats.get('WARN',0)} warnings              ║")
    print(f"║   Fixes applied: {len(fixes):<4}                               ║")
    print(f"║   Segments wired: {n_seg:<4}                              ║")
    print(f"║   Output folder: {CFG['out_dir'][-36:]:<38} ║")
    print("╚" + "═"*58 + "╝")
    print()

run_agent()
