/**
 * Lightweight Node.js unit tests for tools/bidcars_extract.js using a minimal DOM mock.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const scriptPath = path.resolve("tools/bidcars_extract.js");
const scriptCode = fs.readFileSync(scriptPath, "utf8");
const calibratedSelectors = JSON.parse(fs.readFileSync(path.resolve("tools/bidcars_selectors.json"), "utf8"));

function makeEl(tag, { attrs = {}, text = "", afterText = "", children = [], visible = true } = {}) {
  const el = {
    tagName: tag.toUpperCase(),
    id: attrs.id || "",
    classList: (attrs.class || "").split(/\s+/).filter(Boolean),
    attributes: Object.entries(attrs).map(([name, value]) => ({ name, value })),
    offsetParent: visible ? {} : null,
    children,
    parentElement: null,
    nextElementSibling: null,
    childNodes: [
      ...(text ? [{ nodeType: 3, textContent: text }] : []),
      ...(afterText ? [{ nodeType: 3, textContent: afterText }] : []),
    ],
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    get textContent() {
      const own = text ? [text] : [];
      const kids = this.children.map((c) => c.textContent);
      const tail = afterText ? [afterText] : [];
      return [...own, ...kids, ...tail].filter(Boolean).join(" ").trim();
    },
    get innerText() {
      return this.textContent;
    },
    scrollIntoView() {},
    click() {},
    querySelectorAll(selector) {
      const selectors = selector.split(",").map((s) => s.trim()).filter(Boolean);
      const out = [];
      const visit = (node) => {
        for (const child of node.children) {
          if (selectors.some((sel) => matchesSelector(child, sel, this))) out.push(child);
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

function matchesSimple(el, sel) {
  if (!el || !sel) return false;
  let rest = sel.trim();

  // Handle :not(...)
  const nots = [];
  rest = rest.replace(/:not\(([^)]+)\)/g, (_, inner) => {
    nots.push(inner.trim());
    return "";
  });
  for (const neg of nots) {
    if (matchesSimple(el, neg)) return false;
  }

  // Handle attribute selectors [attr], [attr="val"], [attr*="val"]
  const attrRe = /\[([^\]=*]+)(?:(\*?=)"([^"]*)")?\]/g;
  let am;
  while ((am = attrRe.exec(rest)) !== null) {
    const [, attrName, op, expected] = am;
    const actual = el.getAttribute(attrName);
    if (actual === null) return false;
    if (op === "=" && actual !== expected) return false;
    if (op === "*=" && !actual.includes(expected)) return false;
  }
  rest = rest.replace(attrRe, "");

  // Handle #id
  const idMatch = rest.match(/#([A-Za-z0-9_-]+)/);
  if (idMatch) {
    if (el.id !== idMatch[1]) return false;
    rest = rest.replace(idMatch[0], "");
  }

  // Handle .class1.class2
  const classRe = /\.([A-Za-z0-9_-]+)/g;
  let cm;
  while ((cm = classRe.exec(rest)) !== null) {
    if (!el.classList.includes(cm[1])) return false;
  }
  rest = rest.replace(classRe, "");

  // Handle tag name
  if (rest && rest !== "*") {
    if (el.tagName.toLowerCase() !== rest.toLowerCase()) return false;
  }
  return true;
}

function matchesSelector(el, sel, scopeRoot) {
  // Tokenize combinators: `>` (child) and whitespace (descendant)
  const tokens = [];
  let cur = "";
  let inBracket = false;
  let inParen = false;
  for (let i = 0; i < sel.length; i++) {
    const ch = sel[i];
    if (ch === "[") inBracket = true;
    else if (ch === "]") inBracket = false;
    else if (ch === "(") inParen = true;
    else if (ch === ")") inParen = false;

    if (!inBracket && !inParen && (ch === ">" || /\s/.test(ch))) {
      if (cur) {
        tokens.push(cur);
        cur = "";
      }
      if (ch === ">") {
        if (tokens[tokens.length - 1] === " ") tokens[tokens.length - 1] = ">";
        else tokens.push(">");
      } else if (tokens.length > 0 && tokens[tokens.length - 1] !== ">" && tokens[tokens.length - 1] !== " ") {
        tokens.push(" ");
      }
    } else {
      cur += ch;
    }
  }
  if (cur) tokens.push(cur);
  if (tokens.length === 0) return false;

  const matchAt = (node, idx) => {
    if (!node || !matchesSimple(node, tokens[idx])) return false;
    if (idx === 0) return true;
    const comb = tokens[idx - 1];
    const prevIdx = idx - 2;
    if (comb === ">") {
      return node.parentElement && node.parentElement !== scopeRoot?.parentElement && matchAt(node.parentElement, prevIdx);
    }
    let anc = node.parentElement;
    while (anc && anc !== scopeRoot?.parentElement) {
      if (matchAt(anc, prevIdx)) return true;
      anc = anc.parentElement;
    }
    return false;
  };
  return matchAt(el, tokens.length - 1);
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

// Test 2: Search extraction + Seller Approved vs Sale Doc Export separation (uncalibrated)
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

// Test 3: Lot detail page — non-approved seller does NOT steal blue checkmark from Sale Document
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

// Test 5: Real bid.cars search DOM (calibrated selectors) — Milage typo, ph_seal-check-fill, yearless GMT+1 dates, Final bid, Buy Now, Opened auction
{
  const tabs = makeEl("ul", {
    attrs: { class: "tabs" },
    children: [
      makeEl("li", {
        attrs: { class: "active" },
        children: [
          makeEl("a", {
            attrs: { href: "#", "data-value": "All" },
            text: "All",
            children: [makeEl("span", { attrs: { class: "search-count" }, text: "(3)" })],
          }),
        ],
      }),
    ],
  });

  const makeLiveCard = ({
    id,
    extraClass = "",
    title,
    vin,
    mileage,
    seller,
    sellerApproved,
    saleDoc,
    exportOk,
    location,
    damage,
    status,
    est,
    dateText,
    bidBox,
  }) =>
    makeEl("div", {
      attrs: { id, class: `item-horizontal lots-search ${extraClass}`.trim() },
      children: [
        makeEl("div", {
          attrs: { class: "item-header" },
          children: [
            makeEl("div", {
              attrs: { class: "name" },
              children: [
                makeEl("a", {
                  attrs: { href: `https://bid.cars/en/lot/${id}/${vin}`, class: "item-title damage-info" },
                  text: title,
                }),
              ],
            }),
            makeEl("span", { attrs: { class: "vin_title" }, text: vin }),
            makeEl("span", { attrs: { class: "vin_title" }, text: id }),
          ],
        }),
        makeEl("div", {
          attrs: { class: "item-details" },
          children: [
            makeEl("div", {
              attrs: { class: "specs" },
              children: [makeEl("span", { text: "2.0L" }), makeEl("span", { text: "184HP" })],
            }),
            makeEl("ul", {
              children: [
                makeEl("li", { attrs: { class: "odo_desc no-wrap-text-ellipsis" }, afterText: mileage, children: [makeEl("span", { text: "Milage: " })] }),
                makeEl("li", {
                  attrs: { class: "seller_desc" },
                  afterText: seller,
                  children: [
                    makeEl("span", { text: "Seller:" }),
                    ...(sellerApproved
                      ? [
                          makeEl("img", {
                            attrs: {
                              src: "https://bid.cars/img/upd/ph_seal-check-fill.svg",
                              class: "arrw",
                              alt: "The seller has been considered trustworthy by BidCars",
                              "data-original-title": "The seller has been considered trustworthy by BidCars",
                            },
                          }),
                        ]
                      : []),
                  ],
                }),
                makeEl("li", {
                  attrs: { class: "doc_desc damage-info" },
                  afterText: saleDoc,
                  children: [
                    makeEl("span", { attrs: { class: "hide-res-dep" }, text: "Sale doc.: " }),
                    ...(exportOk
                      ? [
                          makeEl("img", {
                            attrs: {
                              src: "https://bid.cars/img/upd/ph_seal-check-fill.svg",
                              class: "arrw",
                              alt: "Export possible / registration in Poland possible with current documentation",
                            },
                          }),
                        ]
                      : []),
                  ],
                }),
                makeEl("li", { attrs: { class: "loc_desc no-wrap-text-ellipsis" }, afterText: location, children: [makeEl("span", { text: "Location:" })] }),
                makeEl("li", { attrs: { class: "damage-info" }, afterText: damage, children: [makeEl("span", { attrs: { class: "hide-res-dep" }, text: "Damage: " })] }),
                makeEl("li", {
                  attrs: { class: "status_item green" },
                  children: [makeEl("span", { attrs: { class: "hide-res-dep" }, text: "Status: " }), makeEl("strong", { text: status })],
                }),
              ],
            }),
          ],
        }),
        makeEl("div", {
          attrs: { class: "item-price" },
          children: [
            makeEl("div", { attrs: { class: "estimated_price" }, text: est }),
            makeEl("div", { attrs: { class: "date no-wrap-text-ellipsis" }, text: dateText }),
            makeEl("div", { attrs: { class: "bid-status status-green" }, text: "0 d 7 h 58 min" }),
            bidBox,
            makeEl("div", {
              attrs: { class: "spec-line" },
              children: [makeEl("span", { attrs: { class: "type default open" }, text: "Opened auction" })],
            }),
          ],
        }),
      ],
    });

  const c1 = makeLiveCard({
    id: "0-46643321",
    title: "2024 Volkswagen Tiguan, 2.0T Sel R-Line",
    vin: "3VV4B7AX1RM049008",
    mileage: "46k miles (74k km)",
    seller: "Progressive Casualty Insurance",
    sellerApproved: true,
    saleDoc: "Mv-907a (New York)",
    exportOk: true,
    location: "Newburgh (NY)",
    damage: "Collision | All over",
    status: "Run and Drive",
    est: "$7,450 - $12,760",
    dateText: "Wed 23 Dec, 15:30 GMT+1",
    bidBox: makeEl("div", { attrs: { class: "price-box" }, afterText: "$25", children: [makeEl("span", { text: "Current Bid:" })] }),
  });
  const c2 = makeLiveCard({
    id: "1-82516346",
    title: "2022 Volkswagen Tiguan, SE",
    vin: "3VV2B7AX0NM117042",
    mileage: "56k miles (91k km)",
    seller: "Non-insurance Company",
    sellerApproved: false,
    saleDoc: "CT (Arizona)",
    exportOk: true,
    location: "Phoenix (AZ)",
    damage: "Normal wear",
    status: "Run and Drive",
    est: "$4,550 - $8,020",
    dateText: "Wed 23 Dec, 20:00 GMT+1",
    bidBox: makeEl("div", {
      attrs: { class: "price-box buy-now" },
      children: [
        makeEl("div", { afterText: "$0", children: [makeEl("span", { text: "Current Bid:" })] }),
        makeEl("div", { afterText: "$15,501", children: [makeEl("span", { text: "Buy Now:" })] }),
      ],
    }),
  });
  const c3 = makeLiveCard({
    id: "1-78855956",
    extraClass: "red",
    title: "2024 Volkswagen Tiguan, Sel R-Line B...",
    vin: "3VV4B7AX3RM210877",
    mileage: "20k miles (32k km)",
    seller: "Insurance Company",
    sellerApproved: true,
    saleDoc: "SC (Pennsylvania)",
    exportOk: false,
    location: "Philadelphia (PA)",
    damage: "Front end",
    status: "No information",
    est: "$8,280 - $14,170",
    dateText: "Mon 04 Jan, 16:00 GMT+1",
    bidBox: makeEl("div", { attrs: { class: "price-box" }, afterText: "$9,000", children: [makeEl("span", { text: "Final bid:" })] }),
  });

  const searchArea = makeEl("div", { attrs: { id: "search_area", class: "items-row" }, children: [c1, c2, c3] });
  const body = makeEl("body", { children: [tabs, searchArea] });
  const doc = { title: "Search Volkswagen Tiguan - All | Bid.Cars", body, querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s) };

  const api = loadExtractor(doc);
  const res = await api.extractSearch({ selectors: calibratedSelectors, settleMs: 1, maxScrolls: 2, now: "2026-12-23T06:00:00Z" });
  assert.equal(res.status, "ok");
  assert.equal(res.calibrated, true);
  assert.equal(res.counter_after, 3);
  assert.equal(res.lots.length, 3);

  const l1 = res.lots[0];
  assert.equal(l1.lot_id, "0-46643321");
  assert.equal(l1.mileage_k, 46);
  assert.equal(l1.seller, "Progressive Casualty Insurance");
  assert.equal(l1.seller_approved, true);
  assert.equal(l1.sale_doc, "Mv-907a (New York)");
  assert.equal(l1.export_ok, true);
  assert.equal(l1.damage, "Collision | All over");
  assert.equal(l1.current_bid_usd, 25);
  assert.equal(l1.buy_now_usd, null);
  assert.equal(l1.auction_start_gmt, "2026-12-23 14:30");
  assert.equal(l1.sale_status, "upcoming");

  const l2 = res.lots[1];
  assert.equal(l2.lot_id, "1-82516346");
  assert.equal(l2.seller, "Non-insurance Company");
  assert.equal(l2.seller_approved, false);
  assert.equal(l2.export_ok, true);
  assert.equal(l2.current_bid_usd, 0);
  assert.equal(l2.buy_now_usd, 15501);
  assert.equal(l2.auction_start_gmt, "2026-12-23 19:00");

  const l3 = res.lots[2];
  assert.equal(l3.lot_id, "1-78855956");
  assert.equal(l3.seller, "Insurance Company");
  assert.equal(l3.seller_approved, true);
  assert.equal(l3.export_ok, false);
  assert.equal(l3.current_bid_usd, 9000);
  assert.equal(l3.auction_start_gmt, "2027-01-04 15:00"); // Dec -> Jan year rollover
}

// Test 6: Real bid.cars lot detail DOM (IAAI 0-46643321 + Copart 1-82516346 with yellow_alert tooltip & pending title clock)
{
  const buildLiveDetailDoc = ({ lotId, vin, seller, sellerApproved, saleDoc, exportOk, pendingClock, loss, primary, secondary, odo, startCode, key, bid, buyNow }) => {
    const sellerBox = makeEl("div", {
      attrs: {
        class: `tips-question ${sellerApproved ? "green_alert" : "yellow_alert"}`,
        "data-original-title": sellerApproved
          ? "The seller has been considered trustworthy by BidCars"
          : "The seller has not been considered trustworthy by BidCars, or detailed information is missing.",
      },
      children: [
        makeEl("span", { text: seller }),
        ...(sellerApproved
          ? [makeEl("img", { attrs: { src: "https://bid.cars/img/upd/ph_seal-check-fill.svg", class: "arrw", alt: "Approved" } })]
          : []),
      ],
    });
    const docBox = makeEl("div", {
      attrs: {
        class: `tips-question ${exportOk ? "green_alert" : "yellow_alert"}`,
        "data-original-title": exportOk ? "Export possible / registration in Poland possible with current documentation" : "No export",
      },
      children: [
        ...(pendingClock ? [makeEl("img", { attrs: { src: "https://bid.cars/img/yellow-clock.svg", alt: "Pending" } })] : []),
        makeEl("span", { text: saleDoc }),
        ...(exportOk
          ? [makeEl("img", { attrs: { src: "https://bid.cars/img/upd/ph_seal-check-fill.svg", class: "arrw", alt: "Approved" } })]
          : []),
      ],
    });
    const mainInfo = makeEl("div", {
      attrs: { id: "main-info", class: "box" },
      children: [
        makeEl("div", {
          attrs: { class: "options-list" },
          children: [
            makeEl("div", { attrs: { class: "option" }, text: "Lot", children: [makeEl("span", { attrs: { class: "right-info" }, text: lotId })] }),
            makeEl("div", { attrs: { class: "option" }, text: "VIN", children: [makeEl("span", { attrs: { class: "right-info" }, text: vin })] }),
            makeEl("div", { attrs: { class: "option" }, text: "Seller", children: [makeEl("span", { attrs: { class: "right-info inline" }, children: [sellerBox] })] }),
            makeEl("div", { attrs: { class: "option sale_doc" }, text: "Sale Document", children: [makeEl("span", { attrs: { class: "right-info inline" }, children: [docBox] })] }),
            makeEl("div", {
              attrs: { class: "lot-doc-actions" },
              children: [makeEl("div", { attrs: { class: "option sale_doc img_tltp_wrapper" }, text: "Show sale document" })],
            }),
          ],
        }),
      ],
    });
    const secondaryInfo = makeEl("div", {
      attrs: { id: "secondary-info", class: "box" },
      children: [
        makeEl("div", {
          attrs: { class: "options-list" },
          children: [
            makeEl("div", { attrs: { class: "option" }, text: "Loss", children: [makeEl("span", { attrs: { class: "right-info" }, text: loss })] }),
            makeEl("div", { attrs: { class: "option" }, text: "Primary damage", children: [makeEl("span", { attrs: { class: "right-info" }, text: primary })] }),
            makeEl("div", { attrs: { class: "option" }, text: "Secondary damage", children: [makeEl("span", { attrs: { class: "right-info" }, text: secondary })] }),
            makeEl("div", { attrs: { class: "option" }, text: "Odometer", children: [makeEl("span", { attrs: { class: "right-info" }, text: odo })] }),
            makeEl("div", { attrs: { class: "option start_code" }, text: "Start code", children: [makeEl("span", { attrs: { class: "right-info" }, text: startCode })] }),
            makeEl("div", { attrs: { class: "option" }, text: "Key", children: [makeEl("span", { attrs: { class: "right-info" }, text: key })] }),
          ],
        }),
      ],
    });
    const biddingInfo = makeEl("div", {
      attrs: { id: "bidding-info", class: "box" },
      children: [
        makeEl("div", {
          attrs: { class: "lot-price-info" },
          children: [
            makeEl("div", {
              children: [
                makeEl("div", { attrs: { class: "field-name" }, text: "Current Bid" }),
                makeEl("span", { attrs: { class: "price current_bid" }, text: bid }),
              ],
            }),
          ],
        }),
        makeEl("label", { attrs: { id: "time-left" }, text: "0 d 7 h 54 min 35 sec" }),
        ...(buyNow
          ? [
              makeEl("div", {
                attrs: { class: "buy-now-wr" },
                children: [
                  makeEl("div", {
                    children: [
                      makeEl("div", { attrs: { class: "field-name" }, text: "Fast Buy Price:" }),
                      makeEl("div", { attrs: { class: "price" }, text: buyNow }),
                    ],
                  }),
                ],
              }),
            ]
          : []),
      ],
    });
    const body = makeEl("body", { children: [biddingInfo, mainInfo, secondaryInfo] });
    return { title: "Lot Detail | BidCars", body, querySelector: (s) => body.querySelector(s), querySelectorAll: (s) => body.querySelectorAll(s) };
  };

  // IAAI 0-46643321
  const docIaai = buildLiveDetailDoc({
    lotId: "0-46643321",
    vin: "3VV4B7AX1RM049008",
    seller: "Progressive Casualty Insurance",
    sellerApproved: true,
    saleDoc: "Mv-907a (New york)",
    exportOk: true,
    pendingClock: false,
    loss: "Collision",
    primary: "All over",
    secondary: "-",
    odo: "45 779 mi (73 674 km)",
    startCode: "Run and Drive",
    key: "Present",
    bid: "$25 USD",
    buyNow: null,
  });
  const apiIaai = loadExtractor(docIaai, "https://bid.cars/en/lot/0-46643321/2024-Volkswagen-Tiguan-3VV4B7AX1RM049008");
  const dIaai = apiIaai.extractLotDetail({ selectors: calibratedSelectors });
  assert.equal(dIaai.status, "ok");
  assert.equal(dIaai.seller, "Progressive Casualty Insurance");
  assert.equal(dIaai.seller_approved, true);
  assert.equal(dIaai.sale_doc, "Mv-907a (New york)");
  assert.equal(dIaai.export_ok, true);
  assert.equal(dIaai.loss_type, "Collision");
  assert.equal(dIaai.primary_damage, "All over");
  assert.equal(dIaai.secondary_damage, "None");
  assert.equal(dIaai.odometer_mi, 45779);
  assert.equal(dIaai.vehicle_status, "Run and Drive");
  assert.equal(dIaai.keys, "Present");
  assert.equal(dIaai.current_bid_usd, 25);
  assert.equal(dIaai.buy_now_usd, null);
  assert.equal(dIaai.sale_status, "upcoming");

  // Copart 1-82516346 (Non-insurance Company + Exportable Pending Title)
  const docCopart = buildLiveDetailDoc({
    lotId: "1-82516346",
    vin: "3VV2B7AX0NM117042",
    seller: "Non-insurance Company",
    sellerApproved: false,
    saleDoc: "Certificate of title (AZ)",
    exportOk: true,
    pendingClock: true,
    loss: "-",
    primary: "Normal wear",
    secondary: "-",
    odo: "56 326 mi (90 648 km)",
    startCode: "Run and Drive",
    key: "Present",
    bid: "$0 USD",
    buyNow: "$15,501 USD",
  });
  const apiCopart = loadExtractor(docCopart, "https://bid.cars/en/lot/1-82516346/2022-Volkswagen-Tiguan-3VV2B7AX0NM117042");
  for (const sel of [calibratedSelectors, null]) {
    const dCopart = apiCopart.extractLotDetail({ selectors: sel });
    assert.equal(dCopart.status, "ok");
    assert.equal(dCopart.seller, "Non-insurance Company");
    assert.equal(dCopart.seller_approved, false, "Non-approved Seller must NEVER match yellow_alert tooltip or Sale Document badge");
    assert.equal(dCopart.sale_doc, "Certificate of title (AZ)");
    assert.equal(dCopart.export_ok, true);
    assert.equal(dCopart.loss_type, null, "Dash loss_type on Copart must normalize to null");
    assert.equal(dCopart.primary_damage, "Normal wear");
    assert.equal(dCopart.secondary_damage, "None");
    assert.equal(dCopart.odometer_mi, 56326);
    assert.equal(dCopart.current_bid_usd, 0);
    assert.equal(dCopart.buy_now_usd, 15501);
  }
}

console.log("All bidcars_extract.js mock DOM tests passed (6/6).");
