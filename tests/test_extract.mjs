/**
 * Lightweight Node.js unit tests for tools/bidcars_extract.js using a minimal DOM mock.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const scriptPath = path.resolve("tools/bidcars_extract.js");
const scriptCode = fs.readFileSync(scriptPath, "utf8");

function makeEl(tag, { attrs = {}, text = "", children = [], visible = true } = {}) {
  const el = {
    tagName: tag.toUpperCase(),
    id: attrs.id || "",
    classList: (attrs.class || "").split(/\s+/).filter(Boolean),
    attributes: Object.entries(attrs).map(([name, value]) => ({ name, value })),
    offsetParent: visible ? {} : null,
    children,
    parentElement: null,
    nextElementSibling: null,
    childNodes: text ? [{ nodeType: 3, textContent: text }] : [],
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    get textContent() {
      const own = this.childNodes.map((n) => n.textContent).join(" ");
      const kids = this.children.map((c) => c.textContent).join(" ");
      return `${own} ${kids}`.trim();
    },
    get innerText() {
      return this.textContent;
    },
    scrollIntoView() {},
    click() {},
    querySelectorAll(selector) {
      const selectors = selector.split(",").map((s) => s.trim());
      const out = [];
      const visit = (node) => {
        for (const child of node.children) {
          if (selectors.some((sel) => matches(child, sel))) out.push(child);
          visit(child);
        }
      };
      visit(this);
      return out;
    },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    },
  };
  for (let i = 0; i < children.length; i++) {
    children[i].parentElement = el;
    children[i].nextElementSibling = children[i + 1] || null;
  }
  return el;
}

function matches(el, sel) {
  if (sel.startsWith("#")) return el.id === sel.slice(1);
  if (sel === 'a[href*="/en/lot/"]') return el.tagName === "A" && (el.getAttribute("href") || "").includes("/en/lot/");
  if (sel.includes("[title]")) return el.getAttribute("title") !== null;
  if (sel.includes("[aria-label]")) return el.getAttribute("aria-label") !== null;
  if (sel.includes("iframe[src*=")) {
    const m = sel.match(/src\*="([^"]+)"/);
    return el.tagName === "IFRAME" && m && (el.getAttribute("src") || "").includes(m[1]);
  }
  return el.tagName.toLowerCase() === sel.toLowerCase();
}

function loadExtractor(documentMock, href = "https://bid.cars/en/search/results") {
  const sandbox = {
    window: null,
    document: documentMock,
    Node: { TEXT_NODE: 3 },
    URL,
    location: { href, origin: "https://bid.cars" },
    scrollTo() {},
    setTimeout,
    console,
  };
  sandbox.window = sandbox;
  vm.runInNewContext(scriptCode, sandbox);
  return sandbox.AuctioneerExtract;
}

// Test 1: Cloudflare block detection
{
  const body = makeEl("body", { text: "Performing security verification. This website uses a security service to protect against malicious bots." });
  const doc = { title: "Just a moment...", body, querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s) };
  const api = loadExtractor(doc);
  const res = await api.extractSearch({ settleMs: 1 });
  assert.equal(res.status, "blocked");
  assert.match(res.reason, /Anti-bot/);
}

// Test 2: Search extraction + Seller Approved vs Sale Doc Export separation
{
  const sellerIcon = makeEl("i", { attrs: { class: "fa-check approved", title: "Approved insurance seller" } });
  const sellerRow = makeEl("div", { text: "Seller: Progressive Casualty Insurance", children: [sellerIcon] });
  const docIcon = makeEl("span", { attrs: { title: "Export possible / registration in Poland possible with current documentation" } });
  const docRow = makeEl("div", { text: "Sale doc.: Salvage (OH)", children: [docIcon] });
  const link = makeEl("a", {
    attrs: { href: "/en/lot/0-46784995/2021-Audi-Q5-WA1BAAFY5M2007295" },
    text: "2021 Audi Q5 Premium Plus 261HP",
  });
  const card = makeEl("div", {
    children: [
      link,
      makeEl("div", { text: "VIN: WA1BAAFY5M2007295" }),
      makeEl("div", { text: "Odometer: 47,120 mi Actual" }),
      sellerRow,
      docRow,
      makeEl("div", { text: "Location: Columbus (OH)" }),
      makeEl("div", { text: "Damage: Collision | Front end" }),
      makeEl("div", { text: "Status: Run and Drive" }),
      makeEl("div", { text: "$10,160 - $13,910" }),
      makeEl("div", { text: "Current bid: $7,100" }),
      makeEl("div", { text: "Auction date: 2026-12-23 14:30 GMT" }),
    ],
  });
  const counterBtn = makeEl("button", { text: "All (1)" });
  const body = makeEl("body", { children: [counterBtn, card] });
  const doc = { title: "Bid.cars Search", body, querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s) };

  const api = loadExtractor(doc);
  const res = await api.extractSearch({ settleMs: 1, maxScrolls: 2 });
  assert.equal(res.status, "ok");
  assert.equal(res.counter_after, 1);
  assert.equal(res.lots.length, 1);
  const lot = res.lots[0];
  assert.equal(lot.lot_id, "0-46784995");
  assert.equal(lot.auction, "IAAI");
  assert.equal(lot.vin, "WA1BAAFY5M2007295");
  assert.equal(lot.horsepower, 261);
  assert.equal(lot.mileage_k, 47);
  assert.equal(lot.seller_approved, true);
  assert.equal(lot.export_ok, true);
  assert.equal(lot.current_bid_usd, 7100);
  assert.equal(lot.auction_start_gmt, "2026-12-23 14:30");
}

// Test 3: Lot detail page — non-approved seller does NOT steal blue checkmark from Sale Document!
{
  const sellerRow = makeEl("tr", {
    children: [makeEl("td", { text: "Seller" }), makeEl("td", { text: "City Motors Dealer" })],
  });
  const docRow = makeEl("tr", {
    children: [
      makeEl("td", { text: "Sale Document" }),
      makeEl("td", { text: "Salvage (CA)", children: [makeEl("i", { attrs: { title: "Export possible", class: "icon-check" } })] }),
    ],
  });
  const secRow = makeEl("tr", {
    children: [makeEl("td", { text: "Secondary damage" }), makeEl("td", { text: "Water/Flood" })],
  });
  const primRow = makeEl("tr", {
    children: [makeEl("td", { text: "Primary damage" }), makeEl("td", { text: "Front end" })],
  });
  const table = makeEl("table", { children: [sellerRow, docRow, primRow, secRow] });
  const body = makeEl("body", { children: [makeEl("div", { text: "VIN WA1EAAFY0R2054190" }), table] });
  const doc = { title: "Lot page", body, querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s) };

  const api = loadExtractor(doc, "https://bid.cars/en/lot/1-77777777/2024-Audi-Q5-WA1EAAFY0R2054190");
  const det = api.extractLotDetail();
  assert.equal(det.status, "ok");
  assert.equal(det.lot_id, "1-77777777");
  assert.equal(det.seller, "City Motors Dealer");
  assert.equal(det.seller_approved, false, "Seller must NOT inherit Sale Document checkmark");
  assert.equal(det.export_ok, true);
  assert.equal(det.secondary_damage, "Water/Flood");
}

// Test 4: Layout error detection when All (5) > 0 but 0 cards parsed
{
  const body = makeEl("body", { children: [makeEl("button", { text: "All (5)" })] });
  const doc = { title: "Bid.cars Search", body, querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s) };
  const api = loadExtractor(doc);
  const res = await api.extractSearch({ settleMs: 1, maxScrolls: 1 });
  assert.equal(res.status, "layout_error");
}

console.log("All bidcars_extract.js mock DOM tests passed (4/4).");
