#!/usr/bin/env python3
"""
General Arrangement (GA) drawing generator - Double Girder EOT Crane.

Produces a fully dimensioned A1 GA drawing (DXF) with:
    FRONT ELEVATION (1:50)  |  PLAN (1:50)  |  SECTION A-A / END VIEW (1:25)
    SECTION B-B main girder detail (1:20), technical data table,
    wheel-load / runway data, general notes and title block.

Model space is in real millimetres; the sheet border is plotted at 1:50.

Usage:
    python3 eot_crane_ga.py --capacity 5 --span 13200 --lift 6000
"""
import argparse
import math

import ezdxf
from ezdxf.enums import TextEntityAlignment as TA

# ----------------------------------------------------------------------------
# sheet
# ----------------------------------------------------------------------------
SC = 50.0                 # model units per paper mm  (sheet plotted 1:50)
SHEET_W, SHEET_H = 841.0, 594.0        # A1

H2, H3, H4, H5, H7 = 125.0, 175.0, 200.0, 250.0, 350.0   # 2.5/3.5/4/5/7 mm text


def rnd(v, base):
    return base * round(v / base)


# ----------------------------------------------------------------------------
# crane specification - everything derived from capacity / span / lift
# ----------------------------------------------------------------------------
def build_spec(a):
    s = {}
    s['type'] = a.type
    s['cap'] = a.capacity
    s['span'] = a.span
    s['lift'] = a.lift
    s['single'] = (a.type == 'single')

    # --- common running gear -------------------------------------------------
    s['dw'] = 250.0 if a.capacity <= 10 else 320.0
    s['wb'] = a.wheel_base or max(2000.0, rnd(a.span / 6.0, 100))
    s['ec_len'] = s['wb'] + 900.0
    s['ec_w'] = 500.0
    s['ec_bot'], s['ec_top'] = 50.0, 550.0
    s['buffer'] = 150.0
    s['rail_h'] = 60.0
    s['g_ovh'] = 250.0
    s['diaph'] = 1500.0
    s['hook_appr'] = a.hook_approach
    s['tw'] = 6.0 if a.capacity <= 7.5 else 8.0

    if s['single']:
        # ---- SINGLE GIRDER, underslung electric wire rope hoist -------------
        s['gd'] = a.girder_depth or max(600.0, rnd(a.span / 16.5, 50))
        s['gw'] = a.girder_width or 350.0            # box width (web c/c)
        s['tf'] = 10.0                               # top flange thk
        s['tfb'] = 14.0                              # bottom flange thk
        s['bfw'] = s['gw'] + 150.0                   # b/flange = hoist track
        s['bfp'] = (s['bfw'] - s['gw']) / 2.0        # track projection / side
        s['gcc'] = 0.0
        s['g_bot'] = s['ec_top']                     # girder seats on the E.C.
        s['g_top'] = s['g_bot'] + s['gd']
        s['ct_rail_h'] = 0.0
        s['top'] = s['g_top']                        # no walkway / handrail
        s['wlk_w'] = 0.0

        s['trk'] = s['g_bot'] + s['tfb']             # hoist running surface
        s['htw_dia'] = 125.0
        s['htwb'] = 800.0                            # trolley wheel base
        s['ht_cl'] = s['trk'] + s['htw_dia'] / 2.0
        s['ht_bot'] = s['trk'] - 84.0                 # trolley side frames
        s['ht_top'] = s['trk'] + 146.0
        s['hb_top'] = s['ht_bot']                     # hoist body slung below
        s['hb_bot'] = s['hb_top'] - 380.0
        s['hb_len'], s['hb_wid'] = 1600.0, 700.0
        s['drum_dia'] = 250.0
        s['hk'] = 0.60                               # bottom block scale
        s['hook_up'] = s['hb_bot'] - 68.0 - 970.0 * 0.60
        s['blk_top'] = s['hook_up'] + 970.0 * s['hk']
        s['crab_hw'] = s['hb_len'] / 2.0 + 150.0
        s['w_hoist_name'] = 'HOIST'
    else:
        # ---- DOUBLE GIRDER, crab between girders ---------------------------
        s['gd'] = a.girder_depth or max(600.0, rnd(a.span / 18.0, 50))
        s['gw'] = a.girder_width or max(300.0, rnd(s['gd'] / 2.2, 50))
        s['tf'] = 10.0 if a.capacity <= 7.5 else 12.0
        s['tfb'] = s['tf']
        s['bfw'] = s['gw']
        s['bfp'] = 0.0
        s['tw'] = 8.0
        s['gcc'] = a.girder_cc
        s['g_bot'] = s['ec_top']
        s['g_top'] = s['g_bot'] + s['gd']
        s['ct_rail_h'] = 40.0
        s['cwb'] = 1400.0
        s['cw_dia'] = 200.0
        s['crab_rail_top'] = s['g_top'] + s['ct_rail_h']
        s['cw_cl'] = s['crab_rail_top'] + s['cw_dia'] / 2.0
        s['crab_bot'] = s['crab_rail_top'] + 60.0
        s['crab_deck'] = s['crab_bot'] + 220.0
        s['crab_hw'] = s['cwb'] / 2.0 + 300.0
        s['crab_hy'] = s['gcc'] / 2.0 + 150.0
        s['drum_dia'] = 400.0
        s['drum_len'] = 700.0
        s['mach_top'] = s['crab_deck'] + 480.0
        s['wlk_w'] = 900.0
        s['wlk_in'] = s['gcc'] / 2.0 + s['gw'] / 2.0 + 100.0
        s['wlk_lvl'] = s['g_top']
        s['hand_h'] = 1050.0
        s['panel_h'] = 1100.0
        s['top'] = s['wlk_lvl'] + s['panel_h'] + 50.0
        s['hk'] = 1.0
        s['hook_up'] = 300.0
        s['blk_top'] = s['crab_bot'] - 130.0
        s['w_hoist_name'] = 'CRAB'

    s['floor'] = s['hook_up'] - a.lift - 600.0

    # --- weights (indicative) ------------------------------------------------
    if s['single']:
        ag = s['gw'] * s['tf'] + s['bfw'] * s['tfb'] \
            + 2 * s['tw'] * (s['gd'] - s['tf'] - s['tfb'])
        w_plat = 0.35
        s['w_crab'] = round(0.35 + 0.07 * a.capacity, 2)
    else:
        ag = 2 * s['gw'] * s['tf'] + 2 * (s['gd'] - 2 * s['tf']) * s['tw']
        w_plat = 0.55
        s['w_crab'] = round(0.9 + 0.14 * a.capacity, 1)
    kgm = ag * 0.00785 * 1.35
    glen = (a.span + 2 * s['g_ovh']) / 1000.0
    n_g = 1 if s['single'] else 2
    s['w_girders'] = n_g * kgm * glen / 1000.0
    s['w_ec'] = 2 * (0.45 + 0.10 * s['wb'] / 1000.0)
    s['w_plat'] = w_plat
    s['w_bridge'] = s['w_girders'] + s['w_ec'] + s['w_plat']
    s['w_total'] = s['w_bridge'] + s['w_crab']

    a_ = a.hook_approach
    s['wl_max'] = ((s['w_crab'] + a.capacity) * (a.span - a_) / a.span) / 2.0 \
        + s['w_bridge'] / 4.0
    s['wl_min'] = s['w_bridge'] / 4.0 + s['w_crab'] * a_ / a.span / 2.0

    s['defl'] = a.span / 750.0
    s['camber'] = rnd(a.span / 1000.0, 1)
    return s


# ----------------------------------------------------------------------------
# drawing helpers
# ----------------------------------------------------------------------------
class View:
    """Maps real-mm crane coordinates onto the scaled sheet."""

    def __init__(self, px, py, denom):
        self.ox, self.oy, self.denom = px * SC, py * SC, denom
        self.f = SC / denom
        self.ds = 'GA%d' % denom

    def p(self, x, y):
        return (self.ox + x * self.f, self.oy + y * self.f)

    def d(self, v):
        return v * self.f


