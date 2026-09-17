import sys, matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import ezdxf
from ezdxf.addons.drawing import RenderContext, Frontend
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
from ezdxf.addons.drawing.config import Configuration, ColorPolicy
src, out = sys.argv[1], sys.argv[2]
x0,y0,x1,y1 = [float(v) for v in sys.argv[3:7]]
dpi = float(sys.argv[7]) if len(sys.argv)>7 else 300
doc = ezdxf.readfile(src); msp = doc.modelspace()
fig = plt.figure(figsize=((x1-x0)/25.4, (y1-y0)/25.4))
ax = fig.add_axes([0,0,1,1]); ax.set_axis_off()
cfg = Configuration(color_policy=ColorPolicy.BLACK, background_policy=None, lineweight_scaling=0.7)
Frontend(RenderContext(doc), MatplotlibBackend(ax), config=cfg).draw_layout(msp, finalize=True)
ax.set_xlim(x0*50, x1*50); ax.set_ylim(y0*50, y1*50)
fig.savefig(out, dpi=dpi, facecolor='white'); print('ok', out)
