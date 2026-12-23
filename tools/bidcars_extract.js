/**
 * tools/bidcars_extract.js
 *
 * Браузерный экстрактор для bid.cars (выдача поиска + страница лота + калибровка DOM).
 * Работает в любой агентской среде с браузером (Playwright, Chrome DevTools, MCP browser).
 *
 * НЕ обходит Cloudflare/CAPTCHA: при обнаружении антибот-проверки немедленно возвращает
 * { status: "blocked", ... } для остановки пайплайна (код выхода 3 в tools/monitor.py).
 *
 * Использование в браузере:
 *   1) Подгрузить этот файл в контекст страницы (evaluate / addScriptTag).
 *   2) На странице выдачи:
 *        await window.AuctioneerExtract.extractSearch({ selectors })
 *   3) На странице лота:
 *        window.AuctioneerExtract.extractLotDetail({ selectors })
 *   4) Для однократной калибровки tools/bidcars_selectors.json на живом DOM:
 *        window.AuctioneerExtract.inspectDom()
 */
(function initAuctioneerExtract(globalScope) {
  "use strict";

  const SCHEMA_VERSION = 1;
  const LOT_HREF_RE = /\/en\/lot\/([01]-\d+)(?:\/|$|\?)/i;
  const VIN_RE = /\b([A-HJ-NPR-Z0-9]{17})\b/;
  const ALL_COUNTER_RE = /\bAll\s*\(\s*(\d[\d,\s]*)\s*\)/i;
  const HP_RE = /\b(\d{2,3})\s*HP\b/i;

  function nowIsoUtc() {
    return new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  }

  function cleanText(value) {
    return String(value || "").replace(/\s+/g, " ").trim();
  }

  function parseUsd(text) {
    if (text == null) return null;
    const m = String(text).match(/\$\s*([\d,]+)/);
    if (!m) return null;
    const n = parseInt(m[1].replace(/,/g, ""), 10);
    return Number.isFinite(n) ? n : null;
  }

  function parseIntClean(text) {
    if (text == null) return null;
    const m = String(text).match(/(\d[\d,]*)/);
    if (!m) return null;
    const n = parseInt(m[1].replace(/,/g, ""), 10);
    return Number.isFinite(n) ? n : null;
  }

  /**
   * Детектор Cloudflare / CAPTCHA / антибот-экранов.
   * Не кликает и не пытается обходить проверку.
   */
  function detectBlock() {
    const title = cleanText(document.title).toLowerCase();
    const bodyText = cleanText(document.body ? document.body.innerText : "").slice(0, 2000).toLowerCase();
    const markers = [
      "just a moment",
      "performing security verification",
      "verifies you are not a bot",
      "verify you are human",
      "attention required! | cloudflare",
      "cf-browser-verification",
      "access denied",
      "enable javascript and cookies to continue",
    ];
    for (const marker of markers) {
      if (title.includes(marker) || bodyText.includes(marker)) {
        return { blocked: true, reason: `Anti-bot challenge detected: "${marker}"` };
      }
    }
    if (
      document.querySelector('iframe[src*="challenges.cloudflare.com"], iframe[src*="hcaptcha.com"], iframe[src*="recaptcha"], #challenge-running, #cf-challenge-running')
    ) {
      return { blocked: true, reason: "Anti-bot challenge widget present in DOM" };
    }
    return { blocked: false, reason: null };
  }

  function readAllCounter(selectors) {
    if (selectors && selectors.search && selectors.search.counter_all) {
      const el = document.querySelector(selectors.search.counter_all);
      if (el) {
        const m = cleanText(el.innerText || el.textContent).match(/(\d[\d,\s]*)/);
        if (m) return parseInt(m[1].replace(/[,\s]/g, ""), 10);
      }
    }
    const candidates = document.querySelectorAll("button, a, span, div, li, label");
    for (const el of candidates) {
      if (el.children.length > 3) continue;
      const txt = cleanText(el.innerText || el.textContent);
      if (txt.length > 40) continue;
      const m = txt.match(ALL_COUNTER_RE);
      if (m) {
        const n = parseInt(m[1].replace(/[,\s]/g, ""), 10);
        if (Number.isFinite(n)) return n;
      }
    }
    return null;
  }

  function findLoadMoreButton(selectors) {
    if (selectors && selectors.search && selectors.search.load_more_button) {
      const el = document.querySelector(selectors.search.load_more_button);
      if (el && el.offsetParent !== null) return el;
    }
    const candidates = document.querySelectorAll("button, a");
    for (const el of candidates) {
      if (el.offsetParent === null) continue;
      const txt = cleanText(el.innerText || el.textContent);
      if (/^load\s*more\b/i.test(txt)) return el;
    }
    return null;
  }

  function collectLotAnchors(selectors) {
    const map = new Map();
    if (selectors && selectors.search && selectors.search.card) {
      for (const card of document.querySelectorAll(selectors.search.card)) {
        const a = card.querySelector('a[href*="/en/lot/"]');
        if (!a) continue;
        const m = (a.getAttribute("href") || "").match(LOT_HREF_RE);
        if (m && !map.has(m[1])) {
          map.set(m[1], { lot_id: m[1], link: a, container: card });
        }
      }
      if (map.size > 0) return map;
    }

    const links = document.querySelectorAll('a[href*="/en/lot/"]');
    for (const a of links) {
      const href = a.getAttribute("href") || "";
      const m = href.match(LOT_HREF_RE);
      if (!m) continue;
      const lotId = m[1];
      if (map.has(lotId)) continue;

      // Поднимаемся вверх до контейнера карточки, в котором ровно один уникальный lot_id
      let node = a.parentElement;
      let best = a.parentElement || a;
      for (let depth = 0; depth < 8 && node && node !== document.body; depth++) {
        const nestedLots = new Set();
        for (const sub of node.querySelectorAll('a[href*="/en/lot/"]')) {
          const sm = (sub.getAttribute("href") || "").match(LOT_HREF_RE);
          if (sm) nestedLots.add(sm[1]);
        }
        if (nestedLots.size === 1) {
          best = node;
          node = node.parentElement;
        } else {
          break;
        }
      }
      map.set(lotId, { lot_id: lotId, link: a, container: best });
    }
    return map;
  }

  function hasBadgeNearElement(el, keywords, customSelector) {
    if (!el) return null;
    if (customSelector) return Boolean(el.querySelector(customSelector));
    const icons = el.querySelectorAll("svg, i, img, span[title], span[data-original-title], span[aria-label], [data-bs-original-title]");
    for (const icon of icons) {
      const attrs = [
        icon.getAttribute("src"),
        icon.getAttribute("title"),
        icon.getAttribute("aria-label"),
        icon.getAttribute("data-original-title"),
        icon.getAttribute("data-bs-original-title"),
        icon.getAttribute("alt"),
        icon.getAttribute("class"),
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      for (const kw of keywords) {
        if (attrs.includes(kw)) return true;
      }
    }
    return false;
  }

  /**
   * Извлекает пару «лейбл -> контейнер значения» внутри карточки или таблицы Vehicle information.
   */
  function findLabeledFieldElement(root, labelPatterns) {
    const all = root.querySelectorAll("li, tr, dt, div, span, p");
    for (const el of all) {
      const ownText = cleanText(
        Array.from(el.childNodes)
          .filter((n) => n.nodeType === Node.TEXT_NODE)
          .map((n) => n.textContent)
          .join(" ")
      );
      const fullText = cleanText(el.innerText || el.textContent);
      for (const re of labelPatterns) {
        if (re.test(ownText) || (el.children.length <= 2 && fullText.length < 120 && re.test(fullText))) {
          if (el.tagName === "DT" && el.nextElementSibling) {
            return { labelEl: el, valueEl: el.nextElementSibling, rowEl: el.parentElement };
          }
          if (el.tagName === "TR") {
            const cells = el.querySelectorAll("td, th");
            if (cells.length >= 2) return { labelEl: cells[0], valueEl: cells[1], rowEl: el };
          }
          const trailing = cleanText(fullText.replace(re, "").replace(/^[:\s]+/, ""));
          if (el.nextElementSibling && trailing === "" && fullText.length < 35) {
            return { labelEl: el, valueEl: el.nextElementSibling, rowEl: el.parentElement };
          }
          return { labelEl: el, valueEl: el, rowEl: el };
        }
      }
    }
    return null;
  }

  function extractLabeledText(field, labelStripRe) {
    if (!field || !field.valueEl) return null;
    let txt = cleanText(field.valueEl.innerText || field.valueEl.textContent);
    if (field.valueEl === field.labelEl && labelStripRe) {
      txt = cleanText(txt.replace(labelStripRe, ""));
    }
    return txt || null;
  }

  function parseOdometer(text) {
    if (!text) return { odometer_mi: null, mileage_k: null, odometer_status: null };
    const statusMatch = text.match(/\b(Not Actual|Actual|Exempt|Exceeds Mechanical Limits|Unknown)\b/i);
    const odometer_status = statusMatch ? statusMatch[1] : null;
    const miMatch = text.match(/(\d{1,3}(?:[,\s]\d{3})+|\d+)\s*(?:mi|miles)\b/i);
    if (miMatch) {
      const mi = parseInt(miMatch[1].replace(/[,\s]/g, ""), 10);
      return { odometer_mi: mi, mileage_k: Math.round(mi / 1000), odometer_status };
    }
    const kMatch = text.match(/(\d+(?:\.\d+)?)\s*k\s*(?:mi|miles)?\b/i);
    if (kMatch) {
      const k = parseFloat(kMatch[1]);
      return { odometer_mi: Math.round(k * 1000), mileage_k: Math.round(k), odometer_status };
    }
    return { odometer_mi: null, mileage_k: null, odometer_status };
  }

  const MONTH_MAP = {
    jan: 0,
    january: 0,
    feb: 1,
    february: 1,
    mar: 2,
    march: 2,
    apr: 3,
    april: 3,
    may: 4,
    jun: 5,
    june: 5,
    jul: 6,
    july: 6,
    aug: 7,
    august: 7,
    sep: 8,
    sept: 8,
    september: 8,
    oct: 9,
    october: 9,
    nov: 10,
    november: 10,
    dec: 11,
    december: 11,
  };

  function resolveOmittedYear(monthIdx, day, hour, minute, offsetHours, nowDate) {
    const ref = nowDate instanceof Date && !Number.isNaN(nowDate.getTime()) ? nowDate : new Date();
    const refYear = ref.getUTCFullYear();
    const halfYearMs = 180 * 24 * 3600 * 1000;
    let dt = new Date(Date.UTC(refYear, monthIdx, day, hour - offsetHours, minute));
    if (dt.getTime() < ref.getTime() - halfYearMs) {
      dt = new Date(Date.UTC(refYear + 1, monthIdx, day, hour - offsetHours, minute));
    } else if (dt.getTime() > ref.getTime() + halfYearMs) {
      dt = new Date(Date.UTC(refYear - 1, monthIdx, day, hour - offsetHours, minute));
    }
    return dt;
  }

  function normalizeAuctionDateToGmt(raw, nowDate) {
    if (!raw) return null;
    const txt = cleanText(raw);
    // Формат с явным ISO/YYYY-MM-DD HH:MM и опциональным GMT/UTC смещением
    const iso = txt.match(/(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?(?:\s*(?:Z|(?:GMT|UTC)\s*([+-]\d{1,2})?))?/i);
    if (iso) {
      const offset = iso[3] ? parseInt(iso[3], 10) : 0;
      const dt = new Date(`${iso[1]}T${iso[2]}:00Z`);
      if (!Number.isNaN(dt.getTime())) {
        dt.setUTCHours(dt.getUTCHours() - offset);
        return dt.toISOString().slice(0, 16).replace("T", " ");
      }
    }
    // Формат bid.cars в выдаче: "Wed 23 Dec, 15:30 GMT+1" или "23 Dec 2026, 16:00 GMT+1"
    const dmy = txt.match(
      /(?:\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+)?(\d{1,2})\s+([A-Za-z]+)(?:\s+(\d{4}))?,?\s+(\d{1,2}):(\d{2})\s*(?:GMT|UTC)\s*([+-]\d{1,2})?/i
    );
    if (dmy) {
      const monthIdx = MONTH_MAP[dmy[2].toLowerCase()];
      if (monthIdx !== undefined) {
        const day = parseInt(dmy[1], 10);
        const hour = parseInt(dmy[4], 10);
        const minute = parseInt(dmy[5], 10);
        const offset = dmy[6] ? parseInt(dmy[6], 10) : 0;
        const dt = dmy[3]
          ? new Date(Date.UTC(parseInt(dmy[3], 10), monthIdx, day, hour - offset, minute))
          : resolveOmittedYear(monthIdx, day, hour, minute, offset, nowDate);
        if (!Number.isNaN(dt.getTime())) {
          return dt.toISOString().slice(0, 16).replace("T", " ");
        }
      }
    }
    // Формат "Dec 23, 2026 15:00 GMT" или "Dec 23, 15:30 GMT+1"
    const mdy = txt.match(
      /(?:\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+)?([A-Za-z]+)\s+(\d{1,2})(?:,?\s+(\d{4}))?,?\s+(\d{1,2}):(\d{2})\s*(?:GMT|UTC)\s*([+-]\d{1,2})?/i
    );
    if (mdy) {
      const monthIdx = MONTH_MAP[mdy[1].toLowerCase()];
      if (monthIdx !== undefined) {
        const day = parseInt(mdy[2], 10);
        const hour = parseInt(mdy[4], 10);
        const minute = parseInt(mdy[5], 10);
        const offset = mdy[6] ? parseInt(mdy[6], 10) : 0;
        const dt = mdy[3]
          ? new Date(Date.UTC(parseInt(mdy[3], 10), monthIdx, day, hour - offset, minute))
          : resolveOmittedYear(monthIdx, day, hour, minute, offset, nowDate);
        if (!Number.isNaN(dt.getTime())) {
          return dt.toISOString().slice(0, 16).replace("T", " ");
        }
      }
    }
    return null;
  }

  function inferSaleStatus(cardText, statusBadgeText) {
    const badge = cleanText(statusBadgeText).toLowerCase();
    if (badge) {
      if (/\bsold\b/.test(badge) && !/\bnot sold\b/.test(badge) && !/\bon approval\b/.test(badge)) return "sold";
      if (/\bon approval\b|\bif bid\b/.test(badge)) return "on_approval";
      if (/\blive\b/.test(badge)) return "live";
      if (/\bended\b|\bnot sold\b|\barchived\b|\bfinished\b/.test(badge)) return "ended";
      if (/\bopened\s+auction\b|\bpre-?bid\b|\bupcoming\b/.test(badge)) return "upcoming";
    }
    const low = cardText.toLowerCase();
    if (/\bsold\b/.test(low) && !/\bnot sold\b/.test(low) && !/\bon approval\b/.test(low)) return "sold";
    if (/\bon approval\b|\bif bid\b/.test(low)) return "on_approval";
    if (/\blive now\b|\bin live\b|\bjoin live\b/.test(low)) return "live";
    if (/\bended\b|\bnot sold\b|\barchived\b/.test(low)) return "ended";
    if (/\bopened\s+auction\b|\bpre-?bid\b|\bupcoming\b|\b\d+\s*d\s+\d+\s*h\b|\b\d+\s*h\s+\d+\s*m(?:in)?\b/.test(low)) return "upcoming";
    return "unknown";
  }

  function parseSearchCard(entry, selectors, nowDate) {
    const { lot_id, link, container } = entry;
    const text = cleanText(container.innerText || container.textContent);
    const href = link.getAttribute("href") || "";
    const url = href.startsWith("http") ? href : new URL(href, globalScope.location.origin).href;
    const auction = lot_id.startsWith("0-") ? "IAAI" : lot_id.startsWith("1-") ? "Copart" : null;

    const vinMatch = text.match(VIN_RE) || url.match(VIN_RE);
    const vin = vinMatch ? vinMatch[1].toUpperCase() : null;

    const title = cleanText(link.innerText || link.textContent) || null;
    const yearMatch = (title || text).match(/\b(20[12]\d)\b/);
    const year = yearMatch ? parseInt(yearMatch[1], 10) : null;

    const hpMatch = text.match(HP_RE);
    const horsepower = hpMatch ? parseInt(hpMatch[1], 10) : null;

    // Поле Seller — отдельно проверяем галочку Approved только внутри блока Seller!
    let sellerEl = selectors && selectors.search && selectors.search.seller_block
      ? container.querySelector(selectors.search.seller_block)
      : container.querySelector("li.seller_desc");
    const sellerField = sellerEl
      ? { labelEl: sellerEl, valueEl: sellerEl, rowEl: sellerEl }
      : findLabeledFieldElement(container, [/^seller\b/i]);
    const seller = extractLabeledText(sellerField, /^seller\s*:?\s*/i);
    const seller_approved = sellerField
      ? hasBadgeNearElement(
          sellerField.valueEl,
          ["ph_seal-check-fill", "has been considered trustworthy", "approved", "verified", "insurance", "fa-check", "badge-check", "icon-check"],
          selectors && selectors.search && selectors.search.seller_approved_badge
        )
      : null;

    // Поле Sale doc. — отдельно проверяем значок Export possible!
    let docEl = selectors && selectors.search && selectors.search.sale_doc_block
      ? container.querySelector(selectors.search.sale_doc_block)
      : container.querySelector("li.doc_desc");
    const docField = docEl
      ? { labelEl: docEl, valueEl: docEl, rowEl: docEl }
      : findLabeledFieldElement(container, [/^sale\s*doc\.?\b/i, /^document\b/i]);
    const sale_doc = extractLabeledText(docField, /^(?:sale\s*doc\.?|document)\s*:?\s*/i);
    const export_ok = docField
      ? hasBadgeNearElement(
          docField.valueEl,
          ["ph_seal-check-fill", "export possible", "registration in poland", "export", "fa-check", "icon-check", "verified"],
          selectors && selectors.search && selectors.search.export_ok_badge
        )
      : null;

    const odoEl = container.querySelector("li.odo_desc");
    const odoField = odoEl
      ? { labelEl: odoEl, valueEl: odoEl, rowEl: odoEl }
      : findLabeledFieldElement(container, [/^odometer\b/i, /^mile?age\b/i]);
    const odoText = extractLabeledText(odoField, /^(?:odometer|mile?age)\s*:?\s*/i) || text;
    const { odometer_mi, mileage_k, odometer_status } = parseOdometer(odoText);

    const locEl = container.querySelector("li.loc_desc");
    const locField = locEl
      ? { labelEl: locEl, valueEl: locEl, rowEl: locEl }
      : findLabeledFieldElement(container, [/^location\b/i]);
    const location = extractLabeledText(locField, /^location\s*:?\s*/i);

    const dmgEl = container.querySelector("li.damage-info:not(.doc_desc)");
    const dmgField = dmgEl
      ? { labelEl: dmgEl, valueEl: dmgEl, rowEl: dmgEl }
      : findLabeledFieldElement(container, [/^damage\b/i, /^primary\s*damage\b/i]);
    const damage = extractLabeledText(dmgField, /^(?:primary\s*)?damage\s*:?\s*/i);

    const statusEl = container.querySelector("li.status_item");
    const statusField = statusEl
      ? { labelEl: statusEl, valueEl: statusEl, rowEl: statusEl }
      : findLabeledFieldElement(container, [/^status\b/i, /^condition\b/i, /^start\s*code\b/i]);
    let status = extractLabeledText(statusField, /^(?:status|condition|start\s*code)\s*:?\s*/i);
    if (!status) {
      const m = text.match(/\b(Run and Drive|Stationary(?:,\s*key missing)?|Starts|No information(?:,\s*key missing)?)\b/i);
      status = m ? m[1] : null;
    }

    const estEl = container.querySelector(".estimated_price");
    const estSource = estEl ? cleanText(estEl.innerText || estEl.textContent) : text;
    const estMatch = estSource.match(/\$\s*([\d,]+)\s*[–-]\s*\$\s*([\d,]+)/);
    const est_min_usd = estMatch ? parseInt(estMatch[1].replace(/,/g, ""), 10) : null;
    const est_max_usd = estMatch ? parseInt(estMatch[2].replace(/,/g, ""), 10) : null;

    const priceBox = container.querySelector(".price-box");
    const priceBoxText = priceBox ? cleanText(priceBox.innerText || priceBox.textContent) : "";
    let current_bid_usd = null;
    let buy_now_usd = null;
    if (priceBoxText) {
      const bm = priceBoxText.match(/(?:current|final|pre-?)\s*bid\s*:?\s*\$\s*([\d,]+)/i);
      if (bm) current_bid_usd = parseInt(bm[1].replace(/,/g, ""), 10);
      const bnm = priceBoxText.match(/(?:buy\s*now|fast\s*buy)\s*:?\s*\$\s*([\d,]+)/i);
      if (bnm) buy_now_usd = parseInt(bnm[1].replace(/,/g, ""), 10);
    }
    if (current_bid_usd === null) {
      const bidField = findLabeledFieldElement(container, [/^current\s*bid\b/i, /^final\s*bid\b/i, /^pre-?bid\b/i]);
      current_bid_usd = bidField ? parseUsd(extractLabeledText(bidField)) : null;
    }
    if (buy_now_usd === null) {
      const bnField = findLabeledFieldElement(container, [/^buy\s*now\b/i, /^fast\s*buy\b/i]);
      buy_now_usd = bnField ? parseUsd(extractLabeledText(bnField)) : null;
    }

    const dateEl = container.querySelector(".item-price .date, .date");
    const dateField = dateEl
      ? { labelEl: dateEl, valueEl: dateEl, rowEl: dateEl }
      : findLabeledFieldElement(container, [/^auction\s*date\b/i, /^sale\s*date\b/i, /^date\b/i]);
    const auction_start_raw = extractLabeledText(dateField, /^(?:auction|sale)?\s*date\s*:?\s*/i);
    const auction_start_gmt = normalizeAuctionDateToGmt(auction_start_raw || text, nowDate);

    const saleBadgeEl = container.querySelector(".item-price .spec-line .type, .spec-line .type");
    const saleBadgeText = saleBadgeEl ? cleanText(saleBadgeEl.innerText || saleBadgeEl.textContent) : "";

    return {
      lot_id,
      auction,
      url,
      title,
      year,
      vin,
      horsepower,
      odometer_mi,
      mileage_k,
      odometer_status,
      seller,
      seller_approved,
      sale_doc,
      export_ok,
      location,
      loss_type: null,
      damage,
      secondary_damage: null,
      status,
      est_min_usd,
      est_max_usd,
      auction_start_gmt,
      auction_start_raw,
      current_bid_usd,
      buy_now_usd,
      sale_status: inferSaleStatus(text, saleBadgeText),
    };
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function scrollAndLoadAll(selectors, { maxScrolls = 40, settleMs = 1200, targetCount = null } = {}) {
    let rounds = 0;
    let stagnantRounds = 0;
    let prevCount = 0;

    while (rounds < maxScrolls) {
      rounds += 1;
      const anchors = collectLotAnchors(selectors);
      const count = anchors.size;

      if (targetCount !== null && count >= targetCount) break;

      const btn = findLoadMoreButton(selectors);
      if (btn) {
        btn.scrollIntoView({ behavior: "instant", block: "center" });
        btn.click();
      } else {
        globalScope.scrollTo(0, document.body.scrollHeight);
      }
      await sleep(settleMs);

      const newCount = collectLotAnchors(selectors).size;
      if (newCount <= prevCount) {
        stagnantRounds += 1;
        if (stagnantRounds >= 3) break;
      } else {
        stagnantRounds = 0;
      }
      prevCount = newCount;
    }
    return rounds;
  }

  async function extractSearch(options = {}) {
    const observed_at = nowIsoUtc();
    const selectors = options.selectors || null;
    const calibrated = Boolean(selectors && selectors.calibrated);
    const block = detectBlock();
    if (block.blocked) {
      return {
        schema_version: SCHEMA_VERSION,
        status: "blocked",
        reason: block.reason,
        calibrated,
        search_url: globalScope.location.href,
        observed_at,
        counter_before: null,
        counter_after: null,
        scroll_rounds: 0,
        drift_retried: false,
        layout_warnings: [],
        lots: [],
      };
    }

    const counter_before = readAllCounter(selectors);
    let scroll_rounds = await scrollAndLoadAll(selectors, {
      maxScrolls: options.maxScrolls || 40,
      settleMs: options.settleMs || 1200,
      targetCount: counter_before,
    });

    let anchors = collectLotAnchors(selectors);
    let counter_after = readAllCounter(selectors);
    let drift_retried = false;

    // Если во время прокрутки живой счётчик All (N) изменился — делаем 1 повторный добор
    if (
      options.retryOnDrift !== false &&
      counter_after !== null &&
      anchors.size !== counter_after &&
      counter_before !== counter_after
    ) {
      drift_retried = true;
      scroll_rounds += await scrollAndLoadAll(selectors, {
        maxScrolls: 10,
        settleMs: options.settleMs || 1200,
        targetCount: counter_after,
      });
      anchors = collectLotAnchors(selectors);
      counter_after = readAllCounter(selectors);
    }

    const nowDate = options.now ? new Date(options.now) : new Date();
    const lots = [];
    for (const entry of anchors.values()) {
      lots.push(parseSearchCard(entry, selectors, nowDate));
    }

    // Детектор сломанной вёрстки
    const layout_warnings = [];
    if (counter_after === null) {
      layout_warnings.push("Не найден счётчик 'All (N)' на странице выдачи.");
    }
    if ((counter_after || 0) > 0 && lots.length === 0) {
      layout_warnings.push(`Счётчик All (${counter_after}) > 0, но не найдено ни одной карточки /en/lot/.`);
    }
    if (lots.length > 0) {
      const missingVin = lots.filter((l) => !l.vin).length;
      const missingDoc = lots.filter((l) => !l.sale_doc).length;
      if (missingVin / lots.length > 0.4) {
        layout_warnings.push(`У ${missingVin}/${lots.length} карточек не извлечён VIN.`);
      }
      if (missingDoc / lots.length > 0.5) {
        layout_warnings.push(`У ${missingDoc}/${lots.length} карточек не извлечён Sale doc.`);
      }
    }

    let status = "ok";
    let reason = null;
    if ((counter_after || 0) > 0 && lots.length === 0) {
      status = "layout_error";
      reason = "Счётчик выдачи > 0, но карточки не распознаны (возможно, изменилась вёрстка).";
    } else if (lots.length > 0 && lots.filter((l) => !l.vin).length / lots.length > 0.4) {
      status = "layout_error";
      reason = "Слишком много карточек без VIN (возможно, изменилась вёрстка).";
    } else if (counter_after === null || anchors.size !== counter_after) {
      status = "incomplete";
      reason = `Неполный сбор: собрано ${anchors.size}, счётчик All (${counter_after === null ? "не найден" : counter_after}).`;
    }

    return {
      schema_version: SCHEMA_VERSION,
      status,
      reason,
      calibrated,
      search_url: globalScope.location.href,
      observed_at,
      counter_before,
      counter_after,
      scroll_rounds,
      drift_retried,
      layout_warnings,
      lots,
    };
  }

  function wrapDetailRow(el) {
    if (!el) return null;
    const rightInfo = el.querySelector(".right-info");
    if (rightInfo) {
      return { labelEl: el, valueEl: rightInfo, rowEl: el };
    }
    return { labelEl: el, valueEl: el, rowEl: el };
  }

  function findDetailField(roots, customSelector, labelPatterns) {
    if (customSelector) {
      const matched = Array.from(document.querySelectorAll(customSelector));
      if (matched.length === 1) {
        return wrapDetailRow(matched[0]);
      }
      if (matched.length > 1) {
        for (const el of matched) {
          const ownText = cleanText(
            Array.from(el.childNodes)
              .filter((n) => n.nodeType === Node.TEXT_NODE)
              .map((n) => n.textContent)
              .join(" ")
          );
          const fullText = cleanText(el.innerText || el.textContent);
          if (labelPatterns.some((re) => re.test(ownText) || re.test(fullText))) {
            return wrapDetailRow(el);
          }
        }
      }
    }
    for (const r of roots) {
      const found = findLabeledFieldElement(r, labelPatterns);
      if (found) {
        const rightInfo = found.rowEl && found.rowEl.querySelector ? found.rowEl.querySelector(".right-info") : null;
        if (rightInfo && found.valueEl === found.labelEl) {
          return { labelEl: found.labelEl, valueEl: rightInfo, rowEl: found.rowEl };
        }
        return found;
      }
    }
    return null;
  }

  function extractLotDetail(options = {}) {
    const observed_at = nowIsoUtc();
    const nowDate = options.now ? new Date(options.now) : new Date();
    const selectors = options.selectors || null;
    const url = globalScope.location.href;
    const idMatch = url.match(LOT_HREF_RE);
    const lot_id = idMatch ? idMatch[1] : null;

    const block = detectBlock();
    if (block.blocked) {
      return { lot_id, status: "blocked", reason: block.reason, url, observed_at };
    }

    let roots = [];
    if (selectors && selectors.detail && selectors.detail.vehicle_info_container) {
      roots = Array.from(document.querySelectorAll(selectors.detail.vehicle_info_container)).filter(
        (el) => cleanText(el.innerText || el.textContent).length > 0
      );
    }
    if (roots.length === 0) {
      roots = [document.body];
    }

    const fullText = cleanText((document.body && (document.body.innerText || document.body.textContent)) || "");
    const infoText = roots.map((r) => cleanText(r.innerText || r.textContent)).join(" ");
    const vinMatch = infoText.match(VIN_RE) || fullText.match(VIN_RE) || url.match(VIN_RE);
    const vin = vinMatch ? vinMatch[1].toUpperCase() : null;

    const sellerField = findDetailField(
      roots,
      selectors && selectors.detail && selectors.detail.seller_row,
      [/^seller\b/i]
    );
    const seller = extractLabeledText(sellerField, /^seller\s*:?\s*/i);
    const seller_approved = sellerField
      ? hasBadgeNearElement(
          sellerField.valueEl,
          ["ph_seal-check-fill", "has been considered trustworthy", "approved", "verified", "insurance", "fa-check", "badge-check", "icon-check"],
          selectors && selectors.detail && selectors.detail.seller_approved_badge
        )
      : null;

    const docField = findDetailField(
      roots,
      selectors && selectors.detail && selectors.detail.sale_doc_row,
      [/^sale\s*document\b/i, /^sale\s*doc\.?\b/i]
    );
    const sale_doc = extractLabeledText(docField, /^sale\s*doc(?:ument)?\.?\s*:?\s*/i);
    const export_ok = docField
      ? hasBadgeNearElement(
          docField.valueEl,
          ["ph_seal-check-fill", "export possible", "registration in poland", "approved", "export", "fa-check", "icon-check", "verified"],
          selectors && selectors.detail && selectors.detail.export_ok_badge
        )
      : null;

    const lossField = findDetailField(roots, null, [/^loss\b/i, /^loss\s*type\b/i]);
    const lossRaw = extractLabeledText(lossField, /^loss(?:\s*type)?\s*:?\s*/i);
    const loss_type = lossRaw && !/^[-—]+$/.test(lossRaw) ? lossRaw : null;

    const primField = findDetailField(roots, null, [/^primary\s*damage\b/i]);
    const primary_damage = extractLabeledText(primField, /^primary\s*damage\s*:?\s*/i);

    const secField = findDetailField(
      roots,
      selectors && selectors.detail && selectors.detail.secondary_damage_row,
      [/^secondary\s*damage\b/i]
    );
    const secRaw = extractLabeledText(secField, /^secondary\s*damage\s*:?\s*/i);
    const secondary_damage = secRaw ? (/^[-—]+$/.test(secRaw) ? "None" : secRaw) : null;

    const odoField = findDetailField(roots, null, [/^odometer\b/i]);
    const { odometer_mi, odometer_status } = parseOdometer(extractLabeledText(odoField, /^odometer\s*:?\s*/i));

    const statusField = findDetailField(roots, null, [/^start\s*code\b/i, /^status\b/i, /^condition\b/i]);
    const vehicle_status = extractLabeledText(statusField, /^(?:start\s*code|status|condition)\s*:?\s*/i);

    const airbagsField = findDetailField(roots, null, [/^airbags?\b/i]);
    const airbags = extractLabeledText(airbagsField, /^airbags?\s*:?\s*/i);

    const keysField = findDetailField(roots, null, [/^keys?\b/i]);
    const keys = extractLabeledText(keysField, /^keys?\s*:?\s*/i);

    const bidRoot = document.querySelector("#bidding-info") || document.body;
    const bidPriceEl = bidRoot.querySelector(".price.current_bid");
    const bidField = bidPriceEl
      ? { labelEl: bidPriceEl, valueEl: bidPriceEl, rowEl: bidPriceEl }
      : findLabeledFieldElement(bidRoot, [/^current\s*bid\b/i, /^final\s*bid\b/i]);
    const current_bid_usd = bidField ? parseUsd(extractLabeledText(bidField)) : null;

    const bnPriceEl = bidRoot.querySelector(".buy-now-wr .price");
    const bnField = bnPriceEl
      ? { labelEl: bnPriceEl, valueEl: bnPriceEl, rowEl: bnPriceEl }
      : findLabeledFieldElement(bidRoot, [/^fast\s*buy\b/i, /^buy\s*now\b/i]);
    const buy_now_usd = bnField ? parseUsd(extractLabeledText(bnField)) : null;

    const dateField = findLabeledFieldElement(document.body, [/^auction\s*date\b/i, /^sale\s*date\b/i]);
    const auction_start_gmt = normalizeAuctionDateToGmt(extractLabeledText(dateField), nowDate);

    const isLayoutError = !seller && !sale_doc && !primary_damage && !vin;

    return {
      lot_id,
      status: isLayoutError ? "layout_error" : "ok",
      reason: isLayoutError ? "Не удалось извлечь поля Vehicle information со страницы лота." : null,
      url,
      vin,
      observed_at,
      seller,
      seller_approved,
      sale_doc,
      export_ok,
      loss_type,
      primary_damage,
      secondary_damage,
      odometer_mi,
      odometer_status,
      vehicle_status,
      airbags,
      keys,
      current_bid_usd,
      buy_now_usd,
      sale_status: inferSaleStatus(fullText),
      auction_start_gmt,
    };
  }

  /**
   * Хелпер однократной калибровки: снимает компактный отпечаток живого DOM bid.cars
   * для заполнения tools/bidcars_selectors.json.
   */
  function inspectDom() {
    const block = detectBlock();
    if (block.blocked) return { status: "blocked", reason: block.reason, url: globalScope.location.href };

    function describeEl(el) {
      if (!el) return null;
      return {
        tag: el.tagName.toLowerCase(),
        id: el.id || null,
        classes: Array.from(el.classList || []),
        text: cleanText(el.innerText || el.textContent).slice(0, 120),
        attrs: Array.from(el.attributes || [])
          .filter((a) => /^(data-|aria-|title|href)/.test(a.name))
          .reduce((acc, a) => {
            acc[a.name] = a.value.slice(0, 120);
            return acc;
          }, {}),
      };
    }

    const anchors = Array.from(collectLotAnchors(null).values()).slice(0, 2);
    const loadMore = findLoadMoreButton(null);
    const sellerField = findLabeledFieldElement(document.body, [/^seller\b/i]);
    const docField = findLabeledFieldElement(document.body, [/^sale\s*doc/i]);
    const secField = findLabeledFieldElement(document.body, [/^secondary\s*damage\b/i]);

    return {
      status: "ok",
      url: globalScope.location.href,
      observed_at: nowIsoUtc(),
      counter_all_detected: readAllCounter(null),
      load_more_detected: describeEl(loadMore),
      sample_cards: anchors.map((a) => ({
        lot_id: a.lot_id,
        link: describeEl(a.link),
        container: describeEl(a.container),
      })),
      sample_fields: {
        seller: sellerField ? { label: describeEl(sellerField.labelEl), value: describeEl(sellerField.valueEl) } : null,
        sale_doc: docField ? { label: describeEl(docField.labelEl), value: describeEl(docField.valueEl) } : null,
        secondary_damage: secField ? { label: describeEl(secField.labelEl), value: describeEl(secField.valueEl) } : null,
      },
    };
  }

  globalScope.AuctioneerExtract = {
    SCHEMA_VERSION,
    detectBlock,
    extractSearch,
    extractLotDetail,
    inspectDom,
  };
})(typeof window !== "undefined" ? window : globalThis);