class Dwg:
    def __init__(self):
        doc = ezdxf.new('R2010', setup=True)
        doc.header['$INSUNITS'] = 4          # millimetres
        doc.header['$LTSCALE'] = 100.0
        doc.header['$MEASUREMENT'] = 1
        self.doc, self.msp = doc, doc.modelspace()
        for n, c, lt, lw in [
            ('OUTLINE', 7, 'CONTINUOUS', 35), ('THIN', 8, 'CONTINUOUS', 18),
            ('HIDDEN', 8, 'DASHEDX2', 18), ('CENTRE', 6, 'CENTERX2', 13),
            ('DIM', 3, 'CONTINUOUS', 18), ('TEXT', 7, 'CONTINUOUS', 25),
            ('MECH', 4, 'CONTINUOUS', 25), ('RAIL', 5, 'CONTINUOUS', 35),
            ('BUILDING', 8, 'DASHEDX2', 18), ('HATCH', 8, 'CONTINUOUS', 9),
            ('BORDER', 7, 'CONTINUOUS', 50), ('TABLE', 7, 'CONTINUOUS', 25),
        ]:
            self.doc.layers.add(n, color=c, linetype=lt, lineweight=lw)
        for denom in (50, 30, 25, 20):
            self._dimstyle('GA%d' % denom, denom / SC)

    def _dimstyle(self, name, lfac):
        ds = self.doc.dimstyles.duplicate_entry('EZDXF', name)
        d = ds.dxf
        d.dimscale = SC          # 2.5 mm text / arrows on paper
        d.dimlfac = lfac         # report true millimetres
        d.dimtxt, d.dimasz = 2.5, 2.5
        d.dimexe, d.dimexo, d.dimgap, d.dimdli = 1.5, 2.0, 0.8, 8.0
        d.dimdec, d.dimlunit, d.dimzin = 0, 2, 8
        d.dimtad, d.dimtih, d.dimtoh, d.dimjust = 1, 0, 0, 0
        d.dimatfit, d.dimtmove = 3, 1
        d.dimclrd, d.dimclre, d.dimclrt = 3, 3, 7
        d.dimblk = d.dimblk1 = d.dimblk2 = d.dimldrblk = ''
        d.dimtxsty = 'Standard'
        return ds

    # -- primitives (paper-mm space) -----------------------------------------
    def sline(self, x1, y1, x2, y2, layer='BORDER', **kw):
        kw['layer'] = layer
        self.msp.add_line((x1 * SC, y1 * SC), (x2 * SC, y2 * SC), dxfattribs=kw)

    def srect(self, x, y, w, h, layer='BORDER', **kw):
        kw['layer'] = layer
        self.msp.add_lwpolyline(
            [(x * SC, y * SC), ((x + w) * SC, y * SC),
             ((x + w) * SC, (y + h) * SC), (x * SC, (y + h) * SC)],
            close=True, dxfattribs=kw)

    def stext(self, s, x, y, h, layer='TEXT', al=TA.LEFT, rot=0):
        t = self.msp.add_text(s, height=h, rotation=rot,
                              dxfattribs={'layer': layer, 'style': 'Standard'})
        t.set_placement((x * SC, y * SC), align=al)
        return t

    # -- primitives (view / real-mm space) -----------------------------------
    def line(self, v, x1, y1, x2, y2, layer='OUTLINE', **kw):
        kw['layer'] = layer
        self.msp.add_line(v.p(x1, y1), v.p(x2, y2), dxfattribs=kw)

    def poly(self, v, pts, layer='OUTLINE', close=False, **kw):
        kw['layer'] = layer
        self.msp.add_lwpolyline([v.p(*p) for p in pts], close=close, dxfattribs=kw)

    def rect(self, v, x, y, w, h, layer='OUTLINE', **kw):
        self.poly(v, [(x, y), (x + w, y), (x + w, y + h), (x, y + h)],
                  layer=layer, close=True, **kw)

    def solid(self, v, x, y, w, h, layer='HATCH'):
        hp = self.msp.add_hatch(color=7, dxfattribs={'layer': layer})
        hp.paths.add_polyline_path(
            [v.p(x, y), v.p(x + w, y), v.p(x + w, y + h), v.p(x, y + h)],
            is_closed=True)

    def circ(self, v, x, y, r, layer='OUTLINE', **kw):
        kw['layer'] = layer
        self.msp.add_circle(v.p(x, y), r * v.f, dxfattribs=kw)

    def arc(self, v, x, y, r, a1, a2, layer='OUTLINE', **kw):
        kw['layer'] = layer
        self.msp.add_arc(v.p(x, y), r * v.f, a1, a2, dxfattribs=kw)

    def text(self, v, s, x, y, h, layer='TEXT', al=TA.LEFT, rot=0):
        t = self.msp.add_text(s, height=h, rotation=rot,
                              dxfattribs={'layer': layer, 'style': 'Standard'})
        t.set_placement(v.p(x, y), align=al)
        return t

    def cl(self, v, x1, y1, x2, y2):
        self.line(v, x1, y1, x2, y2, layer='CENTRE')

    # -- dimensions ----------------------------------------------------------
    def dimh(self, v, x1, x2, y, text='<>', above=True):
        d = self.msp.add_linear_dim(base=v.p((x1 + x2) / 2.0, y), p1=v.p(x1, y),
                                    p2=v.p(x2, y), angle=0, dimstyle=v.ds,
                                    text=text, dxfattribs={'layer': 'DIM'})
        d.render()

    def dimv(self, v, y1, y2, x, text='<>'):
        d = self.msp.add_linear_dim(base=v.p(x, (y1 + y2) / 2.0), p1=v.p(x, y1),
                                    p2=v.p(x, y2), angle=90, dimstyle=v.ds,
                                    text=text, dxfattribs={'layer': 'DIM'})
        d.render()

    def leader(self, v, pts, s, h=H3, al=TA.LEFT, dx=60, dy=40):
        self.msp.add_leader([v.p(*p) for p in pts], dimstyle=v.ds,
                            dxfattribs={'layer': 'DIM'})
        x, y = pts[-1]
        self.text(v, s, x + dx, y + dy, h, al=al)

    def hatch45(self, v, x1, x2, y, depth=180, pitch=260):
        """Ground / cut hatching below a line."""
        self.line(v, x1, y, x2, y, layer='OUTLINE')
        x = x1
        while x < x2:
            self.line(v, x, y, x - depth, y - depth, layer='HATCH')
            x += pitch

    def brk(self, v, x1, x2, y, amp=90):
        """Zig-zag break symbol across a view."""
        n, w = 6, (x2 - x1) / 6.0
        pts = [(x1, y)]
        for i in range(n):
            pts.append((x1 + w * (i + 0.5), y + (amp if i % 2 == 0 else -amp)))
        pts.append((x2, y))
        self.poly(v, pts, layer='OUTLINE')


# ----------------------------------------------------------------------------
# shared sub-assemblies
# ----------------------------------------------------------------------------
def hook_block(d, v, cx, top, s, layer='MECH', ghost=False):
    """Sheave block + forged hook.  Overall depth top -> hook u/s = 970 * k."""
    ly = 'HIDDEN' if ghost else layer
    k = s.get('hk', 1.0)
    bb = top - 450.0 * k                   # block bottom
    d.rect(v, cx - 350 * k, bb, 700 * k, 450 * k, layer=ly)
    if not ghost:
        for o in (-175 * k, 175 * k):
            d.circ(v, cx + o, bb + 225 * k, 150 * k, layer=ly)
    sb = bb - 140.0 * k                    # shank bottom / top of hook body
    d.rect(v, cx - 70 * k, sb, 140 * k, 140 * k, layer=ly)
    prof = [(-70, 0), (-70, -95), (-146, -209), (-136, -329), (-38, -380),
            (60, -342), (95, -253), (38, -250), (13, -298), (-44, -310),
            (-79, -266), (-70, -190), (70, -89), (70, 0)]
    d.poly(v, [(cx + (px + 45) * k, sb + py * k) for px, py in prof],
           layer=ly, close=True)
    hb = sb - 380.0 * k                    # hook underside
    d.cl(v, cx, top + 260 * k, cx, hb - 160 * k)
    return hb


def girder_section(d, v, cx, s, hatch=True):
    """Box girder cross-section centred on cx, from g_bot to g_top."""
    gw, gd, tf, tw = s['gw'], s['gd'], s['tf'], s['tw']
    y0 = s['g_bot']
    d.rect(v, cx - gw / 2, y0, gw, gd)
    if hatch:
        d.solid(v, cx - gw / 2, y0, gw, tf)                 # bottom flange
        d.solid(v, cx - gw / 2, y0 + gd - tf, gw, tf)       # top flange
        d.solid(v, cx - gw / 2, y0 + tf, tw, gd - 2 * tf)   # web 1
        d.solid(v, cx + gw / 2 - tw, y0 + tf, tw, gd - 2 * tf)
    else:
        d.line(v, cx - gw / 2, y0 + tf, cx + gw / 2, y0 + tf, layer='THIN')
        d.line(v, cx - gw / 2, y0 + gd - tf, cx + gw / 2, y0 + gd - tf, layer='THIN')
    # CT rail
    d.rect(v, cx - 20, s['g_top'], 40, s['ct_rail_h'], layer='RAIL')
    d.cl(v, cx, y0 - 120, cx, s['g_top'] + 300)


