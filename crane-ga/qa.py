import sys, ezdxf
from ezdxf import bbox

doc = ezdxf.readfile(sys.argv[1]); msp = doc.modelspace()
S = 50.0
FRAME = (20, 10, 831, 584)

def rect(e):
    try:
        b = bbox.extents([e], fast=False)
    except Exception:
        return None
    if not b.has_data: return None
    return (b.extmin.x/S, b.extmin.y/S, b.extmax.x/S, b.extmax.y/S)

out = []
texts = []
for e in msp:
    r = rect(e)
    if r is None: continue
    if e.dxftype() == 'TEXT':
        texts.append((r, e.dxf.text, e.dxf.layer))
    if r[0] < FRAME[0]-0.5 or r[1] < FRAME[1]-0.5 or r[2] > FRAME[2]+0.5 or r[3] > FRAME[3]+0.5:
        lbl = e.dxf.text[:42] if e.dxftype()=='TEXT' else ''
        out.append('OUTSIDE %-12s %-34s (%.0f,%.0f)-(%.0f,%.0f)' % (e.dxftype(), lbl, *r))

print('--- outside frame: %d' % len(out))
for o in out[:40]: print(' ', o)

def ov(a, b):
    x = min(a[2], b[2]) - max(a[0], b[0])
    y = min(a[3], b[3]) - max(a[1], b[1])
    return x, y

clash = []
for i in range(len(texts)):
    for j in range(i+1, len(texts)):
        dx, dy = ov(texts[i][0], texts[j][0])
        if dx > 0.8 and dy > 0.8:
            clash.append((round(dx*dy,1), texts[i][1][:34], texts[j][1][:34],
                          round(texts[i][0][0]), round(texts[i][0][1])))
clash.sort(reverse=True)
print('--- text/text overlaps: %d' % len(clash))
for c in clash[:30]: print('  %6.1f  %-34s || %-34s  @(%d,%d)' % c)
