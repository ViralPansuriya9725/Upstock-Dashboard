import sys, matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import ezdxf
from ezdxf.addons.drawing import RenderContext, Frontend
from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
from ezdxf.addons.drawing.config import Configuration, ColorPolicy

src, out = sys.argv[1], sys.argv[2]
dpi = int(sys.argv[3]) if len(sys.argv) > 3 else 200
doc = ezdxf.readfile(src)
msp = doc.modelspace()
fig = plt.figure(figsize=(841/25.4, 594/25.4))
ax = fig.add_axes([0, 0, 1, 1]); ax.set_axis_off()
cfg = Configuration(color_policy=ColorPolicy.BLACK, background_policy=None,
                    lineweight_scaling=0.7)
Frontend(RenderContext(doc), MatplotlibBackend(ax), config=cfg).draw_layout(msp, finalize=True)
ax.set_xlim(0, 841*50); ax.set_ylim(0, 594*50)
fig.savefig(out, dpi=dpi, facecolor='white')
print('rendered', out)