# ----------------------------------------------------------------------------
# FRONT ELEVATION  (viewed along the runway - shows the full span)
# ----------------------------------------------------------------------------
def draw_elevation(d, v, s):
    SP, gd = s['span'], s['gd']
    gl, gr = -s['g_ovh'], SP + s['g_ovh']
    ecw = s['ec_w'] / 2.0

    for cx in (0.0, SP):
        # ---- runway girder (seen end-on) + crane rail --------------------
        d.poly(v, [(cx - 52, 0), (cx + 52, 0), (cx + 52, -35), (cx + 30, -45),
                   (cx + 30, -50), (cx + 55, -60), (cx - 55, -60),
                   (cx - 30, -50), (cx - 30, -45), (cx - 52, -35)],
               layer='RAIL', close=True)
        d.rect(v, cx - 150, -85, 300, 25, layer='THIN')        # top flange
        d.rect(v, cx - 6, -640, 12, 555, layer='THIN')         # web
        d.rect(v, cx - 150, -665, 300, 25, layer='THIN')       # bottom flange
        d.line(v, cx - 190, -85, cx + 190, -85, layer='THIN')
        d.brk(v, cx - 190, cx + 190, -720, amp=45)
        d.cl(v, cx, 780, cx, -800)
        # ---- end carriage -------------------------------------------------
        d.rect(v, cx - ecw, s['ec_bot'], s['ec_w'], s['ec_top'] - s['ec_bot'])
        d.circ(v, cx, s['dw'] / 2, s['dw'] / 2, layer='MECH')
        d.circ(v, cx, s['dw'] / 2, 55, layer='MECH')

    # ---- main girder ------------------------------------------------------
    d.rect(v, gl, s['g_bot'], gr - gl, gd)
    d.line(v, gl, s['g_bot'] + s['tf'], gr, s['g_bot'] + s['tf'], layer='THIN')
    d.line(v, gl, s['g_top'] - s['tf'], gr, s['g_top'] - s['tf'], layer='THIN')
    x = s['diaph']
    while x < SP:
        d.line(v, x, s['g_bot'] + s['tf'], x, s['g_top'] - s['tf'], layer='HIDDEN')
        x += s['diaph']
    d.rect(v, gl, s['g_top'], gr - gl, s['ct_rail_h'], layer='RAIL')
    d.text(v, 'S.W.L.  %s TONNE' % fmt(s['cap']), SP * 0.72, s['g_bot'] + gd * 0.34,
           H4, al=TA.CENTER)

    # ---- walkway handrail (near side) -------------------------------------
    ht = s['wlk_lvl'] + s['hand_h']
    d.line(v, gl, ht, gr, ht, layer='THIN')
    d.line(v, gl, s['wlk_lvl'] + s['hand_h'] / 2, gr,
           s['wlk_lvl'] + s['hand_h'] / 2, layer='THIN')
    x = gl
    while x <= gr + 1:
        d.line(v, x, s['wlk_lvl'], x, ht, layer='THIN')
        x += 1500.0

    # ---- crab at mid span -------------------------------------------------
    cx = SP / 2.0
    crab(d, v, cx, s, along_span=True)

    # ---- extreme hook positions ------------------------------------------
    for hx in (s['hook_appr'], SP - s['hook_appr']):
        d.cl(v, hx, s['g_top'] + 900, hx, s['hook_up'] - 400)
        d.circ(v, hx, s['hook_up'] + 260, 90, layer='HIDDEN')

    # ---- panel + DSL + festoon -------------------------------------------
    d.rect(v, 1400, s['wlk_lvl'], 900, s['panel_h'], layer='MECH')
    d.line(v, 1400, s['wlk_lvl'] + s['panel_h'], 2300, s['wlk_lvl'], layer='MECH')
    d.leader(v, [(2300, s['wlk_lvl'] + s['panel_h'] * 0.6), (2900, 2750),
                 (3050, 2750)], 'CRANE CONTROL PANEL')
    d.rect(v, -1450, -420, 260, 620, layer='MECH')
    d.poly(v, [(-ecw, 320), (-950, 220), (-1190, 130)], layer='MECH')
    d.leader(v, [(-1320, -420), (-1500, -1900), (-1440, -1900)],
             '4 POLE D.S.L. WITH CURRENT COLLECTOR (BY OTHERS)')
    d.line(v, 1600, s['g_bot'] - 120, SP - 1600, s['g_bot'] - 120, layer='THIN')
    for fx in range(2400, int(SP - 1600), 1600):
        d.line(v, fx, s['g_bot'] - 120, fx, s['g_bot'] - 330, layer='THIN')
    d.line(v, 3000, s['g_bot'] - 330, 3000, -1150, layer='THIN')
    d.rect(v, 2870, -1480, 260, 330, layer='MECH')
    d.leader(v, [(3130, -1310), (4100, -1500), (4260, -1500)],
             'PENDANT PUSH BUTTON STATION')
    d.leader(v, [(8600, s['g_bot'] - 220), (9100, -1250), (9260, -1250)],
             'FESTOON CABLE ON C-TRACK')

    # ---- dimensions -------------------------------------------------------
    ytop = s['top'] + 900
    d.dimh(v, 0, s['hook_appr'], ytop)
    d.dimh(v, s['hook_appr'], SP - s['hook_appr'], ytop)
    d.dimh(v, SP - s['hook_appr'], SP, ytop)
    d.dimh(v, 0, SP, ytop + 900)
    d.text(v, 'SPAN  C/C OF L.T. RAILS', SP / 2, ytop + 1450, H3, al=TA.CENTER)
    d.text(v, 'HOOK APPROACH', s['hook_appr'] / 2, ytop + 320, H2, al=TA.CENTER)
    d.dimv(v, s['g_bot'], s['g_top'], gl - 700)
    d.dimv(v, 0, s['top'], gl - 1500)
    d.text(v, 'MAX. HEIGHT ABOVE R.T.L.', gl - 2500, s['top'] / 2, H2,
           al=TA.CENTER, rot=90)
    d.dimv(v, 0, s['g_top'] + s['ct_rail_h'], gr + 700)

    # ---- annotation -------------------------------------------------------
    d.leader(v, [(SP * 0.30, s['g_bot'] + gd / 2), (4000, -700), (4160, -700)],
             'MAIN GIRDER - WELDED BOX SECTION (SEE SECTION B-B)')
    d.leader(v, [(s['diaph'] * 5, s['g_top'] - 250), (7900, 2750),
                 (8060, 2750)], 'DIAPHRAGMS @ %d C/C' % s['diaph'])
    sect_mark(d, v, SP / 2, 2650, -1900, 'A')
    d.text(v, 'FRONT  ELEVATION', SP / 2, -2900, H5, al=TA.CENTER)
    d.line(v, SP / 2 - 1500, -3050, SP / 2 + 1500, -3050, layer='TEXT')
    d.text(v, 'SCALE  1 : %d' % v.denom, SP / 2, -3350, H3, al=TA.CENTER)


def crab(d, v, cx, s, along_span):
    """Crab / trolley.  along_span=True -> seen in the span elevation."""
    hw = s['crab_hw'] if along_span else s['crab_hy']
    wb = s['cwb'] if along_span else s['gcc']
    d.rect(v, cx - hw, s['crab_bot'], 2 * hw, s['crab_deck'] - s['crab_bot'],
           layer='MECH')
    for o in (-wb / 2, wb / 2):
        d.circ(v, cx + o, s['cw_cl'], s['cw_dia'] / 2, layer='MECH')
    dk = s['crab_deck']
    if along_span:                       # drum seen end-on
        d.circ(v, cx, dk + s['drum_dia'] / 2, s['drum_dia'] / 2, layer='MECH')
        d.circ(v, cx, dk + s['drum_dia'] / 2, 90, layer='MECH')
        d.rect(v, cx - 520, dk, 1040, 90, layer='MECH')
    else:                                # drum in full length
        d.rect(v, cx - s['drum_len'] * 0.62, dk, s['drum_len'], s['drum_dia'],
               layer='MECH')
        d.cl(v, cx - s['drum_len'] * 0.9, dk + s['drum_dia'] / 2,
             cx + s['crab_hy'] * 0.95, dk + s['drum_dia'] / 2)
        d.rect(v, cx + s['drum_len'] * 0.38, dk + 40, 430, 400, layer='MECH')
        d.rect(v, cx + s['drum_len'] * 0.38 + 430, dk + 110, 560, 300,
               layer='MECH')
    # ropes
    bt = s['crab_bot'] - 130.0
    offs = (-110, 110) if along_span else (-260, -110, 110, 260)
    for o in offs:
        d.line(v, cx + o, dk, cx + o * 0.8, bt, layer='THIN')
    hook_block(d, v, cx, bt, s)


def sect_mark(d, v, x, y1, y2, tag, seg=650, arr=-500):
    """Cutting plane: short segments at both ends, tag + view arrow."""
    for y, sgn in ((y1, 1), (y2, -1)):
        d.cl(v, x, y, x, y - sgn * seg)
        d.circ(v, x, y + sgn * 320, 300, layer='TEXT')
        d.text(v, tag, x, y + sgn * 320 - H3 * 0.55, H3, al=TA.CENTER)
        d.poly(v, [(x, y), (x + arr, y)], layer='TEXT')
        d.poly(v, [(x + arr, y), (x + arr * 0.6, y + 110),
                   (x + arr * 0.6, y - 110)], layer='TEXT', close=True)


def level_tag(d, v, x, y, txt):
    d.poly(v, [(x, y), (x + 220, y + 220), (x + 220, y - 220)],
           layer='TEXT', close=True)
    d.line(v, x + 220, y, x + 1500, y, layer='TEXT')
    d.text(v, txt, x + 320, y + 90, H2)


def fmt(x):
    return ('%g' % x)


# ----------------------------------------------------------------------------
# PLAN
# ----------------------------------------------------------------------------
def draw_plan(d, v, s):
    SP = s['span']
    gl, gr = -s['g_ovh'], SP + s['g_ovh']
    ecw, ecl = s['ec_w'] / 2.0, s['ec_len'] / 2.0
    g = s['gcc'] / 2.0
    wi, wo = s['wlk_in'], s['wlk_in'] + s['wlk_w']

    for cx in (0.0, SP):
        # runway rail + break
        for o in (-52, 52):
            d.line(v, cx + o, -ecl - 1400, cx + o, ecl + 1400, layer='RAIL')
        d.cl(v, cx, -ecl - 1700, cx, ecl + 1700)
        # end carriage
        d.rect(v, cx - ecw, -ecl, s['ec_w'], s['ec_len'])
        for o in (-1, 1):
            d.rect(v, cx - 90, o * ecl, 180, o * s['buffer'], layer='MECH')
            d.rect(v, cx - 62, o * s['wb'] / 2 - s['dw'] / 2, 124, s['dw'],
                   layer='MECH')
            d.cl(v, cx - 260, o * s['wb'] / 2, cx + 260, o * s['wb'] / 2)
        if cx == 0.0:
            d.leader(v, [(cx, s['wb'] / 2), (cx + 900, ecl + 900),
                         (cx + 1060, ecl + 900)], 'D.F. WHEEL Ø%d' % s['dw'])

    # main girders + walkway
    for o in (-g, g):
        d.rect(v, gl, o - s['gw'] / 2, gr - gl, s['gw'])
        d.cl(v, gl - 400, o, gr + 400, o)
        x = s['diaph']
        while x < SP:
            d.line(v, x, o - s['gw'] / 2, x, o + s['gw'] / 2, layer='HIDDEN')
            x += s['diaph']
    d.rect(v, gl, wi, gr - gl, s['wlk_w'], layer='THIN')
    d.line(v, gl, wo - 60, gr, wo - 60, layer='THIN')
    x = gl
    while x <= gr + 1:
        d.circ(v, x, wo - 60, 45, layer='THIN')
        x += 1500.0

    # crab
    cx = SP / 2.0
    d.rect(v, cx - s['crab_hw'], -s['crab_hy'], 2 * s['crab_hw'],
           2 * s['crab_hy'], layer='MECH')
    for ox in (-s['cwb'] / 2, s['cwb'] / 2):
        for oy in (-g, g):
            d.rect(v, ox + cx - s['cw_dia'] / 2, oy - 40, s['cw_dia'], 80,
                   layer='MECH')
    d.rect(v, cx - s['drum_dia'] / 2, -s['drum_len'] / 2, s['drum_dia'],
           s['drum_len'], layer='MECH')
    d.rect(v, cx - 215, s['drum_len'] / 2, 430, 350, layer='MECH')
    d.rect(v, cx - 160, s['drum_len'] / 2 + 350, 320, 400, layer='MECH')
    d.cl(v, cx, -s['crab_hy'] - 400, cx, s['crab_hy'] + 400)
    d.cl(v, cx - s['crab_hw'] - 400, 0, cx + s['crab_hw'] + 400, 0)
    d.circ(v, cx, 0, 190, layer='MECH')
    d.leader(v, [(cx - 250, -s['drum_len'] / 2 - 200), (cx - 1350, -3050),
                 (cx - 1500, -3050)], 'HOIST MOTOR / GEARBOX / ROPE DRUM',
             al=TA.RIGHT, dx=-60, dy=40)

    # panel + DSL
    d.rect(v, 1400, wi + 100, 900, 700, layer='MECH')
    d.rect(v, -1450, -ecl - 1400, 260, 2 * (ecl + 1400), layer='MECH')

    for hx in (s['hook_appr'], SP - s['hook_appr']):
        d.cl(v, hx, -ecl - 600, hx, wo + 600)

    # section B-B mark on the near girder
    sect_mark2(d, v, SP * 0.63, -g - 900, -g + 900, 'B')

    # dimensions
    yb = -ecl - 2100
    d.dimh(v, 0, SP, yb)
    d.dimh(v, gl, gr, yb - 900)
    d.text(v, 'SPAN  C/C OF L.T. RAILS', SP / 2, yb + 260, H2, al=TA.CENTER)
    d.dimv(v, -g, g, gr + 700)
    d.dimv(v, wi, wo, gr + 700)
    d.dimv(v, -s['wb'] / 2, s['wb'] / 2, gr + 1500)
    d.dimv(v, -ecl - s['buffer'], ecl + s['buffer'], gr + 2300)
    d.dimv(v, -ecl - s['buffer'], wo, gr + 2900)
    d.text(v, 'GIRDER C/C', gr + 500, 0, H2, al=TA.CENTER, rot=90)
    d.text(v, 'L.T. WHEEL BASE', gr + 1300, 0, H2, al=TA.CENTER, rot=90)
    d.text(v, 'OVER BUFFERS', gr + 2100, 0, H2, al=TA.CENTER, rot=90)
    d.text(v, 'PLAN', SP / 2, yb - 2400, H5, al=TA.CENTER)
    d.line(v, SP / 2 - 900, yb - 2600, SP / 2 + 900, yb - 2600, layer='TEXT')
    d.text(v, 'SCALE  1 : %d' % v.denom, SP / 2, yb - 2900, H3, al=TA.CENTER)
    d.leader(v, [(SP - 4200, wi + s['wlk_w'] / 2), (SP - 3300, wo + 900),
                 (SP - 3140, wo + 900)], 'WALKWAY - 6 THK CHEQUERED PLATE')


