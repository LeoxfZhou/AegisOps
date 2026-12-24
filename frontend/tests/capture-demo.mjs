import { chromium } from "playwright-core";
import { createServer } from "node:http";
import { existsSync } from "node:fs";
import { mkdir, readFile, stat } from "node:fs/promises";
import { extname, resolve, sep } from "node:path";
import { execFileSync } from "node:child_process";
import assert from "node:assert/strict";

const out = resolve("out"),
  assets = resolve("../docs/assets");
const html = await readFile(resolve(out, "index.html"), "utf8");
const prefix = html.match(/(?:src|href)="([^"]*?)\/_next\//)?.[1] ?? "";
const mime = {
  ".js": "text/javascript",
  ".css": "text/css",
  ".html": "text/html",
  ".woff2": "font/woff2",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".txt": "text/plain",
};
const server = createServer(async (req, res) => {
  try {
    const path = new URL(req.url, "http://localhost").pathname;
    if (!path.startsWith(prefix + "/")) throw Error();
    const file = resolve(out, path.slice(prefix.length + 1) || "index.html");
    if (!file.startsWith(out + sep)) throw Error();
    const bytes = await readFile(file);
    res
      .writeHead(200, {
        "content-type": mime[extname(file)] ?? "application/octet-stream",
      })
      .end(bytes);
  } catch {
    res.writeHead(404).end();
  }
});
await new Promise((ok, fail) =>
  server.once("error", fail).listen(0, "127.0.0.1", ok),
);
let browser;
try {
  const origin = "http://127.0.0.1:" + server.address().port;
  const executablePath =
    process.env.CHROME_BIN ||
    [
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
      "/usr/bin/google-chrome",
      "/usr/bin/chromium",
      chromium.executablePath(),
    ].find((p) => existsSync(p));
  browser = await chromium.launch({ executablePath });
  const page = await browser.newPage({
    viewport: { width: 1440, height: 900 },
  });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== origin || url.pathname.includes("/api/")) {
      errors.push(url.pathname);
      return route.abort();
    }
    return route.continue();
  });
  await page.goto(origin + prefix + "/");
  await page.getByText("模拟在线", { exact: false }).waitFor();
  await mkdir(assets, { recursive: true });
  const frames = [],
    durations = [];
  const frame = async (duration, name) => {
    frames.push(
      await page.screenshot({
        path: name ? resolve(assets, "war-room-" + name + ".png") : undefined,
      }),
    );
    durations.push(duration);
  };
  const button = (name) => page.getByRole("button", { name, exact: true });
  const fits = async () =>
    assert.ok(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      ),
    );
  await fits();
  await frame(1100);
  await button("连接池耗尽").click();
  for (let i = 0; i < 9; i++) {
    await page.locator("ol li").nth(i).waitFor();
    await frame(540);
  }
  await page.getByText(/已打回/).waitFor();
  await button("批准执行").waitFor();
  await fits();
  await frame(1900, "approval");
  await button("批准执行").click();
  await page
    .locator(".decision")
    .getByText(/修复中/)
    .waitFor();
  await frame(650);
  await page
    .locator(".decision")
    .getByText(/验证中/)
    .waitFor();
  await frame(650);
  await page.getByText(/订单探测通过/).waitFor();
  await button("Postmortem").click();
  const pm = page.locator(".doc summary").filter({ hasText: "自动沉淀" });
  await pm.click();
  await page.locator(".fleet .green").nth(2).waitFor();
  await frame(2600, "resolved");
  await page.setViewportSize({ width: 375, height: 812 });
  await fits();
  await button("Reset Demo").click();
  await page.getByText(/暂无事件/).waitFor();
  await page.locator(".doc").nth(7).waitFor();
  assert.deepEqual(errors, []);
  const dest = resolve(assets, "war-room-demo.gif");
  execFileSync(
    "python3",
    [
      "-c",
      `
import io,sys,json
from PIL import Image
data=sys.stdin.buffer
images=[Image.open(io.BytesIO(data.read(n))).convert("RGB") for n in json.loads(sys.argv[1])]
for width in [1152,1008,864]:
    scaled=[im.resize((width,width*5//8),Image.Resampling.LANCZOS) for im in images]
    palette=scaled[-4].quantize(192)
    frames=[im.quantize(palette=palette,dither=Image.Dither.NONE) for im in scaled]
    frames[0].save(sys.argv[3],save_all=True,append_images=frames[1:],duration=json.loads(sys.argv[2]),loop=0,optimize=False)
    if __import__('os').path.getsize(sys.argv[3])<=2000000: break
`,
      JSON.stringify(frames.map((b) => b.length)),
      JSON.stringify(durations),
      dest,
    ],
    { input: Buffer.concat(frames) },
  );
  console.log(
    "Replay verified",
    prefix || "/",
    frames.length,
    "frames,",
    (await stat(dest)).size,
    "GIF bytes, zero API requests",
  );
} finally {
  await browser?.close();
  server.close();
}
