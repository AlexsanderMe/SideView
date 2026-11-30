"""Animated HTML workload shared by the Widgets and Quick benchmarks."""

TITLE = "SideView benchmark"

HTML = """
<!doctype html>
<html>
<head>
<title>{title}</title>
<meta charset="utf-8">
<style>
html, body {
  width: 100%;
  height: 100%;
  margin: 0;
  overflow: hidden;
  background:
    radial-gradient(circle at var(--x, 20%) var(--y, 40%), #ffcc00 0 12%, transparent 25%),
    linear-gradient(120deg, #07111f, #163a5f 45%, #2b140d);
}
.card {
  position: absolute;
  left: 50%;
  top: 50%;
  width: 44vmin;
  height: 28vmin;
  transform: translate(-50%, -50%) rotate(var(--r, 0deg));
  border-radius: 28px;
  background: rgba(255,255,255,.12);
  border: 1px solid rgba(255,255,255,.35);
  box-shadow: 0 24px 80px rgba(0,0,0,.38);
  backdrop-filter: blur(10px);
}
</style>
</head>
<body>
<div class="card"></div>
<script>
const root = document.documentElement;
let t0 = performance.now();
function tick(t) {
  const s = (t - t0) / 1000;
  root.style.setProperty('--x', `${50 + Math.sin(s * 2.7) * 34}%`);
  root.style.setProperty('--y', `${50 + Math.cos(s * 2.1) * 30}%`);
  root.style.setProperty('--r', `${Math.sin(s * 3.0) * 18}deg`);
  requestAnimationFrame(tick);
}
requestAnimationFrame(tick);
</script>
</body>
</html>
""".strip().replace("{title}", TITLE)