def sect_mark2(d, v, x, y1, y2, tag, arr=-500):
    for y, sgn in ((y1, 1), (y2, -1)):
        d.cl(v, x, y, x, y - sgn * 600)
        d.circ(v, x, y + sgn * 320, 300, layer='TEXT')
        d.text(v, tag, x, y + sgn * 320 - H3 * 0.55, H3, al=TA.CENTER)
        d.poly(v, [(x, y), (x + arr, y)], layer='TEXT')
        d.poly(v, [(x + arr, y), (x + arr * 0.6, y + 110),
                   (x + arr * 0.6, y - 110)], layer='TEXT', close=True)


# ----------------------------------------------------------------------------
# SECTION A-A  /  END VIEW   (viewed along the span)
# ----------------------------------------------------------------------------
def draw_section(d, v, s):
    ecl = s['ec_len'] / 2.0
    g = s['gcc'] / 2.0
    wi, wo = s['wlk_in'], s['wlk_in'] + s['wlk_w']
    top, floor = s['top'], s['floor']

    # ---- runway girder, rail, column -------------------------------------
    d.poly(v, [(-2200, 0), (2200, 0), (2200, -35), (2050, -45), (2050, -50),
               (2200, -60), (-2200, -60), (-2050, -50), (-2050, -45),
               (-2200, -35)], layer='RAIL', close=True)
    d.line(v, -2200, -35, 2200, -35, layer='RAIL')
    d.rect(v, -2200, -85, 4400, 25, layer='THIN')
    d.rect(v, -2200, -725, 4400, 25, layer='THIN')
    d.line(v, -2200, -60, -2200, -725, layer='THIN')
    d.line(v, 2200, -60, 2200, -725, layer='THIN')
    d.rect(v, -1700, floor, 400, -725 - floor, layer='BUILDING')
    d.leader(v, [(1500, -350), (1080, -1250), (1140, -1250)],
             'RUNWAY GIRDER, RAIL', h=H2)
    d.text(v, 'AND COLUMN BY OTHERS', 1200, -1250 + 40 - 150, H2)

    # ---- end carriage -----------------------------------------------------
    d.rect(v, -ecl, s['ec_bot'], s['ec_len'], s['ec_top'] - s['ec_bot'])
    for o in (-1, 1):
        d.circ(v, o * s['wb'] / 2, s['dw'] / 2, s['dw'] / 2, layer='MECH')
        d.circ(v, o * s['wb'] / 2, s['dw'] / 2, 55, layer='MECH')
        d.rect(v, o * ecl, 250, o * s['buffer'], 220, layer='MECH')
        d.cl(v, o * s['wb'] / 2, -260, o * s['wb'] / 2, 620)

    # ---- girders + crab ---------------------------------------------------
    for o in (-g, g):
        girder_section(d, v, o, s)
    crab(d, v, 0.0, s, along_span=False)

    # ---- ghost hook at lowest position ------------------------------------
    lo_top = s['hook_up'] - s['lift'] + 970.0 * s['hk']
    hook_block(d, v, 0.0, lo_top, s, ghost=True)
    for o in (-260, -110, 110, 260):
        d.line(v, o * 0.8, s['hook_up'] - 250, o * 0.8, lo_top, layer='HIDDEN')
    d.brk(v, -900, 900, (s['hook_up'] - 300 + lo_top + 500) / 2.0, amp=110)

    # ---- walkway ----------------------------------------------------------
    d.rect(v, wi, s['wlk_lvl'], s['wlk_w'], 60, layer='THIN')
    ht = s['wlk_lvl'] + s['hand_h']
    for o in (wi, wo):
        d.line(v, o, s['wlk_lvl'], o, ht, layer='THIN')
    d.line(v, wi, ht, wo, ht, layer='THIN')
    d.line(v, wi, s['wlk_lvl'] + s['hand_h'] / 2, wo,
           s['wlk_lvl'] + s['hand_h'] / 2, layer='THIN')
    d.rect(v, wi, s['wlk_lvl'] + 60, s['wlk_w'], 100, layer='THIN')
    d.leader(v, [(wo, ht), (wo + 500, top + 1250), (wo + 560, top + 1250)],
             'HANDRAIL %d HIGH' % s['hand_h'], h=H2)

    # ---- building clearance ----------------------------------------------
    d.line(v, -2600, top + 200, 2900, top + 200, layer='BUILDING')
    d.text(v, 'U/S OF ROOF TRUSS (BY OTHERS)', 2900, top + 330, H2, al=TA.RIGHT)
    d.dimv(v, top, top + 200, -1400, text='MIN.200')

    # ---- floor ------------------------------------------------------------
    d.hatch45(v, -2600, 2900, floor, depth=200, pitch=320)
    d.text(v, 'F.F.L.', -2600, floor - 500, H2)

    # ---- dimensions -------------------------------------------------------
    d.dimv(v, 0, top, -2350)
    d.dimv(v, 0, s['g_top'], -3000)
    d.dimv(v, s['hook_up'] - s['lift'], s['hook_up'], 2400)
    d.dimv(v, floor, 0, 3000)
    d.dimv(v, 0, s['hook_up'], 1500)
    d.text(v, 'LIFT', 2250, (2 * s['hook_up'] - s['lift']) / 2, H2,
           al=TA.CENTER, rot=90)
    d.text(v, 'R.T.L. TO F.F.L.', 2850, floor / 2, H2, al=TA.CENTER, rot=90)
    d.text(v, 'MAX. HEIGHT ABOVE R.T.L.', -2200, top / 2, H2,
           al=TA.CENTER, rot=90)
    d.dimh(v, -s['wb'] / 2, s['wb'] / 2, -1250)
    d.dimh(v, -ecl - s['buffer'], ecl + s['buffer'], -1900)
    d.dimh(v, -g, g, top + 900)
    d.dimh(v, wi, wo, top + 900)
    d.text(v, 'L.T. WHEEL BASE', 0, -1080, H2, al=TA.CENTER)
    d.text(v, 'GIRDER C/C', 0, top + 1250, H2, al=TA.CENTER)
    level_tag(d, v, wo + 200, 0, 'R.T.L.')
    d.text(v, 'SECTION  A - A', 150, floor - 1150, H5, al=TA.CENTER)
    d.line(v, -1250, floor - 1400, 1550, floor - 1400, layer='TEXT')
    d.text(v, 'SCALE  1 : %d' % v.denom, 150, floor - 1750, H3, al=TA.CENTER)


# ----------------------------------------------------------------------------
# SECTION B-B  -  main girder detail
# ----------------------------------------------------------------------------
def draw_girder_detail(d, v, s):
    gw, gd, tf, tw = s['gw'], s['gd'], s['tf'], s['tw']
    v2 = View(0, 0, v.denom)          # local origin = girder bottom centre
    v2.ox, v2.oy = v.ox, v.oy
    d.rect(v2, -gw / 2, 0, gw, gd)
    d.solid(v2, -gw / 2, 0, gw, tf)
    d.solid(v2, -gw / 2, gd - tf, gw, tf)
    d.solid(v2, -gw / 2, tf, tw, gd - 2 * tf)
    d.solid(v2, gw / 2 - tw, tf, tw, gd - 2 * tf)
    d.rect(v2, -20, gd, 40, s['ct_rail_h'], layer='RAIL')
    d.cl(v2, 0, -260, 0, gd + 420)
    d.dimh(v2, -gw / 2, gw / 2, -420)
    d.dimv(v2, 0, gd, -gw / 2 - 420)
    d.leader(v2, [(0, gd * 0.30), (gw / 2 + 250, gd * 0.24),
                  (gw / 2 + 250, gd * 0.24)], 'DIAPHRAGM PL 8 THK')
    d.leader(v2, [(gw / 2 - tw / 2, gd * 0.62), (gw / 2 + 250, gd * 0.62),
                  (gw / 2 + 250, gd * 0.62)], 'WEB PL %d THK (2 Nos)' % tw)
    d.leader(v2, [(gw * 0.2, gd - tf / 2), (gw / 2 + 250, gd + 400),
                  (gw / 2 + 250, gd + 400)], 'FLANGE PL %d x %d THK' % (gw, tf))
    d.leader(v2, [(0, gd + s['ct_rail_h'] / 2), (gw / 2 + 250, gd + 900),
                  (gw / 2 + 250, gd + 900)], 'C.T. RAIL 40 x 40 SQ.')
    d.text(v2, 'SECTION  B - B', 0, -1250, H5, al=TA.CENTER)
    d.line(v2, -900, -1420, 900, -1420, layer='TEXT')
    d.text(v2, 'SCALE  1 : %d' % v.denom, 0, -1720, H3, al=TA.CENTER)


