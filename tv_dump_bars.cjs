// Dump the candles loaded in TradingView Desktop's active chart to a CSV (time,open,high,low,close,volume).
// TradingView must be running with the debug port on (tradingview-mcp's tv_launch does this). Load the
// history first: set the symbol/timeframe, then in the chart call mainSeries().requestMoreData(n) or scroll
// back. Plan limits apply (~10k bars on this account).
// Usage: node tv_dump_bars.cjs tv_YM1_15m.csv   then   venv/bin/python wr_ema_vwap_backtest.py --csv tv_YM1_15m.csv --market US30
const CDP = require('/Users/viralpansuriya/tradingview-mcp/node_modules/chrome-remote-interface');
const fs = require('fs');
(async () => {
  const c = await CDP({port: 9222, target: ts => ts.findIndex(t => (t.url||'').includes('tradingview.com/chart'))});
  const expr = `(function(){const s=window.TradingViewApi._activeChartWidgetWV.value()._chartWidget.model().mainSeries();
    const b=s.bars(), out=[]; for(let i=b.firstIndex();i<=b.lastIndex();i++){const v=b.valueAt(i); if(v) out.push(v.slice(0,6).join(','))}
    return s.symbol()+'|'+s.interval()+'\\n'+out.join('\\n')})()`;
  const r = await c.Runtime.evaluate({expression: expr, returnByValue: true});
  if (r.exceptionDetails) { console.error(JSON.stringify(r.exceptionDetails).slice(0, 500)); process.exit(1); }
  const [hdr, ...rows] = r.result.value.split('\n');
  fs.writeFileSync(process.argv[2], 'time,open,high,low,close,volume\n' + rows.join('\n') + '\n');
  console.log(hdr, rows.length, 'bars ->', process.argv[2]);
  await c.close();
})();
