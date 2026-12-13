// Read-only relay for Binance USD-M public market data (candles and funding), used for research.
// Runs in Vercel's Mumbai region (vercel.json) because Binance refuses US servers.
// Only two public endpoints and two symbols are allowed; nothing private, no keys.
const ALLOWED = { klines: "/fapi/v1/klines", fundingRate: "/fapi/v1/fundingRate" };
const SYMBOLS = new Set(["BTCUSDT", "ETHUSDT"]);

module.exports = async (req, res) => {
  const q = req.query || {};
  const path = ALLOWED[q.path];
  if (!path || !SYMBOLS.has(q.symbol)) return res.status(400).json({ error: "path must be klines or fundingRate, symbol BTCUSDT or ETHUSDT" });
  const p = new URLSearchParams({ symbol: q.symbol, limit: String(Math.min(+q.limit || 1500, 1500)) });
  if (q.path === "klines") p.set("interval", ["15m", "1h"].includes(q.interval) ? q.interval : "15m");
  for (const k of ["startTime", "endTime"]) if (q[k] && /^\d{10,14}$/.test(q[k])) p.set(k, q[k]);
  try {
    const r = await fetch("https://fapi.binance.com" + path + "?" + p.toString());
    const body = await r.text();
    res.setHeader("Cache-Control", "no-store");
    res.status(r.status).setHeader("Content-Type", "application/json").send(body);
  } catch (e) {
    res.status(502).json({ error: String(e) });
  }
};