# ----------------------------------------------------------------------------
# sheet furniture:  border, tables, notes, title block
# ----------------------------------------------------------------------------
def draw_border(d, a):
    d.srect(5, 5, SHEET_W - 10, SHEET_H - 10)
    d.srect(20, 10, SHEET_W - 30, SHEET_H - 20)
    for i, x in enumerate(range(20, int(SHEET_W - 10), 105)):
        d.sline(x, 10, x, 15)
        d.sline(x, SHEET_H - 15, x, SHEET_H - 10)
    d.stext('A1  841 x 594', 22, 6, H2 * 0.8)
    d.stext('ALL DIMENSIONS IN mm', SHEET_W - 25, 6, H2 * 0.8, al=TA.RIGHT)


def table(d, x, ytop, w, cw, title, rows, rh=5.6, hh=8.0):
    """cw = list of column widths (sums to w).  rows = list of tuples."""
    n = len(rows)
    ybot = ytop - hh - n * rh
    d.srect(x, ybot, w, ytop - ybot, layer='TABLE')
    d.sline(x, ytop - hh, x + w, ytop - hh, layer='TABLE')
    d.stext(title, x + w / 2, ytop - hh + 2.3, H3, al=TA.CENTER, layer='TEXT')
    for i in range(1, n):
        y = ytop - hh - i * rh
        d.sline(x, y, x + w, y, layer='THIN')
    xs, acc = [], x
    for c in cw[:-1]:
        acc += c
        xs.append(acc)
        d.sline(acc, ybot, acc, ytop - hh, layer='TABLE')
    for i, r in enumerate(rows):
        y = ytop - hh - (i + 1) * rh + 1.7
        cx = x
        for j, cell in enumerate(r):
            if j == 0 and len(cw) > 2:
                d.stext(str(cell), cx + cw[j] / 2, y, H2, al=TA.CENTER)
            else:
                d.stext(str(cell), cx + 2.0, y, H2)
            cx += cw[j]
    return ybot


def draw_tables(d, s, a):
    kw_h = max(1.5, (s['cap'] * 9.81 * a.hoist_speed / 60.0) / 0.82)
    kw_h = next(k for k in (2.2, 3.7, 5.5, 7.5, 9.3, 11, 15, 18.5, 22, 30, 37)
                if k >= kw_h)
    sg = s['single']
    rows = [
        ('CRANE TYPE', ('SINGLE' if sg else 'DOUBLE')
         + ' GIRDER E.O.T., TOP RUNNING'),
        ('SAFE WORKING LOAD', '%s  TONNE' % fmt(s['cap'])),
        ('SPAN (C/C OF L.T. RAILS)', '%d' % s['span']),
        ('LIFT (HOOK TRAVEL)', '%d' % s['lift']),
        ('DUTY CLASS  IS 3177 / IS 807', '%s  /  CLASS %s' % (a.duty, a.cls)),
        ('HOISTING SPEED', '%g / %g  M/MIN  (2 SPEED)'
         % (a.hoist_speed, round(a.hoist_speed / 6.0, 1))),
        ('CROSS TRAVEL SPEED', '%g  M/MIN' % a.ct_speed),
        ('LONG TRAVEL SPEED', '%g  M/MIN' % a.lt_speed),
        ('MIN. HOOK APPROACH', '%d' % s['hook_appr']),
        ('MAX. HEIGHT ABOVE R.T.L.', '%d' % s['top']),
        ('MAIN GIRDER', 'BOX  %d D x %d W' % (s['gd'], s['gw'])),
    ]
    if sg:
        rows += [
            ('BOTTOM FLANGE / HOIST TRACK', 'PL %d x %d  (%d PROJ. EACH SIDE)'
             % (s['bfw'], s['tfb'], s['bfp'])),
            ('HOOK u/s BELOW R.T.L. (TOP)', '%d' % -s['hook_up']),
            ('HOIST TYPE', 'ELECTRIC WIRE ROPE, UNDERSLUNG'),
            ('HOIST TROLLEY', '4 WHEEL Ø%d, 2 DRIVEN'
             % s['htw_dia']),
            ('TROLLEY WHEEL BASE', '%d' % s['htwb']),
        ]
    else:
        rows += [
            ('GIRDER C/C', '%d' % s['gcc']),
            ('HOOK u/s ABOVE R.T.L. (TOP)', '%d' % s['hook_up']),
            ('C.T. RAIL', '40 x 40 SQ. BAR'),
            ('CRAB WHEEL BASE / GAUGE', '%d  /  %d' % (s['cwb'], s['gcc'])),
        ]
    rows += [
        ('No. OF L.T. WHEELS', '4  (2 DRIVEN), DOUBLE FLANGED'),
        ('L.T. WHEEL DIA / WHEEL BASE', 'Ø%d  /  %d' % (s['dw'], s['wb'])),
        ('L.T. RAIL  (BY OTHERS)', 'C.R. - 60'),
        ('ROPE REEVING', '4 FALL'),
        ('WIRE ROPE  IS 2266', 'Ø%d,  6 x 36  IWRC' % a.rope_dia),
        ('HOOK  IS 15560 / IS 3815', 'FORGED, SHANK TYPE, C/W LATCH'),
        ('HOIST MOTOR (APPROX)', '%g kW,  40%% C.D.C.' % kw_h),
        ('C.T. / L.T. MOTOR (APPROX)',
         ('0.4 kW  /  2 x 0.75 kW' if sg else '1.5 kW  /  2 x 1.1 kW')),
        ('BRIDGE WEIGHT (APPROX)', '%.1f  T' % s['w_bridge']),
        ('%s WEIGHT (APPROX)' % s['w_hoist_name'], '%.1f  T' % s['w_crab']),
        ('TOTAL CRANE WEIGHT (APPROX)', '%.1f  T' % s['w_total']),
        ('POWER SUPPLY', '415 V, 3 PH, 50 Hz, AC'),
        ('CONTROL VOLTAGE', '110 V AC'),
        ('CURRENT COLLECTION', '4 POLE D.S.L.  /  FESTOON'),
        ('OPERATION', 'PENDANT FROM FLOOR'),
    ]
    rows = [(i + 1, a_, b_) for i, (a_, b_) in enumerate(rows)]
    y = table(d, 655, 580, 176, [8, 92, 76], 'TECHNICAL  PARTICULARS', rows)

    wl = [
        ('MAX. WHEEL LOAD  (STATIC)', '%.2f  T' % s['wl_max']),
        ('MIN. WHEEL LOAD  (STATIC)', '%.2f  T' % s['wl_min']),
        ('VERTICAL IMPACT FACTOR', '1.25'),
        ('LATERAL SURGE / RAIL', '5 %% OF (S.W.L. + %s WT.)'
         % s['w_hoist_name']),
        ('LONGITUDINAL BRAKING FORCE', '5 % OF WHEEL LOADS'),
        ('WHEELS PER RUNWAY RAIL', '2  @  %d C/C' % s['wb']),
        ('DEFLECTION LIMIT (SPAN/750)', '%.1f  mm' % s['defl']),
        ('MID SPAN CAMBER (SPAN/1000)', '%d  mm  UPWARD' % s['camber']),
    ]
    y = table(d, 655, y - 12, 176, [100, 76],
              'WHEEL  LOADS  FOR  RUNWAY  DESIGN', wl)

    clr = [('MIN. CLEARANCE ABOVE CRANE', '200  mm'),
           ('MIN. SIDE CLEARANCE', '100  mm'),
           ('R.T.L. TO F.F.L. REQUIRED', '%d  mm' % -s['floor']),
           ('HEADROOM UNDER HOOK (LOWEST)', '600  mm ABOVE F.F.L.'),
           ('MAINTENANCE ACCESS',
            'WALKWAY' if not sg else 'MOBILE PLATFORM')]
    y = table(d, 655, y - 12, 176, [104, 72], 'CLEARANCES  REQUIRED', clr)

    scope = [('CRANE BRIDGE, END CARRIAGES', 'MANUFACTURER'),
             (('HOIST, TROLLEY, PANEL' if sg
               else 'CRAB, WALKWAY, HANDRAIL, PANEL'), 'MANUFACTURER'),
             ('RUNWAY GIRDERS, COLUMNS, CIVIL', 'PURCHASER'),
             ('CRANE RAILS, CLAMPS, STOPPERS', 'PURCHASER'),
             ('D.S.L. AND FEEDER CABLE', 'PURCHASER'),
             ('ERECTION, ALIGNMENT, LOAD TEST', 'MANUFACTURER')]
    y = table(d, 655, y - 12, 176, [110, 66], 'SCOPE  OF  SUPPLY', scope)

    leg = [('R.T.L.', 'RAIL TOP LEVEL'), ('F.F.L.', 'FINISHED FLOOR LEVEL'),
           ('S.W.L.', 'SAFE WORKING LOAD'), ('D.S.L.', 'DOWN SHOP LEAD'),
           ('C.T. / L.T.', 'CROSS TRAVEL / LONG TRAVEL'),
           ('D.F.', 'DOUBLE FLANGED'), ('C.D.C.', 'CYCLIC DUTY CYCLE')]
    y = table(d, 655, y - 12, 176, [42, 134], 'LEGEND', leg)

    rev = [(a.rev, 'ISSUED FOR APPROVAL', a.date)]
    table(d, 655, y - 12, 176, [18, 118, 40], 'REVISIONS', rev)


