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
    if (customSelector && el.querySelector(customSelector)) return true;
    const icons = el.querySelectorAll("svg, i, img, span[title], span[data-original-title], span[aria-label], [data-bs-original-title]");
    for (const icon of icons) {
      const attrs = [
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
    const miMatch = text.match(/([\d,]+)\s*(?:mi|miles)\b/i);
    if (miMatch) {
      const mi = parseInt(miMatch[1].replace(/,/g, ""), 10);
      return { odometer_mi: mi, mileage_k: Math.round(mi / 1000), odometer_status };
    }
    const kMatch = text.match(/(\d+(?:\.\d+)?)\s*k\s*(?:mi|miles)?\b/i);
    if (kMatch) {
      const k = parseFloat(kMatch[1]);
      return { odometer_mi: Math.round(k * 1000), mileage_k: Math.round(k), odometer_status };
    }
    return { odometer_mi: null, mileage_k: null, odometer_status };
  }

  function normalizeAuctionDateToGmt(raw) {
    if (!raw) return null;
    const txt = cleanText(raw);
    // Формат с явным ISO/YYYY-MM-DD HH:MM и опциональным GMT/UTC смещением
    const iso = txt.match(/(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?:\s*(?:GMT|UTC)([+-]\d{1,2})?)?/i);
    if (iso) {
      const offset = iso[3] ? parseInt(iso[3], 10) : 0;
      const dt = new Date(`${iso[1]}T${iso[2]}:00Z`);
      if (!Number.isNaN(dt.getTime())) {
        dt.setUTCHours(dt.getUTCHours() - offset);
        return dt.toISOString().slice(0, 16).replace("T", " ");
      }
    }
    // Формат вида "Dec 23, 2026 15:00 GMT" или "23 Dec 2026, 16:00 GMT+1"
    const gmtMatch = txt.match(/(?:GMT|UTC)\s*([+-]\d{1,2})?/i);
    if (gmtMatch) {
      const offset = gmtMatch[1] ? parseInt(gmtMatch[1], 10) : 0;
      const cleaned = txt.replace(/(?:GMT|UTC)\s*[+-]?\d{0,2}/i, "UTC").trim();
      const dt = new Date(cleaned);
      if (!Number.isNaN(dt.getTime())) {
        dt.setUTCHours(dt.getUTCHours() - offset);
        return dt.toISOString().slice(0, 16).replace("T", " ");
      }
    }
    return null;
  }

  function inferSaleStatus(cardText) {
    const low = cardText.toLowerCase();
    if (/\bsold\b/.test(low) && !/\bnot sold\b/.test(low) && !/\bon approval\b/.test(low)) return "sold";
    if (/\bon approval\b|\bif bid\b/.test(low)) return "on_approval";
    if (/\blive now\b|\bin live\b|\bjoin live\b/.test(low)) return "live";
    if (/\bended\b|\bnot sold\b|\barchived\b/.test(low)) return "ended";
    if (/\bpre-?bid\b|\bupcoming\b|\b\d+d\s+\d+h\b|\b\d+h\s+\d+m\b/.test(low)) return "upcoming";
    return "unknown";
  }

  function parseSearchCard(entry, selectors) {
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
      : null;
    const sellerField = sellerEl
      ? { labelEl: sellerEl, valueEl: sellerEl, rowEl: sellerEl }
      : findLabeledFieldElement(container, [/^seller\b/i]);
    const seller = extractLabeledText(sellerField, /^seller\s*:?\s*/i);
    const seller_approved = sellerField
      ? hasBadgeNearElement(
          sellerField.valueEl,
          ["approved", "verified", "insurance", "check", "fa-check", "badge-check", "icon-check"],
          selectors && selectors.search && selectors.search.seller_approved_badge
        )
      : null;

    // Поле Sale doc. — отдельно проверяем значок Export possible!
    let docEl = selectors && selectors.search && selectors.search.sale_doc_block
      ? container.querySelector(selectors.search.sale_doc_block)
      : null;
    const docField = docEl
      ? { labelEl: docEl, valueEl: docEl, rowEl: docEl }
      : findLabeledFieldElement(container, [/^sale\s*doc\.?\b/i, /^document\b/i]);
    const sale_doc = extractLabeledText(docField, /^(?:sale\s*doc\.?|document)\s*:?\s*/i);
    const export_ok = docField
      ? hasBadgeNearElement(
          docField.valueEl,
          ["export possible", "registration in poland", "export", "check", "verified"],
          selectors && selectors.search && selectors.search.export_ok_badge
        )
      : null;

    const odoField = findLabeledFieldElement(container, [/^odometer\b/i, /^mileage\b/i]);
    const odoText = extractLabeledText(odoField, /^(?:odometer|mileage)\s*:?\s*/i) || text;
    const { odometer_mi, mileage_k, odometer_status } = parseOdometer(odoText);

    const locField = findLabeledFieldElement(container, [/^location\b/i]);
    const location = extractLabeledText(locField, /^location\s*:?\s*/i);

    const dmgField = findLabeledFieldElement(container, [/^damage\b/i, /^primary\s*damage\b/i]);
    const damage = extractLabeledText(dmgField, /^(?:primary\s*)?damage\s*:?\s*/i);

    const statusField = findLabeledFieldElement(container, [/^status\b/i, /^condition\b/i, /^start\s*code\b/i]);
    let status = extractLabeledText(statusField, /^(?:status|condition|start\s*code)\s*:?\s*/i);
    if (!status) {
      const m = text.match(/\b(Run and Drive|Stationary(?:,\s*key missing)?|Starts|No information(?:,\s*key missing)?)\b/i);
      status = m ? m[1] : null;
    }

    const estMatch = text.match(/\$\s*([\d,]+)\s*[–-]\s*\$\s*([\d,]+)/);
    const est_min_usd = estMatch ? parseInt(estMatch[1].replace(/,/g, ""), 10) : null;
    const est_max_usd = estMatch ? parseInt(estMatch[2].replace(/,/g, ""), 10) : null;

    const bidField = findLabeledFieldElement(container, [/^current\s*bid\b/i, /^final\s*bid\b/i, /^pre-?bid\b/i]);
    const current_bid_usd = bidField ? parseUsd(extractLabeledText(bidField)) : null;

    const bnField = findLabeledFieldElement(container, [/^buy\s*now\b/i, /^fast\s*buy\b/i]);
    const buy_now_usd = bnField ? parseUsd(extractLabeledText(bnField)) : null;

    const dateField = findLabeledFieldElement(container, [/^auction\s*date\b/i, /^sale\s*date\b/i, /^date\b/i]);
    const auction_start_raw = extractLabeledText(dateField, /^(?:auction|sale)?\s*date\s*:?\s*/i);
    const auction_start_gmt = normalizeAuctionDateToGmt(auction_start_raw || text);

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
      sale_status: inferSaleStatus(text),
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

    const lots = [];
    for (const entry of anchors.values()) {
      lots.push(parseSearchCard(entry, selectors));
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

  function extractLotDetail(options = {}) {
    const observed_at = nowIsoUtc();
    const selectors = options.selectors || null;
    const url = globalScope.location.href;
    const idMatch = url.match(LOT_HREF_RE);
    const lot_id = idMatch ? idMatch[1] : null;

    const block = detectBlock();
    if (block.blocked) {
      return { lot_id, status: "blocked", reason: block.reason, url, observed_at };
    }

    const root =
      (selectors && selectors.detail && selectors.detail.vehicle_info_container
        ? document.querySelector(selectors.detail.vehicle_info_container)
        : null) || document.body;

    const fullText = cleanText(root.innerText || root.textContent);
    const vinMatch = fullText.match(VIN_RE) || url.match(VIN_RE);
    const vin = vinMatch ? vinMatch[1].toUpperCase() : null;

    const sellerField =
      selectors && selectors.detail && selectors.detail.seller_row && document.querySelector(selectors.detail.seller_row)
        ? {
            labelEl: document.querySelector(selectors.detail.seller_row),
            valueEl: document.querySelector(selectors.detail.seller_row),
            rowEl: document.querySelector(selectors.detail.seller_row),
          }
        : findLabeledFieldElement(root, [/^seller\b/i]);

    const seller = extractLabeledText(sellerField, /^seller\s*:?\s*/i);
    const seller_approved = sellerField
      ? hasBadgeNearElement(
          sellerField.valueEl,
          ["approved", "verified", "insurance", "check", "fa-check", "badge-check", "icon-check"],
          selectors && selectors.detail && selectors.detail.seller_approved_badge
        )
      : null;

    const docField = findLabeledFieldElement(root, [/^sale\s*document\b/i, /^sale\s*doc\.?\b/i]);
    const sale_doc = extractLabeledText(docField, /^sale\s*doc(?:ument)?\.?\s*:?\s*/i);
    const export_ok = docField
      ? hasBadgeNearElement(
          docField.valueEl,
          ["export possible", "registration in poland", "export", "check", "verified"],
          selectors && selectors.detail && selectors.detail.export_ok_badge
        )
      : null;

    const lossField = findLabeledFieldElement(root, [/^loss\b/i, /^loss\s*type\b/i]);
    const loss_type = extractLabeledText(lossField, /^loss(?:\s*type)?\s*:?\s*/i);

    const primField = findLabeledFieldElement(root, [/^primary\s*damage\b/i]);
    const primary_damage = extractLabeledText(primField, /^primary\s*damage\s*:?\s*/i);

    const secField = findLabeledFieldElement(root, [/^secondary\s*damage\b/i]);
    const secondary_damage = extractLabeledText(secField, /^secondary\s*damage\s*:?\s*/i);

    const odoField = findLabeledFieldElement(root, [/^odometer\b/i]);
    const { odometer_mi, odometer_status } = parseOdometer(extractLabeledText(odoField, /^odometer\s*:?\s*/i));

    const statusField = findLabeledFieldElement(root, [/^start\s*code\b/i, /^status\b/i, /^condition\b/i]);
    const vehicle_status = extractLabeledText(statusField, /^(?:start\s*code|status|condition)\s*:?\s*/i);

    const airbagsField = findLabeledFieldElement(root, [/^airbags?\b/i]);
    const airbags = extractLabeledText(airbagsField, /^airbags?\s*:?\s*/i);

    const keysField = findLabeledFieldElement(root, [/^keys?\b/i]);
    const keys = extractLabeledText(keysField, /^keys?\s*:?\s*/i);

    const bidField = findLabeledFieldElement(root, [/^current\s*bid\b/i, /^final\s*bid\b/i]);
    const current_bid_usd = bidField ? parseUsd(extractLabeledText(bidField)) : null;

    const bnField = findLabeledFieldElement(root, [/^buy\s*now\b/i, /^fast\s*buy\b/i]);
    const buy_now_usd = bnField ? parseUsd(extractLabeledText(bnField)) : null;

    const dateField = findLabeledFieldElement(root, [/^auction\s*date\b/i, /^sale\s*date\b/i]);
    const auction_start_gmt = normalizeAuctionDateToGmt(extractLabeledText(dateField));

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
