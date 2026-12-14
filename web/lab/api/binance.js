// Read-only relay for Binance USD-M public market data (candles and funding), used for research.
// Runs in Vercel's Mumbai region (vercel.json) because Binance refuses US servers.
// Only two public endpoints and three symbols (gold = XAUUSDT) are allowed; nothing private, no keys.
const ALLOWED = { klines: "/fapi/v1/klines", fundingRate: "/fapi/v1/fundingRate" };
const SYMBOLS = new Set(["BTCUSDT", "ETHUSDT", "XAUUSDT"]);

module.exports = async (req, res) => {
  const q = req.query || {};
  const path = ALLOWED[q.path];
  if (!path || !SYMBOLS.has(q.symbol)) return res.status(400).json({ error: "path must be klines or fundingRate, symbol BTCUSDT, ETHUSDT or XAUUSDT" });
  const p = new URLSearchParams({ symbol: q.symbol, limit: String(Math.min(+q.limit || 1500, 1500)) });
  if (q.path === "klines") p.set("interval", ["15m", "1h"].includes(q.interval) ? q.interval : "15m");
  for (const k of ["startTime", "endTime"]) if (q[k] && /^\d{10,14}$/.test(q[k])) p.set(k, q[k]);
  try {
    // pages=N (max 12): follow on from the last row, so one call can return up to 18,000 candles
    const pages = Math.min(Math.max(+q.pages || 1, 1), 12);
    let all = [];
    for (let i = 0; i < pages; i++) {
      const r = await fetch("https://fapi.binance.com" + path + "?" + p.toString());
      if (!r.ok) { if (!all.length) return res.status(r.status).send(await r.text()); break; }
      const rows = await r.json();
      all = all.concat(rows);
      if (rows.length < +p.get("limit")) break;
      const last = rows[rows.length - 1];
      p.set("startTime", String((q.path === "klines" ? last[0] : last.fundingTime) + 1));
    }
    res.setHeader("Cache-Control", "no-store");
    res.status(200).json(all);
  } catch (e) {
    res.status(502).json({ error: String(e) });
  }
};