NOTES = [
    'ALL DIMENSIONS ARE IN MILLIMETRES AND ALL LEVELS IN METRES UNLESS NOTED OTHERWISE.',
    'DO NOT SCALE THE DRAWING. WORK TO FIGURED DIMENSIONS ONLY.',
    'CRANE TO BE DESIGNED, MANUFACTURED, TESTED AND INSPECTED AS PER IS 3177 AND IS 807. '
    'STRUCTURAL STEEL TO IS 2062 GR. E250 QUALITY BR; WELDING AS PER IS 816 / IS 9595 '
    'BY QUALIFIED WELDERS.',
    'MAIN GIRDERS ARE WELDED BOX SECTIONS WITH VERTICAL DIAPHRAGMS AT {DIA} C/C AND '
    'HORIZONTAL STIFFENERS AS REQUIRED. REFER SECTION B-B.',
    'MAIN GIRDERS TO BE CAMBERED {CAM} mm UPWARD AT MID SPAN. VERTICAL DEFLECTION UNDER '
    'FULL RATED LOAD LIMITED TO SPAN / 750 = {DEF} mm.',
    'RUNWAY GIRDERS, CRANE RAILS (C.R.-60), STOPPERS AND D.S.L. ARE IN THE SCOPE OF THE '
    'PURCHASER UNLESS STATED OTHERWISE.',
    'RAIL LAYING TOLERANCE : RAIL SPAN +/- 5 mm, RAIL TOP LEVEL +/- 3 mm, DIFFERENCE IN '
    'LEVEL BETWEEN THE TWO RAILS +/- 5 mm, RAIL STRAIGHTNESS 1 mm IN 2 m.',
    'ALL FOUR L.T. WHEELS ARE DOUBLE FLANGED, FORGED EN-8 / EN-9, RIM HARDENED, MOUNTED '
    'ON ANTI-FRICTION BEARINGS. TWO WHEELS DRIVEN.',
    'ELECTRO-HYDRAULIC THRUSTOR / ELECTRO-MAGNETIC BRAKES PROVIDED ON HOIST, C.T. AND '
    'L.T. MOTIONS. HOIST BRAKE TORQUE MIN. 150 % OF FULL LOAD MOTOR TORQUE.',
    'ROTARY GEARED PLUS GRAVITY TYPE LIMIT SWITCHES ON HOIST (UP AND DOWN); LEVER TYPE '
    'LIMIT SWITCHES ON C.T. AND L.T. MOTIONS.',
    'RUBBER BUFFERS PROVIDED AT ALL FOUR CORNERS OF THE END CARRIAGES AND ON THE CRAB. '
    'END STOPPERS ON THE RUNWAY BY PURCHASER.',
    'CRANE OPERATED BY PENDANT PUSH BUTTON STATION SUSPENDED FROM A FESTOON C-TRACK; '
    'PENDANT HEIGHT 900 ABOVE F.F.L. RADIO REMOTE CONTROL OPTIONAL.',
    'MINIMUM CLEARANCE OF 200 mm ABOVE THE HIGHEST POINT OF THE CRANE AND 100 mm AT THE '
    'SIDES TO BE MAINTAINED FROM ANY BUILDING MEMBER.',
    'WALKWAY OF 6 THK CHEQUERED PLATE WITH 1050 HIGH HANDRAIL, MID RAIL AND 100 TOE '
    'GUARD PROVIDED ON ONE SIDE OVER THE FULL SPAN.',
    'S.W.L. TO BE PAINTED ON BOTH SIDES OF THE MAIN GIRDER IN 150 HIGH LETTERS.',
    'SURFACE PREPARATION SA 2.5; TWO COATS EPOXY ZINC PHOSPHATE PRIMER (2 x 40 MICRON) '
    'AND TWO COATS POLYURETHANE FINISH (2 x 30 MICRON); TOTAL D.F.T. 140 MICRON. '
    'FINISH SHADE : SIGNAL YELLOW.',
    'CRANE TO BE LOAD TESTED AT 125 % OF RATED CAPACITY AFTER ERECTION IN THE PRESENCE '
    'OF THE PURCHASER / STATUTORY INSPECTOR AS PER IS 807.',
    'WEIGHTS AND WHEEL LOADS SHOWN ARE INDICATIVE, FOR RUNWAY DESIGN ONLY, AND SHALL BE '
    'CONFIRMED AT THE DETAILED ENGINEERING STAGE.',
    'ELECTRICALS TO IS 732 / IS 3177; ALL ENCLOSURES MIN. IP-54. EARTHING OF THE CRANE '
    'STRUCTURE THROUGH THE 4th D.S.L. POLE.',
    'THIS IS A GENERAL ARRANGEMENT DRAWING ISSUED FOR APPROVAL - NOT FOR FABRICATION.',
]


def notes_for(s):
    n = list(NOTES)
    if s['single']:
        n[3] = ('MAIN GIRDER IS A WELDED BOX SECTION WHOSE BOTTOM FLANGE '
                'PROJECTS {PRJ} EACH SIDE OF THE WEBS TO FORM THE HOIST '
                'RUNNING TRACK. VERTICAL DIAPHRAGMS AT {DIA} C/C. '
                'REFER SECTION B-B.')
        n[13] = ('NO WALKWAY IS PROVIDED ON THIS CRANE. ACCESS TO THE HOIST '
                 'AND GIRDER FOR MAINTENANCE IS BY MOBILE PLATFORM FROM '
                 'FLOOR LEVEL.')
        n.insert(8, 'HOIST IS A STANDARD ELECTRIC WIRE ROPE HOIST ON A FOUR '
                    'WHEEL UNDERSLUNG TROLLEY RUNNING ON THE GIRDER BOTTOM '
                    'FLANGE, TWO TROLLEY WHEELS DRIVEN.')
        n.insert(9, 'BOTTOM FLANGE RUNNING SURFACES TO BE FREE OF WELD '
                    'SPATTER AND SQUARE TO THE WEB; MISMATCH AT ANY JOINT IN '
                    'THE HOIST TRACK LIMITED TO 0.5 mm.')
    return n


def draw_notes(d, s):
    import textwrap
    x0, xw, ytop = 205, 217, 168.0
    d.stext('GENERAL  NOTES', x0, ytop, H3)
    d.sline(x0, ytop - 1.8, x0 + 47, ytop - 1.8, layer='TEXT')
    lines = []
    for i, n in enumerate(notes_for(s), 1):
        n = n.replace('{DIA}', '%d' % s['diaph']).replace(
            '{CAM}', '%d' % s['camber']).replace(
            '{DEF}', '%.1f' % s['defl']).replace(
            '{PRJ}', '%d' % s.get('bfp', 0))
        wrapped = textwrap.wrap(n, 76)
        lines.append(('%2d.' % i, wrapped[0]))
        for w in wrapped[1:]:
            lines.append(('', w))
        lines.append(('', ''))
    half = (len(lines) + 1) // 2
    pitch = min(4.6, (ytop - 16.0) / max(half, 1))
    for col, chunk in enumerate((lines[:half], lines[half:])):
        cx = x0 + col * (xw + 6)
        y = ytop - 6.5
        for tag, txt in chunk:
            if tag:
                d.stext(tag, cx, y, H2)
            if txt:
                d.stext(txt, cx + 7, y, H2)
            y -= pitch


def draw_titleblock(d, s, a):
    x, y, w, h = 655, 15, 176, 70
    d.srect(x, y, w, h, layer='BORDER')
    for yy in (27, 39, 51, 69):
        d.sline(x, yy, x + w, yy, layer='BORDER')
    for xx, y1, y2 in ((x + 120, 15, 27), (x + 60, 27, 39), (x + 120, 27, 39),
                       (x + 59, 39, 51), (x + 118, 39, 51)):
        d.sline(xx, y1, xx, y2, layer='BORDER')

    def cell(cx, cy, cap, val, hv=H3):
        d.stext(cap, cx + 2, cy + 8.0, H2 * 0.8, layer='THIN')
        d.stext(val, cx + 2, cy + 2.2, hv)

    cell(x, 15, 'DRAWING No.', a.drg_no)
    cell(x + 120, 15, 'REV.', a.rev)
    cell(x, 27, 'SCALE', 'AS SHOWN')
    cell(x + 60, 27, 'DATE', a.date)
    cell(x + 120, 27, 'SHEET', '1 OF 1')
    cell(x, 39, 'DRAWN', a.drawn, H2)
    cell(x + 59, 39, 'CHECKED', a.checked, H2)
    cell(x + 118, 39, 'APPROVED', a.approved, H2)
    d.stext('GENERAL  ARRANGEMENT', x + w / 2, 63.0, H3, al=TA.CENTER)
    d.stext('%g T x %d MM SPAN' % (s['cap'], s['span']), x + w / 2, 56.5, H5,
            al=TA.CENTER)
    d.stext(('SINGLE' if s['single'] else 'DOUBLE')
            + ' GIRDER E.O.T. CRANE, TOP RUNNING',
            x + w / 2, 52.5, H2, al=TA.CENTER)
    d.stext(a.client.upper(), x + 2, 78.0, H4)
    d.stext(a.project.upper(), x + 2, 71.5, H2)


# ----------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--type', choices=('single', 'double'),
                   default='single', help='girder configuration')
    p.add_argument('--capacity', type=float, default=5.0, help='SWL in tonne')
    p.add_argument('--span', type=float, default=13200.0, help='c/c of LT rails')
    p.add_argument('--lift', type=float, default=6000.0)
    p.add_argument('--hook-approach', type=float, default=None)
    p.add_argument('--girder-cc', type=float, default=2000.0)
    p.add_argument('--girder-depth', type=float, default=None)
    p.add_argument('--girder-width', type=float, default=None)
    p.add_argument('--wheel-base', type=float, default=2500.0)
    p.add_argument('--hoist-speed', type=float, default=5.0)
    p.add_argument('--ct-speed', type=float, default=20.0)
    p.add_argument('--lt-speed', type=float, default=25.0)
    p.add_argument('--rope-dia', type=float, default=12.0)
    p.add_argument('--duty', default='M5')
    p.add_argument('--cls', default='II')
    p.add_argument('--client', default='CLIENT NAME')
    p.add_argument('--project', default='PROPOSED WORKSHOP - MATERIAL HANDLING')
    p.add_argument('--drg-no', default='AUTO')
    p.add_argument('--rev', default='R0')
    p.add_argument('--date', default='30-08-2026')
    p.add_argument('--drawn', default='---')
    p.add_argument('--checked', default='---')
    p.add_argument('--approved', default='---')
    p.add_argument('--out', default='EOT_CRANE_GA_SG.dxf')
    a = p.parse_args()
    if a.hook_approach is None:
        a.hook_approach = 800.0 if a.type == 'single' else 1000.0
    if a.drg_no == 'AUTO':
        a.drg_no = 'GA-EOT-%s-%02dT-%d-01' % (
            'SG' if a.type == 'single' else 'DG', a.capacity, a.span)

    s = build_spec(a)
    d = Dwg()
    draw_border(d, a)
    if s['single']:
        draw_elevation_sg(d, View(100, 480, 50), s)
        draw_plan_sg(d, View(100, 355, 50), s)
        draw_section_sg(d, View(530, 480, 30), s)
        draw_girder_detail_sg(d, View(105, 132, 20), s)
    else:
        draw_elevation(d, View(100, 480, 50), s)
        draw_plan(d, View(100, 355, 50), s)
        draw_section(d, View(530, 450, 30), s)
        draw_girder_detail(d, View(105, 122, 20), s)
    draw_tables(d, s, a)
    draw_notes(d, s)
    draw_titleblock(d, s, a)
    d.doc.saveas(a.out)

    print('%-34s %s' % ('written', a.out))
    for k in ('gd', 'gw', 'wb', 'top', 'w_bridge', 'w_crab', 'w_total',
              'wl_max', 'wl_min', 'defl', 'camber', 'floor'):
        print('  %-12s %s' % (k, round(s[k], 2)))




# ============================================================================
# SINGLE GIRDER  -  underslung electric wire rope hoist
# ============================================================================
def girder_section_sg(d, v, cx, s):
    """Box girder with a wide bottom flange forming the hoist running track."""
    gw, gd, tf, tfb, tw = s['gw'], s['gd'], s['tf'], s['tfb'], s['tw']
    bf, y0, y1 = s['bfw'], s['g_bot'], s['g_top']
    d.poly(v, [(cx - bf / 2, y0), (cx + bf / 2, y0), (cx + bf / 2, y0 + tfb),
               (cx + gw / 2, y0 + tfb), (cx + gw / 2, y1), (cx - gw / 2, y1),
               (cx - gw / 2, y0 + tfb), (cx - bf / 2, y0 + tfb)], close=True)
    d.solid(v, cx - bf / 2, y0, bf, tfb)                  # bottom flange
    d.solid(v, cx - gw / 2, y1 - tf, gw, tf)              # top flange
    d.solid(v, cx - gw / 2, y0 + tfb, tw, gd - tf - tfb)  # webs
    d.solid(v, cx + gw / 2 - tw, y0 + tfb, tw, gd - tf - tfb)
    d.cl(v, cx, y0 - 260, cx, y1 + 300)


def hoist(d, v, cx, s, along_span):
    """Electric wire rope hoist on a 4-wheel underslung trolley."""
    tw_r = s['htw_dia'] / 2.0
    if along_span:                       # seen along the runway (elevation)
        whl, half = s['htwb'] / 2.0, s['htwb'] / 2.0 + 190
        blen, offs = s['hb_len'], (-240, -80, 80, 240)
    else:                                # seen along the span (section A-A)
        whl, half = s['gw'] / 2.0 + s['bfp'] / 2.0, s['bfw'] / 2.0 + 45
        blen, offs = s['hb_wid'], (-70, 70)
    d.rect(v, cx - half, s['ht_bot'], 2 * half, s['ht_top'] - s['ht_bot'],
           layer='MECH')
    for o in (-whl, whl):
        d.circ(v, cx + o, s['ht_cl'], tw_r, layer='MECH')
    hb, ht = s['hb_bot'], s['hb_top']
    d.rect(v, cx - blen / 2, hb, blen, ht - hb, layer='MECH')
    if along_span:                       # drum in full length + motor
        d.rect(v, cx - blen / 2 + 120, hb + 60, blen * 0.55, s['drum_dia'],
               layer='MECH')
        d.cl(v, cx - blen / 2 + 40, hb + 60 + s['drum_dia'] / 2,
             cx + blen / 2 - 40, hb + 60 + s['drum_dia'] / 2)
        d.rect(v, cx + blen * 0.16, hb + 40, blen * 0.30, ht - hb - 80,
               layer='MECH')
    else:                                # drum end-on
        d.circ(v, cx, hb + 60 + s['drum_dia'] / 2, s['drum_dia'] / 2,
               layer='MECH')
    for o in offs:
        d.line(v, cx + o, hb, cx + o * 0.7, s['blk_top'], layer='THIN')
    hook_block(d, v, cx, s['blk_top'], s)


def draw_elevation_sg(d, v, s):
    SP, gd = s['span'], s['gd']
    gl, gr = -s['g_ovh'], SP + s['g_ovh']
    ecw = s['ec_w'] / 2.0

    for cx in (0.0, SP):
        d.poly(v, [(cx - 52, 0), (cx + 52, 0), (cx + 52, -35), (cx + 30, -45),
                   (cx + 30, -50), (cx + 55, -60), (cx - 55, -60),
                   (cx - 30, -50), (cx - 30, -45), (cx - 52, -35)],
               layer='RAIL', close=True)
        d.rect(v, cx - 150, -85, 300, 25, layer='THIN')
        d.rect(v, cx - 6, -640, 12, 555, layer='THIN')
        d.rect(v, cx - 150, -665, 300, 25, layer='THIN')
        d.line(v, cx - 190, -85, cx + 190, -85, layer='THIN')
        d.brk(v, cx - 190, cx + 190, -720, amp=45)
        d.cl(v, cx, 780, cx, -800)
        d.rect(v, cx - ecw, s['ec_bot'], s['ec_w'], s['ec_top'] - s['ec_bot'])
        d.circ(v, cx, s['dw'] / 2, s['dw'] / 2, layer='MECH')
        d.circ(v, cx, s['dw'] / 2, 55, layer='MECH')

    # ---- main girder ------------------------------------------------------
    d.rect(v, gl, s['g_bot'], gr - gl, gd)
    d.line(v, gl, s['g_bot'] + s['tfb'], gr, s['g_bot'] + s['tfb'], layer='THIN')
    d.line(v, gl, s['g_top'] - s['tf'], gr, s['g_top'] - s['tf'], layer='THIN')
    x = s['diaph']
    while x < SP:
        d.line(v, x, s['g_bot'] + s['tfb'], x, s['g_top'] - s['tf'],
               layer='HIDDEN')
        x += s['diaph']
    d.text(v, 'S.W.L.  %s TONNE' % fmt(s['cap']), SP * 0.74,
           s['g_bot'] + gd * 0.38, H4, al=TA.CENTER)

    hoist(d, v, SP / 2.0, s, along_span=True)
    for hx in (s['hook_appr'], SP - s['hook_appr']):
        d.cl(v, hx, s['g_top'] + 500, hx, s['hook_up'] - 300)

    # ---- panel, D.S.L., festoon, pendant ----------------------------------
    d.rect(v, 1500, -350, 900, 700, layer='MECH')
    d.line(v, 1500, 350, 2400, -350, layer='MECH')
    d.line(v, 1950, 350, 1950, s['g_bot'], layer='THIN')
    d.leader(v, [(2400, 120), (3100, -1250), (3260, -1250)],
             'CRANE CONTROL PANEL')
    d.rect(v, -1450, -420, 260, 620, layer='MECH')
    d.poly(v, [(-ecw, 320), (-950, 220), (-1190, 130)], layer='MECH')
    d.leader(v, [(-1320, -420), (-1500, -1900), (-1440, -1900)],
             '4 POLE D.S.L. WITH CURRENT COLLECTOR (BY OTHERS)')
    d.line(v, 3000, s['g_top'] - 120, SP - 1600, s['g_top'] - 120, layer='THIN')
    for fx in range(3800, int(SP - 1600), 1600):
        d.line(v, fx, s['g_top'] - 120, fx, s['g_top'] - 330, layer='THIN')
    d.line(v, 5400, s['g_bot'] - 40, 5400, -1150, layer='THIN')
    d.rect(v, 5270, -1480, 260, 330, layer='MECH')
    d.leader(v, [(5530, -1310), (6400, -1500), (6560, -1500)],
             'PENDANT PUSH BUTTON STATION')
    d.leader(v, [(9800, s['g_top'] - 220), (10300, 1900), (10460, 1900)],
             'FESTOON CABLE ON C-TRACK')
    d.leader(v, [(SP / 2 - s['hb_len'] / 2, s['hb_top'] - 90), (4600, -700),
                 (4440, -700)], 'ELECTRIC WIRE ROPE HOIST ON UNDERSLUNG',
             al=TA.RIGHT, dx=-60, dy=40)
    d.text(v, 'TROLLEY - REFER SECTION A-A', 4440, -700 - 220, H3, al=TA.RIGHT)

    # ---- dimensions -------------------------------------------------------
    ytop = s['top'] + 1400
    d.dimh(v, 0, s['hook_appr'], ytop)
    d.dimh(v, s['hook_appr'], SP - s['hook_appr'], ytop)
    d.dimh(v, SP - s['hook_appr'], SP, ytop)
    d.dimh(v, 0, SP, ytop + 900)
    d.text(v, 'SPAN  C/C OF L.T. RAILS', SP / 2, ytop + 1450, H3, al=TA.CENTER)
    d.text(v, 'HOOK APPROACH', s['hook_appr'] / 2, ytop + 320, H2, al=TA.CENTER)
    d.dimv(v, s['g_bot'], s['g_top'], gl - 700)
    d.dimv(v, 0, s['top'], gl - 1500)
    d.text(v, 'MAX. HEIGHT ABOVE R.T.L.', gl - 2500, s['top'] / 2, H2,
           al=TA.CENTER, rot=90)
    d.dimv(v, s['hook_up'], 0, gr + 700)
    d.text(v, 'HOOK u/s BELOW R.T.L.', gr + 1500, s['hook_up'] / 2, H2,
           al=TA.CENTER, rot=90)

    d.leader(v, [(SP * 0.30, s['g_bot'] + gd / 2), (5200, 1700), (5040, 1700)],
             'MAIN GIRDER - BOX SECTION (SEE SECTION B-B)',
             al=TA.RIGHT, dx=-60, dy=40)
    d.leader(v, [(s['diaph'] * 5, s['g_top'] - 250), (7900, 1500),
                 (8060, 1500)], 'DIAPHRAGMS @ %d C/C' % s['diaph'])
    sect_mark(d, v, SP / 2, 1500, -1900, 'A')
    d.text(v, 'FRONT  ELEVATION', SP / 2, -2900, H5, al=TA.CENTER)
    d.line(v, SP / 2 - 1500, -3050, SP / 2 + 1500, -3050, layer='TEXT')
    d.text(v, 'SCALE  1 : %d' % v.denom, SP / 2, -3350, H3, al=TA.CENTER)


def draw_plan_sg(d, v, s):
    SP = s['span']
    gl, gr = -s['g_ovh'], SP + s['g_ovh']
    ecw, ecl = s['ec_w'] / 2.0, s['ec_len'] / 2.0
    gw, bf = s['gw'], s['bfw']

    for cx in (0.0, SP):
        for o in (-52, 52):
            d.line(v, cx + o, -ecl - 1400, cx + o, ecl + 1400, layer='RAIL')
        d.cl(v, cx, -ecl - 1700, cx, ecl + 1700)
        d.rect(v, cx - ecw, -ecl, s['ec_w'], s['ec_len'])
        for o in (-1, 1):
            d.rect(v, cx - 90, o * ecl, 180, o * s['buffer'], layer='MECH')
            d.rect(v, cx - 62, o * s['wb'] / 2 - s['dw'] / 2, 124, s['dw'],
                   layer='MECH')
            d.cl(v, cx - 260, o * s['wb'] / 2, cx + 260, o * s['wb'] / 2)
        if cx == 0.0:
            d.leader(v, [(cx, s['wb'] / 2), (cx + 900, ecl + 900),
                         (cx + 1060, ecl + 900)], 'D.F. WHEEL Ø%d' % s['dw'])

    # main girder: box outline plus the projecting bottom flange (hoist track)
    for o in (-bf / 2, bf / 2):
        d.line(v, gl, o, gr, o, layer='THIN')
    d.rect(v, gl, -gw / 2, gr - gl, gw)
    d.cl(v, gl - 500, 0, gr + 500, 0)
    x = s['diaph']
    while x < SP:
        d.line(v, x, -gw / 2, x, gw / 2, layer='HIDDEN')
        x += s['diaph']

    # hoist trolley
    cx = SP / 2.0
    d.rect(v, cx - s['hb_len'] / 2, -s['hb_wid'] / 2, s['hb_len'], s['hb_wid'],
           layer='MECH')
    d.rect(v, cx - s['htwb'] / 2 - 190, -bf / 2 - 45, s['htwb'] + 380, bf + 90,
           layer='MECH')
    for ox in (-s['htwb'] / 2, s['htwb'] / 2):
        for oy in (-(s['gw'] / 2 + s['bfp'] / 2), s['gw'] / 2 + s['bfp'] / 2):
            d.rect(v, cx + ox - s['htw_dia'] / 2, oy - 30, s['htw_dia'], 60,
                   layer='MECH')
    d.cl(v, cx, -s['hb_wid'] / 2 - 500, cx, s['hb_wid'] / 2 + 500)
    d.circ(v, cx, 0, 170, layer='MECH')
    d.leader(v, [(cx - 250, -s['hb_wid'] / 2 - 100), (cx - 1350, -3050),
                 (cx - 1500, -3050)], 'HOIST + TROLLEY (C.T. MOTION)',
             al=TA.RIGHT, dx=-60, dy=40)

    d.rect(v, 1500, bf / 2 + 200, 900, 700, layer='MECH')
    d.rect(v, -1450, -ecl - 1400, 260, 2 * (ecl + 1400), layer='MECH')
    for hx in (s['hook_appr'], SP - s['hook_appr']):
        d.cl(v, hx, -ecl - 600, hx, ecl + 600)
    sect_mark2(d, v, SP * 0.63, -bf / 2 - 900, bf / 2 + 900, 'B')

    yb = -ecl - 2100
    d.dimh(v, 0, SP, yb)
    d.dimh(v, gl, gr, yb - 900)
    d.text(v, 'SPAN  C/C OF L.T. RAILS', SP / 2, yb + 260, H2, al=TA.CENTER)
    d.dimv(v, -bf / 2, bf / 2, gr + 700)
    d.dimv(v, -s['wb'] / 2, s['wb'] / 2, gr + 1500)
    d.dimv(v, -ecl - s['buffer'], ecl + s['buffer'], gr + 2300)
    d.text(v, 'B/FLANGE', gr + 500, 0, H2, al=TA.CENTER, rot=90)
    d.text(v, 'L.T. WHEEL BASE', gr + 1300, 0, H2, al=TA.CENTER, rot=90)
    d.text(v, 'OVER BUFFERS', gr + 2100, 0, H2, al=TA.CENTER, rot=90)
    d.text(v, 'PLAN', SP / 2, yb - 2400, H5, al=TA.CENTER)
    d.line(v, SP / 2 - 900, yb - 2600, SP / 2 + 900, yb - 2600, layer='TEXT')
    d.text(v, 'SCALE  1 : %d' % v.denom, SP / 2, yb - 2900, H3, al=TA.CENTER)


def draw_section_sg(d, v, s):
    ecl = s['ec_len'] / 2.0
    top, floor = s['top'], s['floor']

    d.poly(v, [(-2200, 0), (2200, 0), (2200, -35), (2050, -45), (2050, -50),
               (2200, -60), (-2200, -60), (-2050, -50), (-2050, -45),
               (-2200, -35)], layer='RAIL', close=True)
    d.line(v, -2200, -35, 2200, -35, layer='RAIL')
    d.rect(v, -2200, -85, 4400, 25, layer='THIN')
    d.rect(v, -2200, -725, 4400, 25, layer='THIN')
    d.line(v, -2200, -60, -2200, -725, layer='THIN')
    d.line(v, 2200, -60, 2200, -725, layer='THIN')
    d.rect(v, -1700, floor, 400, -725 - floor, layer='BUILDING')
    d.leader(v, [(1500, -350), (1080, -1250), (1140, -1250)],
             'RUNWAY GIRDER, RAIL', h=H2)
    d.text(v, 'AND COLUMN BY OTHERS', 1200, -1250 + 40 - 150, H2)

    d.rect(v, -ecl, s['ec_bot'], s['ec_len'], s['ec_top'] - s['ec_bot'])
    for o in (-1, 1):
        d.circ(v, o * s['wb'] / 2, s['dw'] / 2, s['dw'] / 2, layer='MECH')
        d.circ(v, o * s['wb'] / 2, s['dw'] / 2, 55, layer='MECH')
        d.rect(v, o * ecl, 250, o * s['buffer'], 220, layer='MECH')
        d.cl(v, o * s['wb'] / 2, -260, o * s['wb'] / 2, 620)

    girder_section_sg(d, v, 0.0, s)
    hoist(d, v, 0.0, s, along_span=False)
    lo_top = s['hook_up'] - s['lift'] + 970.0 * s['hk']
    hook_block(d, v, 0.0, lo_top, s, ghost=True)
    for o in (-70, 70):
        d.line(v, o * 0.7, s['hook_up'] - 250, o * 0.7, lo_top, layer='HIDDEN')
    d.brk(v, -900, 900, (s['hook_up'] - 300 + lo_top + 500) / 2.0, amp=110)

    d.line(v, -2600, top + 200, 2600, top + 200, layer='BUILDING')
    d.text(v, 'U/S OF ROOF TRUSS (BY OTHERS)', 2600, top + 330, H2, al=TA.RIGHT)
    d.dimv(v, top, top + 200, -1400, text='MIN.200')
    d.hatch45(v, -2600, 2600, floor, depth=200, pitch=320)
    d.text(v, 'F.F.L.', -2600, floor - 500, H2)

    d.dimv(v, 0, top, -2350)
    d.dimv(v, s['hook_up'], 0, -3000)
    d.dimv(v, s['hook_up'] - s['lift'], s['hook_up'], 2400)
    d.dimv(v, floor, 0, 3000)
    d.text(v, 'LIFT', 2250, (2 * s['hook_up'] - s['lift']) / 2, H2,
           al=TA.CENTER, rot=90)
    d.text(v, 'R.T.L. TO F.F.L.', 2850, floor / 2, H2, al=TA.CENTER, rot=90)
    d.text(v, 'MAX. HEIGHT ABOVE R.T.L.', -2200, top / 2, H2,
           al=TA.CENTER, rot=90)
    d.dimh(v, -s['wb'] / 2, s['wb'] / 2, -1250)
    d.dimh(v, -ecl - s['buffer'], ecl + s['buffer'], -1900)
    d.dimh(v, -s['bfw'] / 2, s['bfw'] / 2, top + 900)
    d.text(v, 'L.T. WHEEL BASE', 0, -1080, H2, al=TA.CENTER)
    d.text(v, 'BOTTOM FLANGE', 0, top + 1250, H2, al=TA.CENTER)
    level_tag(d, v, 1900, 0, 'R.T.L.')
    d.text(v, 'SECTION  A - A', 150, floor - 1000, H5, al=TA.CENTER)
    d.line(v, -1250, floor - 1250, 1550, floor - 1250, layer='TEXT')
    d.text(v, 'SCALE  1 : %d' % v.denom, 150, floor - 1600, H3, al=TA.CENTER)


def draw_girder_detail_sg(d, v, s):
    gw, gd, tf, tfb, tw = s['gw'], s['gd'], s['tf'], s['tfb'], s['tw']
    bf, bp = s['bfw'], s['bfp']
    v2 = View(0, 0, v.denom)
    v2.ox, v2.oy = v.ox, v.oy
    s2 = dict(s, g_bot=0.0, g_top=gd)
    girder_section_sg(d, v2, 0.0, s2)
    # hoist trolley wheel riding on the flange projection
    for o in (-1, 1):
        d.circ(v2, o * (gw / 2 + bp / 2), tfb + s['htw_dia'] / 2,
               s['htw_dia'] / 2, layer='HIDDEN')
    d.dimh(v2, -bf / 2, bf / 2, -900)
    d.dimh(v2, -gw / 2, gw / 2, -420)
    d.dimv(v2, 0, gd, -bf / 2 - 500)
    ex = gw / 2 + 250
    for src, lvl, txt in (
            ((gw / 2 + bp / 2, tfb / 2), 0.03,
             'BOTTOM FLANGE PL %d x %d' % (bf, tfb)),
            ((gw / 2 + bp / 2, tfb + s['htw_dia'] / 2), 0.19,
             'TROLLEY WHEEL Ø%d' % s['htw_dia']),
            ((0, gd * 0.38), 0.38, 'DIAPHRAGM PL 8 THK'),
            ((gw / 2 - tw / 2, gd * 0.66), 0.66,
             'WEB PL %d THK (2 Nos)' % tw)):
        d.leader(v2, [src, (ex, gd * lvl), (ex, gd * lvl)], txt)
    d.leader(v2, [(gw * 0.2, gd - tf / 2), (ex, gd + 400), (ex, gd + 400)],
             'TOP FLANGE PL %d x %d' % (gw, tf))
    d.text(v2, 'SECTION  B - B', 0, -1700, H5, al=TA.CENTER)
    d.line(v2, -900, -1870, 900, -1870, layer='TEXT')
    d.text(v2, 'SCALE  1 : %d' % v.denom, 0, -2170, H3, al=TA.CENTER)

if __name__ == '__main__':
    main()
